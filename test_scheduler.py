import unittest
from datetime import datetime, timedelta, timezone

from scheduler import Config, RenderAPI, Resource, run
from window import Policy, decide

UTC = timezone.utc
# America/New_York in January is UTC-5, so Sat/Sun 02:00-05:00 local = 07:00-10:00 UTC.
# 2026-01-02 is a Friday.
WEEKEND_NY = {"timezone": "America/New_York", "windows": [{"days": ["sat", "sun"], "start": "02:00", "end": "05:00"}]}


def utc(*args):
    return datetime(*args, tzinfo=UTC)


class DecideTests(unittest.TestCase):
    def setUp(self):
        self.policy = Policy.from_dict(WEEKEND_NY)
        self.now = utc(2026, 1, 2, 12, 0)  # Friday noon UTC

    def test_keeps_run_already_in_window(self):
        d = decide(self.policy, self.now, utc(2026, 1, 3, 8, 30), None)
        self.assertEqual(d.action, "keep")

    def test_window_end_is_exclusive(self):
        d = decide(self.policy, self.now, utc(2026, 1, 3, 10, 0), None)
        self.assertEqual(d.action, "reschedule")

    def test_earliest_moves_to_next_window(self):
        d = decide(self.policy, self.now, utc(2026, 1, 6, 15, 0), None)
        self.assertEqual(d.new_time, utc(2026, 1, 3, 7, 0))

    def test_deadline_is_strict(self):
        d = decide(self.policy, self.now, utc(2026, 1, 6, 15, 0), utc(2026, 1, 3, 7, 0))
        self.assertEqual(d.action, "no_slot")
        d = decide(self.policy, self.now, utc(2026, 1, 6, 15, 0), utc(2026, 1, 3, 7, 1))
        self.assertEqual(d.new_time, utc(2026, 1, 3, 7, 0))

    def test_min_lead_skips_window_opening_too_soon(self):
        now = utc(2026, 1, 3, 6, 30)  # Saturday window opens in 30 minutes
        d = decide(self.policy, now, utc(2026, 1, 6, 15, 0), None, min_lead=timedelta(hours=1))
        self.assertEqual(d.new_time, utc(2026, 1, 4, 7, 0))

    def test_nearest_and_latest_strategies(self):
        scheduled = utc(2026, 1, 9, 12, 0)  # the next Friday
        deadline = utc(2026, 1, 12, 0, 0)
        nearest = decide(self.policy, self.now, scheduled, deadline, strategy="nearest")
        latest = decide(self.policy, self.now, scheduled, deadline, strategy="latest")
        self.assertEqual(nearest.new_time, utc(2026, 1, 10, 7, 0))
        self.assertEqual(latest.new_time, utc(2026, 1, 11, 7, 0))

    def test_overnight_window(self):
        p = Policy.from_dict({"timezone": "Europe/Berlin", "windows": [{"days": ["wed"], "start": "23:00", "end": "01:00"}]})
        # Wed 2026-01-07 23:00 CET = 22:00 UTC; closes Thu 00:00 UTC.
        self.assertTrue(p.contains(utc(2026, 1, 7, 23, 30)))
        self.assertFalse(p.contains(utc(2026, 1, 8, 0, 0)))
        d = decide(p, self.now, utc(2026, 1, 5, 12, 0), None)
        self.assertEqual(d.new_time, utc(2026, 1, 7, 22, 0))

    def test_dst_gap_resolves_forward(self):
        # US DST starts Sun 2026-03-08: 02:00 local does not exist, becomes 03:00 EDT = 07:00 UTC.
        p = Policy.from_dict({"timezone": "America/New_York", "windows": [{"days": ["sun"], "start": "02:00", "end": "05:00"}]})
        d = decide(p, utc(2026, 3, 6, 12, 0), utc(2026, 3, 10, 12, 0), None)
        self.assertEqual(d.new_time, utc(2026, 3, 8, 7, 0))

    def test_summer_offset(self):
        # July: UTC-4, so Sat 02:00 local = 06:00 UTC.
        d = decide(self.policy, utc(2026, 7, 1, 12, 0), utc(2026, 7, 7, 12, 0), None)
        self.assertEqual(d.new_time, utc(2026, 7, 4, 6, 0))


class FakeAPI:
    def __init__(self, runs, fail_ids=(), resources=None, ignore_ids=()):
        self.runs, self.fail_ids, self.patched, self.owner_ids = runs, set(fail_ids), [], None
        self.resources = resources or {}
        self.ignore_ids = set(ignore_ids)  # Render answers 202 but never applies these

    def wait_for_schedule(self, run_id, when):
        current = next(r for r in self.runs if r["id"] == run_id)
        if run_id not in self.ignore_ids:
            current["scheduledAt"] = when.strftime("%Y-%m-%dT%H:%M:%SZ")
        return run_id not in self.ignore_ids, current

    def describe_resource(self, resource_id):
        return self.resources.get(resource_id, Resource(resource_id))

    def list_scheduled(self, owner_ids):
        self.owner_ids = owner_ids
        return self.runs

    def reschedule(self, run_id, when):
        if run_id in self.fail_ids:
            raise RuntimeError("HTTP 400")
        self.patched.append((run_id, when))


def mr(mid, rid, scheduled, deadline=None):
    return {"id": mid, "resourceId": rid, "type": "postgres_upgrade", "state": "scheduled",
            "scheduledAt": scheduled, "pendingMaintenanceBy": deadline}


class RunTests(unittest.TestCase):
    now = utc(2026, 1, 2, 12, 0)

    def test_policies_exclusions_and_failures(self):
        cfg = Config({
            "default": WEEKEND_NY,
            "resources": {"dpg-b": {"timezone": "UTC", "windows": [{"days": ["mon"], "start": "04:00", "end": "06:00"}]}},
            "excludeResourceIds": ["red-c"],
            "ownerIds": ["tea-1"],
        })
        api = FakeAPI([
            mr("mrn-a", "dpg-a", "2026-01-06T15:00:00Z"),
            mr("mrn-b", "dpg-b", "2026-01-06T15:00:00Z", "2026-01-20T00:00:00Z"),
            mr("mrn-c", "red-c", "2026-01-06T15:00:00Z"),
            mr("mrn-d", "dpg-d", "2026-01-03T08:00:00Z"),
            mr("mrn-e", "dpg-e", "2026-01-06T15:00:00Z"),
        ], fail_ids={"mrn-e"})
        failures = run(api, cfg, self.now, mode="reschedule")
        self.assertEqual(failures, 1)
        self.assertEqual(api.owner_ids, ["tea-1"])
        self.assertEqual(api.patched, [("mrn-a", utc(2026, 1, 3, 7, 0)), ("mrn-b", utc(2026, 1, 5, 4, 0))])

    def test_notify_mode_changes_nothing(self):
        api = FakeAPI([mr("mrn-a", "dpg-a", "2026-01-06T15:00:00Z")])
        self.assertEqual(run(api, Config({"default": WEEKEND_NY}), self.now, mode="notify"), 0)
        self.assertEqual(api.patched, [])

    def test_resources_only_config_ignores_others(self):
        cfg = Config({"resources": {"dpg-b": WEEKEND_NY}})
        api = FakeAPI([mr("mrn-a", "dpg-a", "2026-01-06T15:00:00Z")])
        run(api, cfg, self.now, mode="reschedule")
        self.assertEqual(api.patched, [])


class DescribeResourceTests(unittest.TestCase):
    def api(self, responses):
        api = RenderAPI("key")
        api.calls = []

        def fake_request(method, path, query=None, body=None, attempts=4):
            api.calls.append(path)
            result = responses[path]
            if isinstance(result, Exception):
                raise result
            return result

        api._request = fake_request
        return api

    def test_postgres_key_value_and_unknown(self):
        api = self.api({
            "/postgres/dpg-1": {"id": "dpg-1", "name": "main-db"},
            "/key-value/red-1": {"id": "red-1", "name": "cache"},
        })
        self.assertEqual(str(api.describe_resource("dpg-1")), 'Postgres "main-db" (dpg-1)')
        self.assertEqual(str(api.describe_resource("red-1")), 'Key Value "cache" (red-1)')
        self.assertEqual(str(api.describe_resource("xyz-1")), "resource xyz-1")
        api.describe_resource("dpg-1")
        self.assertEqual(api.calls.count("/postgres/dpg-1"), 1)  # cached

    def test_dashboard_link_when_the_api_gives_none(self):
        # Key Value responses have no dashboardUrl; Postgres ones normally do.
        api = self.api({
            "/postgres/dpg-1": {"id": "dpg-1", "name": "db", "dashboardUrl": "https://dashboard.render.com/d/dpg-1"},
            "/key-value/red-1": {"id": "red-1", "name": "cache"},
            "/postgres/dpg-2": RuntimeError("HTTP 403"),
        })
        self.assertEqual(api.describe_resource("red-1").url, "https://dashboard.render.com/r/red-1")
        self.assertEqual(api.describe_resource("dpg-1").url, "https://dashboard.render.com/d/dpg-1")
        with self.assertLogs("maintenance-scheduler", "WARNING"):
            self.assertEqual(api.describe_resource("dpg-2").url, "https://dashboard.render.com/d/dpg-2")
        self.assertIsNone(api.describe_resource("xyz-1").url)

    def test_lookup_failure_falls_back_to_id(self):
        api = self.api({"/key-value/red-2": RuntimeError("HTTP 403")})
        with self.assertLogs("maintenance-scheduler", "WARNING"):
            res = api.describe_resource("red-2")
        self.assertEqual(str(res), "Key Value red-2")


class WaitForScheduleTests(unittest.TestCase):
    def api(self, responses):
        api = RenderAPI("key")
        seq = iter(responses)
        api._request = lambda *a, **k: next(seq)
        return api

    def test_confirms_when_time_changes(self):
        api = self.api([{"scheduledAt": "2026-01-06T15:00:00Z", "state": "scheduled"},
                        {"scheduledAt": "2026-01-03T07:00:00Z", "state": "scheduled"}])
        applied, _ = api.wait_for_schedule("mrn-a", utc(2026, 1, 3, 7, 0), timeout=5, interval=0)
        self.assertTrue(applied)

    def test_times_out_when_time_never_changes(self):
        api = self.api([{"scheduledAt": "2026-01-06T15:00:00Z", "state": "scheduled"}])
        applied, current = api.wait_for_schedule("mrn-a", utc(2026, 1, 3, 7, 0), timeout=0)
        self.assertFalse(applied)
        self.assertEqual(current["scheduledAt"], "2026-01-06T15:00:00Z")

    def test_stops_when_run_leaves_scheduled_state(self):
        api = self.api([{"scheduledAt": "2026-01-06T15:00:00Z", "state": "in_progress"}])
        applied, current = api.wait_for_schedule("mrn-a", utc(2026, 1, 3, 7, 0), timeout=60)
        self.assertFalse(applied)


class NotAppliedTests(unittest.TestCase):
    def test_accepted_but_not_applied_is_a_failure(self):
        api = FakeAPI([mr("mrn-a", "dpg-1", "2026-01-06T15:00:00Z")], ignore_ids={"mrn-a"})
        with self.assertLogs("maintenance-scheduler", "ERROR") as logs:
            failures = run(api, Config({"default": WEEKEND_NY}), utc(2026, 1, 2, 12, 0), mode="reschedule")
        self.assertEqual(failures, 1)
        self.assertIn("Reschedule NOT applied", logs.output[0])
        self.assertIn("still scheduled for Tue Jan 6 2026, 10:00 EST", logs.output[0])


class ResourceTypeFilterTests(unittest.TestCase):
    def test_only_postgres_and_key_value_are_handled(self):
        api = FakeAPI([
            mr("mrn-s", "srv-1", "2026-01-06T15:00:00Z"),
            mr("mrn-c", "crn-1", "2026-01-06T15:00:00Z"),
            mr("mrn-p", "dpg-1", "2026-01-06T15:00:00Z"),
            mr("mrn-k", "red-1", "2026-01-06T15:00:00Z"),
        ])
        with self.assertLogs("maintenance-scheduler", "INFO") as logs:
            run(api, Config({"default": WEEKEND_NY}), utc(2026, 1, 2, 12, 0), mode="reschedule")
        self.assertEqual(sorted(p[0] for p in api.patched), ["mrn-k", "mrn-p"])
        out = "\n".join(logs.output)
        self.assertIn("found 2 scheduled maintenance run(s) on Postgres or Key Value", out)
        self.assertIn("skipped 2 on other resource types", out)
        self.assertNotIn("srv-1", out)


class LogLineTests(unittest.TestCase):
    def test_log_line_is_readable(self):
        api = FakeAPI([mr("mrn-a", "dpg-1", "2026-01-06T15:00:00Z")],
                      resources={"dpg-1": Resource("dpg-1", "Postgres", "main-db")})
        with self.assertLogs("maintenance-scheduler", "WARNING") as logs:
            run(api, Config({"default": WEEKEND_NY}), utc(2026, 1, 2, 12, 0), mode="notify")
        self.assertIn(
            'mrn-a: postgres_upgrade on Postgres "main-db" (dpg-1), '
            "scheduled Tue Jan 6 2026, 10:00 EST (Jan 6 15:00 UTC). "
            "Outside the maintenance window; next window that fits is Sat Jan 3 2026, 02:00 EST "
            "(Jan 3 07:00 UTC). Not changed (notify mode).",
            "\n".join(logs.output),
        )


class MainTests(unittest.TestCase):
    def run_main(self, env):
        from unittest import mock
        import scheduler
        base = {"RENDER_API_KEY": "key"}
        with mock.patch.dict("os.environ", {**base, **env}, clear=True), \
                mock.patch.object(scheduler, "load_config", return_value=Config({"default": WEEKEND_NY})), \
                mock.patch.object(scheduler, "run", return_value=0) as fake_run:
            code = scheduler.main()
        return code, fake_run

    def test_defaults_to_notify(self):
        code, fake_run = self.run_main({})
        self.assertEqual(code, 0)
        self.assertEqual(fake_run.call_args[0][3], "notify")

    def test_reschedule_mode(self):
        _, fake_run = self.run_main({"MODE": "Reschedule"})
        self.assertEqual(fake_run.call_args[0][3], "reschedule")

    def test_empty_mode_means_notify(self):
        _, fake_run = self.run_main({"MODE": " "})
        self.assertEqual(fake_run.call_args[0][3], "notify")

    def test_bad_window_exits_2_before_calling_render(self):
        from unittest import mock
        import scheduler
        env = {"RENDER_API_KEY": "key", "MAINTENANCE_WINDOW": "weekends 2am"}
        with mock.patch.dict("os.environ", env, clear=True), \
                mock.patch.object(scheduler, "run") as fake_run, \
                self.assertLogs("maintenance-scheduler", "ERROR") as logs:
            self.assertEqual(scheduler.main(), 2)
        fake_run.assert_not_called()
        self.assertIn("bad maintenance window config", logs.output[0])

    def test_rejects_unknown_mode(self):
        code, fake_run = self.run_main({"MODE": "dry_run"})
        self.assertEqual(code, 2)
        fake_run.assert_not_called()

    def test_old_dry_run_variable_is_ignored(self):
        with self.assertLogs("maintenance-scheduler", "WARNING") as logs:
            _, fake_run = self.run_main({"DRY_RUN": "false"})
        self.assertEqual(fake_run.call_args[0][3], "notify")
        self.assertIn("DRY_RUN is no longer used", "\n".join(logs.output))


# Weekly window: Sunday 06:00-08:00 UTC. 2026-01-04 and 2026-01-11 are Sundays.
SUNDAY_UTC = {"timezone": "UTC", "windows": [{"days": ["sun"], "start": "06:00", "end": "08:00"}]}
GAP, BUFFER = timedelta(minutes=20), timedelta(minutes=30)


class StaggerTests(unittest.TestCase):
    now = utc(2026, 1, 2, 12, 0)  # Friday

    def setUp(self):
        self.policy = Policy.from_dict(SUNDAY_UTC)

    def plan(self, runs, **kw):
        from window import Item, plan
        items = [Item(k, self.policy, at, by) for k, at, by in runs]
        return plan(items, self.now, gap=kw.pop("gap", GAP), end_buffer=kw.pop("end_buffer", BUFFER), **kw)

    def test_five_starts_per_window(self):
        from window import slot_times
        slots = slot_times(self.policy, utc(2026, 1, 4), utc(2026, 1, 5), GAP, BUFFER)
        self.assertEqual(slots, [utc(2026, 1, 4, 6, m) if m < 60 else utc(2026, 1, 4, 7, m - 60)
                                 for m in (0, 20, 40, 60, 80)])

    def test_overflow_goes_to_next_window_by_deadline(self):
        later = utc(2026, 1, 30)
        runs = [(f"r{n}", utc(2026, 1, 6, 15, 0), later) for n in range(6)]
        runs.append(("urgent", utc(2026, 1, 6, 15, 0), utc(2026, 1, 7)))  # listed last, due first
        d = self.plan(runs)
        self.assertEqual(d["urgent"].new_time, utc(2026, 1, 4, 6, 0))
        times = sorted(x.new_time for x in d.values())
        self.assertEqual(times[:5], [utc(2026, 1, 4, 6, 0), utc(2026, 1, 4, 6, 20), utc(2026, 1, 4, 6, 40),
                                     utc(2026, 1, 4, 7, 0), utc(2026, 1, 4, 7, 20)])
        self.assertEqual(times[5:], [utc(2026, 1, 11, 6, 0), utc(2026, 1, 11, 6, 20)])

    def test_full_window_before_deadline_is_no_slot(self):
        runs = [(f"r{n}", utc(2026, 1, 6, 15, 0), utc(2026, 1, 8)) for n in range(6)]
        d = self.plan(runs)
        self.assertEqual(sum(x.action == "reschedule" for x in d.values()), 5)
        full = [x for x in d.values() if x.action == "no_slot"]
        self.assertEqual(len(full), 1)
        self.assertIn("taken by other maintenance", full[0].reason)

    def test_pile_up_inside_window_is_spread(self):
        at = utc(2026, 1, 4, 6, 0)
        d = self.plan([("a", at, None), ("b", at, None), ("c", at + timedelta(minutes=5), None)])
        self.assertEqual(d["a"].action, "keep")
        self.assertTrue(d["b"].crowded and d["c"].crowded)
        self.assertEqual({d["b"].new_time, d["c"].new_time}, {utc(2026, 1, 4, 6, 20), utc(2026, 1, 4, 6, 40)})

    def test_spread_runs_stay_put_next_time(self):
        runs = [(k, utc(2026, 1, 4, 6, m), None) for k, m in (("a", 0), ("b", 20), ("c", 40))]
        self.assertEqual({x.action for x in self.plan(runs).values()}, {"keep"})

    def test_start_after_cutoff_is_moved(self):
        d = self.plan([("late", utc(2026, 1, 4, 7, 45), None)])
        self.assertEqual(d["late"].new_time, utc(2026, 1, 4, 6, 0))
        self.assertFalse(d["late"].crowded)

    def test_crowded_run_too_soon_to_move_is_kept(self):
        now = utc(2026, 1, 4, 5, 30)  # 30 minutes before the window
        from window import Item, plan
        at = utc(2026, 1, 4, 6, 0)
        d = plan([Item("a", self.policy, at, None), Item("b", self.policy, at, None)], now,
                 gap=GAP, end_buffer=BUFFER)
        self.assertEqual({x.action for x in d.values()}, {"keep"})

    def test_no_gap_matches_decide(self):
        at = utc(2026, 1, 6, 15, 0)
        d = self.plan([("a", at, None), ("b", at, None)], gap=timedelta(0), end_buffer=timedelta(0))
        self.assertEqual(d["a"].new_time, d["b"].new_time)

    def test_run_staggers_and_reports_crowded(self):
        cfg = Config({"default": SUNDAY_UTC, "staggerMinutes": 20, "staggerEndBufferMinutes": 30})
        runs = [mr("mrn-a", "dpg-a", "2026-01-04T06:00:00Z"), mr("mrn-b", "red-b", "2026-01-04T06:00:00Z"),
                mr("mrn-c", "dpg-c", "2026-01-06T15:00:00Z")]
        api = FakeAPI([dict(r) for r in runs])
        self.assertEqual(run(api, cfg, self.now, mode="reschedule"), 0)
        self.assertEqual(sorted(api.patched), [("mrn-b", utc(2026, 1, 4, 6, 20)), ("mrn-c", utc(2026, 1, 4, 6, 40))])

        seen = []
        notifier = type("N", (), {"handle": lambda self, o: seen.append((o.run["id"], o.status))})()
        api = FakeAPI([dict(r) for r in runs])
        run(api, cfg, self.now, mode="notify", notifier=notifier)
        self.assertEqual(api.patched, [])
        self.assertEqual(seen, [("mrn-a", "kept"), ("mrn-b", "crowded"), ("mrn-c", "outside_window")])


class WindowEnvTests(unittest.TestCase):
    FILE = {"default": {"timezone": "America/New_York",
                        "windows": [{"days": ["sat"], "start": "02:00", "end": "05:00"}]},
            "resources": {"dpg-x": {"timezone": "UTC", "windows": [{"start": "01:00", "end": "02:00"}]}}}

    def load(self, **env):
        import json
        from scheduler import load_config
        return load_config({"MAINTENANCE_CONFIG": json.dumps(self.FILE), **env})

    def test_parse_windows(self):
        from window import parse_windows
        self.assertEqual(parse_windows("sat,sun 02:00-05:00"),
                         [{"start": "02:00", "end": "05:00", "days": ["sat", "sun"]}])
        self.assertEqual(parse_windows("03:00-04:00"), [{"start": "03:00", "end": "04:00"}])
        self.assertEqual(parse_windows("fri-mon 23:00-01:00")[0]["days"], ["fri", "sat", "sun", "mon"])
        self.assertEqual(parse_windows("Mon-Wed,sat 1:00-2:00")[0]["days"], ["mon", "tue", "wed", "sat"])
        self.assertEqual(len(parse_windows("sat 02:00-06:00; wed 22:00-23:30;")), 2)
        for bad in ("weekends 02:00-05:00", "sat 2am", "sat 25:00-26:00", " ; ", "sat sun 02:00-05:00"):
            with self.assertRaises(ValueError, msg=bad):
                parse_windows(bad)

    def test_window_replaces_default_and_keeps_file_timezone(self):
        cfg = self.load(MAINTENANCE_WINDOW="wed 22:00-23:00")
        self.assertEqual(cfg.default.tz.key, "America/New_York")
        self.assertEqual([sorted(w.days) for w in cfg.default.windows], [[2]])
        self.assertIn("dpg-x", cfg.resources)  # per-resource policies are untouched

    def test_timezone_alone_changes_only_the_zone(self):
        cfg = self.load(MAINTENANCE_TIMEZONE="Europe/Berlin")
        self.assertEqual(cfg.default.tz.key, "Europe/Berlin")
        self.assertEqual([sorted(w.days) for w in cfg.default.windows], [[5]])

    def test_empty_values_are_ignored(self):
        cfg = self.load(MAINTENANCE_WINDOW=" ", MAINTENANCE_TIMEZONE="")
        self.assertEqual(cfg.default.tz.key, "America/New_York")

    def test_bad_timezone(self):
        with self.assertRaisesRegex(ValueError, "unknown time zone 'Mars/Base'"):
            self.load(MAINTENANCE_WINDOW="sat 02:00-05:00", MAINTENANCE_TIMEZONE="Mars/Base")

    def test_stagger_from_env(self):
        cfg = self.load(STAGGER_MINUTES="20", STAGGER_END_BUFFER_MINUTES="30")
        self.assertEqual((cfg.stagger, cfg.end_buffer), (timedelta(minutes=20), timedelta(minutes=30)))
        self.assertEqual(self.load().stagger, timedelta(0))
        with self.assertRaisesRegex(ValueError, "STAGGER_MINUTES must be a whole number"):
            self.load(STAGGER_MINUTES="20m")
        with self.assertRaisesRegex(ValueError, "can't be negative"):
            self.load(STAGGER_MINUTES="-5")

    def test_describe_policy(self):
        from scheduler import describe_policy
        cfg = self.load(MAINTENANCE_WINDOW="sat,sun 02:00-05:00; 12:00-12:30")
        self.assertEqual(describe_policy(cfg.default),
                         "sat,sun 02:00-05:00; every day 12:00-12:30 (America/New_York)")


if __name__ == "__main__":
    unittest.main()
