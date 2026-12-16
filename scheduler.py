"""Move scheduled Render maintenance runs into customer-defined windows.

Runs once and exits, so it fits a Render cron job. See README.md.
"""

from __future__ import annotations

import json
import logging
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple

from notify import Outcome, notifier_from_env
from window import Item, Policy, fmt_ts, human, parse_ts, parse_windows, plan

API_BASE = os.environ.get("RENDER_API_BASE", "https://api.render.com/v1")
# How long to wait for Render to apply a reschedule before calling it failed.
VERIFY_SECONDS = float(os.environ.get("VERIFY_SECONDS", "60"))
log = logging.getLogger("maintenance-scheduler")


class Config:
    def __init__(self, raw: dict):
        self.default: Optional[Policy] = Policy.from_dict(raw["default"]) if raw.get("default") else None
        self.resources: Dict[str, Policy] = {
            rid: Policy.from_dict(p) for rid, p in (raw.get("resources") or {}).items()
        }
        self.exclude = set(raw.get("excludeResourceIds") or [])
        self.owner_ids: List[str] = list(raw.get("ownerIds") or [])
        self.strategy = raw.get("strategy", "earliest")
        if self.strategy not in ("earliest", "nearest", "latest"):
            raise ValueError(f"strategy must be earliest, nearest or latest, not {self.strategy!r}")
        self.min_lead = timedelta(minutes=int(raw.get("minLeadMinutes", 60)))
        self.horizon = timedelta(days=int(raw.get("horizonDays", 60)))
        # Spread starts at least this far apart; 0 is off.
        self.stagger = timedelta(minutes=int(raw.get("staggerMinutes", 0)))
        # With stagger on, nothing starts later than this before the window closes.
        self.end_buffer = timedelta(minutes=int(raw.get("staggerEndBufferMinutes", 0)))
        if self.stagger < timedelta(0) or self.end_buffer < timedelta(0):
            raise ValueError("staggerMinutes and staggerEndBufferMinutes can't be negative")
        if not self.default and not self.resources:
            raise ValueError("config needs a 'default' policy, a 'resources' map, or both")

    def policy_for(self, resource_id: str) -> Optional[Policy]:
        if resource_id in self.exclude:
            return None
        return self.resources.get(resource_id, self.default)


def describe_policy(p) -> str:
    names = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
    parts = []
    for w in p.windows:
        days = ",".join(names[d] for d in sorted(w.days)) if len(w.days) < 7 else "every day"
        parts.append(f"{days} {w.start:%H:%M}-{w.end:%H:%M}")
    return f"{'; '.join(parts)} ({p.tz.key})"


def load_config(env=os.environ) -> Config:
    """maintenance.json (or MAINTENANCE_CONFIG), then the window variables on top.

    MAINTENANCE_WINDOW and MAINTENANCE_TIMEZONE replace the file's default
    policy, so a deploy from the button can set the window without editing files.
    """
    inline = env.get("MAINTENANCE_CONFIG", "").strip()
    if inline:
        raw = json.loads(inline)
    else:
        with open(env.get("MAINTENANCE_CONFIG_FILE", "maintenance.json")) as fh:
            raw = json.load(fh)
    window = env.get("MAINTENANCE_WINDOW", "").strip()
    tz = env.get("MAINTENANCE_TIMEZONE", "").strip()
    default = raw.get("default") or {}
    if window:
        raw["default"] = {"timezone": tz or default.get("timezone", "UTC"), "windows": parse_windows(window)}
    elif tz and default:
        raw["default"] = {**default, "timezone": tz}
    for var, key in (("STAGGER_MINUTES", "staggerMinutes"),
                     ("STAGGER_END_BUFFER_MINUTES", "staggerEndBufferMinutes")):
        value = env.get(var, "").strip()
        if value:
            try:
                raw[key] = int(value)
            except ValueError:
                raise ValueError(f"{var} must be a whole number of minutes, not {value!r}") from None
    return Config(raw)


DASHBOARD = "https://dashboard.render.com"
# Used when the API response has no dashboardUrl (Key Value responses have none).
DASHBOARD_PATHS = {"dpg-": "/d/{}", "red-": "/r/{}"}
# The only resources the job handles, by resourceId prefix -> (API path, kind
# shown to people). Maintenance on other resource types is skipped.
RESOURCE_KINDS = {
    "dpg-": ("/postgres/{}", "Postgres"),
    "red-": ("/key-value/{}", "Key Value"),
}


class Resource:
    def __init__(self, resource_id: str, kind: str = "resource", name: Optional[str] = None,
                 url: Optional[str] = None):
        self.id, self.kind, self.name, self.url = resource_id, kind, name, url

    def __str__(self) -> str:
        return f'{self.kind} "{self.name}" ({self.id})' if self.name else f"{self.kind} {self.id}"


class RenderAPI:
    def __init__(self, api_key: str):
        self.api_key = api_key
        self._resources: Dict[str, Resource] = {}

    def describe_resource(self, resource_id: str) -> Resource:
        """Name and kind of a resource, for people. Falls back to the bare ID."""
        if resource_id in self._resources:
            return self._resources[resource_id]
        path, kind = next(
            (v for p, v in RESOURCE_KINDS.items() if resource_id.startswith(p)), (None, "resource")
        )
        res = Resource(resource_id, kind)
        if path:
            try:
                body = self._request("GET", path.format(resource_id), attempts=2) or {}
                res.name = body.get("name")
                res.url = body.get("dashboardUrl")
            except RuntimeError as exc:
                log.warning("could not look up %s (needs Read on it?): %s", resource_id, exc)
        if not res.url:
            res.url = next((DASHBOARD + p.format(resource_id)
                            for prefix, p in DASHBOARD_PATHS.items() if resource_id.startswith(prefix)), None)
        self._resources[resource_id] = res
        return res

    def _request(self, method: str, path: str, query=None, body=None, attempts: int = 4):
        url = API_BASE + path
        if query:
            url += "?" + urllib.parse.urlencode(query)
        data = json.dumps(body).encode() if body is not None else None
        for attempt in range(1, attempts + 1):
            req = urllib.request.Request(url, data=data, method=method)
            req.add_header("Authorization", f"Bearer {self.api_key}")
            req.add_header("Accept", "application/json")
            if data is not None:
                req.add_header("Content-Type", "application/json")
            try:
                with urllib.request.urlopen(req, timeout=30) as resp:
                    raw = resp.read()
                    return json.loads(raw) if raw else None
            except urllib.error.HTTPError as err:
                retryable = err.code == 429 or err.code >= 500
                if not retryable or attempt == attempts:
                    detail = err.read().decode(errors="replace")[:500]
                    raise RuntimeError(f"{method} {path} -> HTTP {err.code}: {detail}") from None
                wait = float(err.headers.get("Retry-After") or 2 ** attempt)
                log.warning("%s %s -> HTTP %s, retrying in %.0fs", method, path, err.code, wait)
                time.sleep(wait)

    def list_scheduled(self, owner_ids: List[str]) -> List[dict]:
        query = {"state": "scheduled"}
        if owner_ids:
            query["ownerId"] = ",".join(owner_ids)
        return self._request("GET", "/maintenance", query) or []

    def reschedule(self, run_id: str, when: datetime) -> None:
        self._request("PATCH", f"/maintenance/{run_id}", body={"scheduledAt": fmt_ts(when)})

    def wait_for_schedule(self, run_id: str, when: datetime, timeout: float = None,
                          interval: float = 5) -> Tuple[bool, dict]:
        """PATCH is asynchronous: a 202 only means Render received it. Poll the
        run until it shows the new time, leaves the scheduled state, or we time out."""
        timeout = VERIFY_SECONDS if timeout is None else timeout
        stop_at = time.monotonic() + timeout
        while True:
            current = self._request("GET", f"/maintenance/{run_id}") or {}
            at = parse_ts(current.get("scheduledAt"))
            if at and abs((at - when).total_seconds()) < 60:
                return True, current
            if current.get("state", "scheduled") != "scheduled" or time.monotonic() >= stop_at:
                return False, current
            time.sleep(interval)


MODES = ("notify", "reschedule")


def run(api: RenderAPI, cfg: Config, now: datetime, mode: str = "notify", notifier=None) -> int:
    """notify: report runs outside the window, change nothing. reschedule: move them."""
    found = api.list_scheduled(cfg.owner_ids)
    runs = [r for r in found if r.get("resourceId", "").startswith(tuple(RESOURCE_KINDS))]
    log.info("found %d scheduled maintenance run(s) on Postgres or Key Value", len(runs))
    if len(runs) < len(found):
        log.info("skipped %d on other resource types (only Postgres and Key Value are handled)",
                 len(found) - len(runs))
    todo = []
    for mr in runs:
        rid, mid = mr.get("resourceId", "?"), mr.get("id", "?")
        policy = cfg.policy_for(rid)
        if policy is None:
            log.info("%s on %s: no policy for this resource, leaving it", mid, rid)
            continue
        todo.append((mr, policy, parse_ts(mr["scheduledAt"]), parse_ts(mr.get("pendingMaintenanceBy"))))
    items = [Item(str(n), p, at, by) for n, (_, p, at, by) in enumerate(todo)]
    decisions = plan(items, now, cfg.min_lead, cfg.horizon, cfg.strategy, cfg.stagger, cfg.end_buffer)

    failures = 0
    for n, (mr, policy, scheduled_at, deadline) in enumerate(todo):
        rid, mid = mr.get("resourceId", "?"), mr.get("id", "?")
        resource = api.describe_resource(rid)
        d = decisions[str(n)]
        outcome = Outcome(mr, "kept", scheduled_at, policy.tz, deadline=deadline, detail=d.reason,
                          resource=resource)
        head = (f"{mid}: {mr.get('type') or 'maintenance'} on {resource}, "
                f"scheduled {human(scheduled_at, policy.tz)}")
        if deadline:
            head += f", deadline {human(deadline, policy.tz)}"
        if d.action == "keep":
            log.info("%s. Already inside the maintenance window.", head)
        elif d.action == "no_slot":
            outcome.status = "no_slot"
            log.warning("%s. %s; leaving it as is.", head, d.reason[:1].upper() + d.reason[1:])
        elif mode == "notify" and d.crowded:
            outcome.status, outcome.new_time = "crowded", d.new_time
            log.warning("%s. Less than %d minutes from other maintenance; next free start is %s. "
                        "Not changed (notify mode).", head, int(cfg.stagger.total_seconds() // 60),
                        human(d.new_time, policy.tz))
        elif mode == "notify":
            outcome.status, outcome.new_time = "outside_window", d.new_time
            log.warning("%s. Outside the maintenance window; next window that fits is %s. "
                        "Not changed (notify mode).", head, human(d.new_time, policy.tz))
        else:
            outcome.new_time = d.new_time
            try:
                api.reschedule(mid, d.new_time)
                applied, current = api.wait_for_schedule(mid, d.new_time)
            except RuntimeError as exc:
                failures += 1
                outcome.status, outcome.detail = "failed", str(exc)
                log.error("%s. Reschedule failed: %s", head, exc)
            else:
                if applied:
                    outcome.status = "rescheduled"
                    log.info("%s. Rescheduled to %s (confirmed).", head, human(d.new_time, policy.tz))
                else:
                    failures += 1
                    now_at = parse_ts(current.get("scheduledAt"))
                    outcome.status = "not_applied"
                    outcome.detail = (
                        f"Requested a move to {human(d.new_time, policy.tz)}, "
                        f"but it is still scheduled for {human(now_at, policy.tz)} "
                        f"(state: {current.get('state', 'unknown')})"
                    )
                    log.error("%s. Reschedule NOT applied: %s.", head, outcome.detail)
        if notifier is not None:
            notifier.handle(outcome)
    return failures


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    api_key = os.environ.get("RENDER_API_KEY")
    if not api_key:
        log.error("RENDER_API_KEY is not set")
        return 2
    mode = os.environ.get("MODE", "").strip().lower() or "notify"
    if mode not in MODES:
        log.error("MODE must be one of %s, not %r", ", ".join(MODES), mode)
        return 2
    if "DRY_RUN" in os.environ:
        log.warning("DRY_RUN is no longer used and is ignored; set MODE=notify or MODE=reschedule")
    notifier = notifier_from_env()
    if mode == "notify" and notifier is None:
        log.warning("notify mode without Slack: findings go to these logs only")
    log.info("mode: %s", mode)
    try:
        cfg = load_config()
    except (OSError, ValueError) as exc:  # json.JSONDecodeError is a ValueError
        log.error("bad maintenance window config: %s", exc)
        return 2
    if cfg.default:
        log.info("default window: %s", describe_policy(cfg.default))
    if cfg.stagger:
        log.info("stagger: starts at least %d minutes apart, none in the last %d minutes of a window",
                 cfg.stagger.total_seconds() // 60, cfg.end_buffer.total_seconds() // 60)
    failures = run(RenderAPI(api_key), cfg, datetime.now(timezone.utc), mode, notifier)
    # A non-zero exit marks the cron run as failed in the Render dashboard.
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
