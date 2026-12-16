import io
import json
import os
import unittest
from unittest import mock

from notify import SlackNotifier, notifier_from_env
from scheduler import Config, run
from test_scheduler import WEEKEND_NY, FakeAPI, mr, utc

NOW = utc(2026, 1, 2, 12, 0)  # Friday; next window opens Sat 07:00 UTC


class MemoryState:
    def __init__(self):
        self.data = {}

    def get(self, run_id):
        return self.data.get(run_id)

    def set(self, run_id, value):
        self.data[run_id] = value


def flatten(message):
    """Headline plus every text in the card, one per line, for assertions."""
    out = [message["text"]]
    for att in message.get("attachments", []):
        for b in att["blocks"]:
            out += [f["text"] for f in b.get("fields", [])]
            out += [b["text"]["text"]] if "text" in b else []
            out += [e["text"] for e in b.get("elements", [])]
    return "\n".join(out)


class CapturingNotifier(SlackNotifier):
    # repeat=False is SLACK_NOTIFY=on_change; tests of every_run pass repeat=True.
    def __init__(self, state=None, fail=False, repeat=False):
        super().__init__("xoxb-test", "C123", state, repeat=repeat)
        self.posts, self.messages, self.threads, self.fail = [], [], [], fail

    def _post(self, message, thread_ts=None):
        if self.fail:
            return None
        self.messages.append(message)
        self.posts.append(flatten(message))
        self.threads.append(thread_ts)
        return f"1700000000.{len(self.posts):06d}"


CFG = Config({"default": WEEKEND_NY})


class WithStateTests(unittest.TestCase):
    def test_new_run_lifecycle_posts_once_per_outcome(self):
        n = CapturingNotifier(MemoryState())
        api = FakeAPI([mr("mrn-a", "dpg-a", "2026-01-06T15:00:00Z")])

        run(api, CFG, NOW, mode="notify", notifier=n)
        run(api, CFG, NOW, mode="notify", notifier=n)
        self.assertEqual(len(n.posts), 1)
        self.assertTrue(n.posts[0].startswith(":warning: *Maintenance outside your window* for resource `dpg-a`"))
        self.assertIn("*Next window that fits*\nSat Jan 3 2026, 02:00 EST\n_Jan 3, 07:00 UTC_", n.posts[0])
        self.assertIn("Not changed: the job is in notify mode", n.posts[0])
        self.assertIn("New · postgres_upgrade · run `mrn-a`", n.posts[0])
        self.assertEqual(n.messages[0]["attachments"][0]["color"], "#E8A317")

        run(api, CFG, NOW, mode="reschedule", notifier=n)
        self.assertEqual(len(n.posts), 2)
        self.assertTrue(n.posts[1].startswith(":white_check_mark: *Maintenance moved into your window*"))
        self.assertIn("*Moved to*\nSat Jan 3 2026, 02:00 EST\n_Jan 3, 07:00 UTC_", n.posts[1])
        self.assertIn("Update · ", n.posts[1])

        # Render applied the PATCH; the run now sits in the window.
        api.runs[0]["scheduledAt"] = "2026-01-03T07:00:00Z"
        run(api, CFG, NOW, mode="reschedule", notifier=n)
        self.assertEqual(len(n.posts), 2)

    def test_new_run_already_in_window_is_announced_once(self):
        n = CapturingNotifier(MemoryState())
        api = FakeAPI([mr("mrn-b", "dpg-b", "2026-01-03T08:00:00Z")])
        run(api, CFG, NOW, mode="reschedule", notifier=n)
        run(api, CFG, NOW, mode="reschedule", notifier=n)
        self.assertEqual(len(n.posts), 1)
        self.assertIn("Maintenance already in your window", n.posts[0])

    def test_no_slot_and_failure(self):
        n = CapturingNotifier(MemoryState())
        api = FakeAPI([
            mr("mrn-c", "dpg-c", "2026-01-06T15:00:00Z", "2026-01-03T00:00:00Z"),
            mr("mrn-d", "dpg-d", "2026-01-06T15:00:00Z"),
        ], fail_ids={"mrn-d"})
        run(api, CFG, NOW, mode="reschedule", notifier=n)
        run(api, CFG, NOW, mode="reschedule", notifier=n)
        self.assertEqual(len(n.posts), 2)
        self.assertTrue(n.posts[0].startswith(":warning: *No maintenance window before the deadline*"))
        self.assertIn("*Must happen before*\nFri Jan 2 2026, 19:00 EST", n.posts[0])
        self.assertIn("so it stays at Render's time", n.posts[0])
        self.assertTrue(n.posts[1].startswith(":x: *Could not reschedule maintenance*"))
        self.assertIn("New · ", n.posts[1])
        self.assertIn("HTTP 400", n.posts[1])

    def test_failed_post_is_retried_next_run(self):
        state = MemoryState()
        api = FakeAPI([mr("mrn-a", "dpg-a", "2026-01-06T15:00:00Z")])
        run(api, CFG, NOW, mode="notify", notifier=CapturingNotifier(state, fail=True))
        self.assertEqual(state.data, {})
        n = CapturingNotifier(state)
        run(api, CFG, NOW, mode="notify", notifier=n)
        self.assertEqual(len(n.posts), 1)


class EveryRunTests(unittest.TestCase):
    def test_reminds_each_run_in_the_thread_until_resolved(self):
        n = CapturingNotifier(MemoryState(), repeat=True)
        api = FakeAPI([mr("mrn-a", "dpg-a", "2026-01-06T15:00:00Z")])
        run(api, CFG, NOW, mode="notify", notifier=n)
        run(api, CFG, NOW, mode="notify", notifier=n)
        run(api, CFG, NOW, mode="notify", notifier=n)
        self.assertEqual(len(n.posts), 3)
        self.assertIn("New · ", n.posts[0])
        self.assertTrue(n.posts[1].startswith(":warning: Reminder: *Maintenance outside your window*"))
        self.assertIn("Reminder · ", n.posts[1])
        self.assertEqual(n.threads, [None, "1700000000.000001", "1700000000.000001"])

        # Moved into the window (here by hand): one update, then quiet.
        api.runs[0]["scheduledAt"] = "2026-01-03T07:00:00Z"
        run(api, CFG, NOW, mode="notify", notifier=n)
        run(api, CFG, NOW, mode="notify", notifier=n)
        self.assertEqual(len(n.posts), 4)
        self.assertIn("Maintenance already in your window", n.posts[3])

    def test_run_in_window_is_announced_once(self):
        n = CapturingNotifier(MemoryState(), repeat=True)
        api = FakeAPI([mr("mrn-b", "dpg-b", "2026-01-03T08:00:00Z")])
        run(api, CFG, NOW, mode="notify", notifier=n)
        run(api, CFG, NOW, mode="notify", notifier=n)
        self.assertEqual(len(n.posts), 1)

    def test_rescheduled_run_is_quiet_afterwards(self):
        n = CapturingNotifier(MemoryState(), repeat=True)
        api = FakeAPI([mr("mrn-a", "dpg-a", "2026-01-06T15:00:00Z")])
        run(api, CFG, NOW, mode="reschedule", notifier=n)
        api.runs[0]["scheduledAt"] = "2026-01-03T07:00:00Z"
        run(api, CFG, NOW, mode="reschedule", notifier=n)
        self.assertEqual(len(n.posts), 1)


class ThreadingTests(unittest.TestCase):
    def test_updates_reply_in_the_first_posts_thread(self):
        state = MemoryState()
        n = CapturingNotifier(state)
        api = FakeAPI([mr("mrn-a", "dpg-a", "2026-01-06T15:00:00Z")])
        run(api, CFG, NOW, mode="notify", notifier=n)
        run(api, CFG, NOW, mode="reschedule", notifier=n)
        self.assertEqual(n.threads, [None, "1700000000.000001"])
        self.assertTrue(state.data["mrn-a"].endswith("|1700000000.000001"))

    def test_state_saved_before_threading_still_works(self):
        state = MemoryState()
        state.data["mrn-a"] = "outside_window|2026-01-03T07:00:00Z"
        n = CapturingNotifier(state)
        api = FakeAPI([mr("mrn-a", "dpg-a", "2026-01-06T15:00:00Z")])
        run(api, CFG, NOW, mode="notify", notifier=n)
        self.assertEqual(n.posts, [])  # same outcome as before: no repeat
        run(api, CFG, NOW, mode="reschedule", notifier=n)
        self.assertEqual(n.threads, [None])  # no parent known, so a new top-level post
        self.assertTrue(n.posts[0].startswith(":white_check_mark: *Maintenance moved"))
        self.assertIn("Update · ", n.posts[0])


def _reply(body):
    return mock.MagicMock(__enter__=lambda s: io.BytesIO(json.dumps(body).encode()), __exit__=lambda *a: False)


class PostTests(unittest.TestCase):
    def test_sends_token_channel_and_thread(self):
        n = SlackNotifier("xoxb-test", "C123")
        with mock.patch("urllib.request.urlopen", return_value=_reply({"ok": True, "ts": "1.2"})) as op:
            self.assertEqual(n._post({"text": "hi", "attachments": []}, "1.1"), "1.2")
        req = op.call_args[0][0]
        self.assertEqual(req.full_url, "https://slack.com/api/chat.postMessage")
        self.assertEqual(req.get_header("Authorization"), "Bearer xoxb-test")
        body = json.loads(req.data)
        self.assertEqual(body["channel"], "C123")
        self.assertEqual(body["thread_ts"], "1.1")
        self.assertTrue(body["reply_broadcast"])

    def test_ok_false_is_a_failure(self):
        n = SlackNotifier("xoxb-test", "C123")
        with mock.patch("urllib.request.urlopen", return_value=_reply({"ok": False, "error": "not_in_channel"})):
            with self.assertLogs("maintenance-scheduler", "WARNING") as logs:
                self.assertIsNone(n._post({"text": "hi"}))
        self.assertIn("invite the app to the channel", logs.output[0])


class FromEnvTests(unittest.TestCase):
    def env(self, **kw):
        return mock.patch.dict(os.environ, kw, clear=True)

    def test_needs_token_and_channel(self):
        with self.env():
            self.assertIsNone(notifier_from_env())
        with self.env(SLACK_BOT_TOKEN="xoxb-1"), self.assertLogs("maintenance-scheduler", "WARNING"):
            self.assertIsNone(notifier_from_env())
        with self.env(SLACK_BOT_TOKEN="xoxb-1", SLACK_CHANNEL="C1"):
            n = notifier_from_env()
        self.assertEqual((n.token, n.channel, n.state, n.repeat), ("xoxb-1", "C1", None, True))

    def test_slack_notify_setting(self):
        base = dict(SLACK_BOT_TOKEN="xoxb-1", SLACK_CHANNEL="C1", REDIS_URL="redis://localhost:6379")
        stub = mock.patch("notify.RedisState", lambda url: MemoryState())
        stub.start()
        self.addCleanup(stub.stop)
        with self.env(**base, SLACK_NOTIFY="On_Change"):
            self.assertFalse(notifier_from_env().repeat)
        with self.env(**base, SLACK_NOTIFY="sometimes"), self.assertLogs("maintenance-scheduler", "WARNING"):
            self.assertTrue(notifier_from_env().repeat)
        with self.env(SLACK_BOT_TOKEN="xoxb-1", SLACK_CHANNEL="C1", SLACK_NOTIFY="on_change"):
            with self.assertLogs("maintenance-scheduler", "WARNING") as logs:
                n = notifier_from_env()
        self.assertIn("needs REDIS_URL", logs.output[0])
        self.assertIsNone(n.state)

    def test_old_webhook_variable_warns(self):
        with self.env(SLACK_WEBHOOK_URL="https://hooks.slack.com/x"):
            with self.assertLogs("maintenance-scheduler", "WARNING") as logs:
                self.assertIsNone(notifier_from_env())
        self.assertIn("SLACK_WEBHOOK_URL is no longer used", logs.output[0])


class NotAppliedNotifyTests(unittest.TestCase):
    def test_not_applied_posts_once_then_success_is_announced(self):
        n = CapturingNotifier(MemoryState())
        api = FakeAPI([mr("mrn-a", "dpg-a", "2026-01-06T15:00:00Z")], ignore_ids={"mrn-a"})
        run(api, CFG, NOW, mode="reschedule", notifier=n)
        run(api, CFG, NOW, mode="reschedule", notifier=n)
        self.assertEqual(len(n.posts), 1)
        self.assertTrue(n.posts[0].startswith(":x: *Reschedule did not take effect*"))
        self.assertIn("*Asked to move to*", n.posts[0])
        self.assertIn("New · ", n.posts[0])

        # Render finally applies it (or someone moves it by hand).
        api.runs[0]["scheduledAt"] = "2026-01-03T07:00:00Z"
        run(api, CFG, NOW, mode="reschedule", notifier=n)
        self.assertEqual(len(n.posts), 2)
        self.assertIn("Maintenance already in your window", n.posts[1])


class WithoutStateTests(unittest.TestCase):
    def test_posts_everything_but_kept_on_every_run(self):
        n = CapturingNotifier(state=None)
        api = FakeAPI([
            mr("mrn-a", "dpg-a", "2026-01-06T15:00:00Z"),
            mr("mrn-b", "dpg-b", "2026-01-03T08:00:00Z"),
            mr("mrn-c", "dpg-c", "2026-01-06T15:00:00Z", "2026-01-03T00:00:00Z"),
            mr("mrn-d", "dpg-d", "2026-01-06T15:00:00Z"),
        ], fail_ids={"mrn-d"})
        run(api, CFG, NOW, mode="reschedule", notifier=n)
        self.assertEqual([p.split()[0] for p in n.posts], [":white_check_mark:", ":warning:", ":x:"])
        run(api, CFG, NOW, mode="reschedule", notifier=n)  # mrn-a is now in the window
        self.assertEqual(len(n.posts), 5)

    def test_notify_mode_without_state_warns_every_run(self):
        n = CapturingNotifier(state=None)
        api = FakeAPI([mr("mrn-a", "dpg-a", "2026-01-06T15:00:00Z")])
        run(api, CFG, NOW, mode="notify", notifier=n)
        run(api, CFG, NOW, mode="notify", notifier=n)
        self.assertEqual(len(n.posts), 2)
        self.assertEqual(api.patched, [])
        self.assertNotIn("New · ", " ".join(n.posts))

    def test_named_resource_links_to_dashboard(self):
        from scheduler import Resource
        n = CapturingNotifier(state=None)
        res = Resource("dpg-1", "Postgres", "main-db", "https://dashboard.render.com/d/dpg-1")
        api = FakeAPI([mr("mrn-a", "dpg-1", "2026-01-06T15:00:00Z")], resources={"dpg-1": res})
        run(api, CFG, NOW, mode="reschedule", notifier=n)
        self.assertIn("for Postgres *<https://dashboard.render.com/d/dpg-1|main-db>*", n.posts[0])

    def test_key_value_name_is_linked_and_escaped(self):
        from scheduler import Resource
        n = CapturingNotifier(state=None)
        res = Resource("red-1", "Key Value", "cache<&>", "https://dashboard.render.com/r/red-1")
        api = FakeAPI([mr("mrn-a", "red-1", "2026-01-06T15:00:00Z")], resources={"red-1": res})
        run(api, Config({"default": WEEKEND_NY}), NOW, mode="notify", notifier=n)
        self.assertIn("for Key Value *<https://dashboard.render.com/r/red-1|cache&lt;&amp;&gt;>*", n.posts[0])


class CrowdedMessageTests(unittest.TestCase):
    def test_crowded_message(self):
        from zoneinfo import ZoneInfo
        from notify import Outcome, format_message
        o = Outcome(mr("mrn-b", "dpg-b", "2026-01-04T06:00:00Z"), "crowded", utc(2026, 1, 4, 6, 0), ZoneInfo("UTC"),
                    new_time=utc(2026, 1, 4, 6, 20), detail="less than 20 minutes from other maintenance")
        msg = format_message(o)
        self.assertIn("too close to other maintenance", msg["text"])
        body = json.dumps(msg)
        self.assertIn("Next free start time", body)
        self.assertIn("Less than 20 minutes from other maintenance. Not changed", body)


if __name__ == "__main__":
    unittest.main()
