"""Optional Slack notifications through a Slack app, de-duplicated with a small state store.

Posts with the Web API method chat.postMessage, using a bot token
(SLACK_BOT_TOKEN, scope chat:write) and a channel ID (SLACK_CHANNEL).

SLACK_NOTIFY picks how often a maintenance run is posted:
  every_run (default): every run that needs attention is posted each time the
      job runs, until it is resolved.
  on_change: each run is posted once, and again only if its outcome changes.

Cron jobs keep nothing between runs, so knowing which runs were already posted
needs a state store (REDIS_URL, a Render Key Value instance). on_change needs
it; without it the job falls back to every_run. With state, later posts about
a run go in a thread under its first post and are also sent to the channel, and
a run already inside the window is announced once when first seen. Without
state, runs inside the window are not posted.
"""

from __future__ import annotations

import json
import logging
import os
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Optional
from zoneinfo import ZoneInfo

from window import fmt_ts

log = logging.getLogger("maintenance-scheduler")

STATE_TTL = timedelta(days=90)
KEY_PREFIX = "maintenance-scheduler:run:"
SLACK_API = "https://slack.com/api/chat.postMessage"
REPEAT_MODES = ("every_run", "on_change")


@dataclass
class Outcome:
    run: dict
    status: str  # kept | outside_window | crowded | rescheduled | failed | not_applied | no_slot
    scheduled_at: datetime
    tz: ZoneInfo
    new_time: Optional[datetime] = None
    deadline: Optional[datetime] = None
    detail: str = ""
    resource: Any = None  # scheduler.Resource: id, kind, name, url

    @property
    def fingerprint(self) -> str:
        """What we remember about a run. A change in it is worth a new post."""
        return f"{self.status}|{fmt_ts(self.new_time or self.scheduled_at)}"


class RedisState:
    def __init__(self, url: str):
        import redis  # only needed when state is configured

        self.client = redis.Redis.from_url(url, decode_responses=True, socket_timeout=10)

    def get(self, run_id: str) -> Optional[str]:
        return self.client.get(KEY_PREFIX + run_id)

    def set(self, run_id: str, value: str) -> None:
        self.client.set(KEY_PREFIX + run_id, value, ex=int(STATE_TTL.total_seconds()))


class SlackNotifier:
    def __init__(self, token: str, channel: str, state=None, repeat: bool = True):
        self.token = token
        self.channel = channel
        self.state = state
        self.repeat = repeat  # every_run; False is on_change (needs state)

    def handle(self, o: Outcome) -> None:
        run_id = o.run.get("id", "?")
        previous, thread_ts = None, None
        if self.state is not None:
            try:
                saved = self.state.get(run_id)
            except Exception as exc:  # state is a convenience; never fail the job on it
                log.warning("state lookup failed for %s: %s", run_id, exc)
                return
            previous, thread_ts = _split_state(saved)
            # A run in the window never needs a reminder; it follows the change rule.
            if not (self.repeat and o.status != "kept") and not _should_post(o, previous):
                return
        elif o.status == "kept":  # without memory, only post what needs attention
            return

        if self.state is None:
            label = "Update"
        elif previous is None:
            label = "New"
        elif previous == o.fingerprint:
            label = "Reminder"
        else:
            label = "Update"
        ts = self._post(format_message(o, label), thread_ts)
        if ts is None:
            return  # leave state unchanged so the next run tries again
        if self.state is not None:
            try:
                self.state.set(run_id, f"{o.fingerprint}|{thread_ts or ts}")
            except Exception as exc:
                log.warning("state save failed for %s: %s", run_id, exc)

    def _post(self, message: dict, thread_ts: Optional[str] = None) -> Optional[str]:
        """Post a message and return its ts, or None if Slack did not take it."""
        body = {"channel": self.channel, "unfurl_links": False, **message}
        if thread_ts:
            body.update(thread_ts=thread_ts, reply_broadcast=True)
        req = urllib.request.Request(
            SLACK_API,
            data=json.dumps(body).encode(),
            headers={
                "Content-Type": "application/json; charset=utf-8",
                "Authorization": f"Bearer {self.token}",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                reply = json.load(resp)
        except Exception as exc:
            log.warning("Slack post failed: %s", exc)
            return None
        # Slack answers HTTP 200 even for errors; the result is in "ok".
        if not reply.get("ok"):
            log.warning("Slack post failed: %s%s", reply.get("error"), _hint(reply.get("error")))
            return None
        return reply.get("ts")


def _hint(error: Optional[str]) -> str:
    return {
        "not_in_channel": " (invite the app to the channel, or add the chat:write.public scope)",
        "channel_not_found": " (check SLACK_CHANNEL; private channels need the app invited)",
        "invalid_auth": " (check SLACK_BOT_TOKEN)",
        "not_authed": " (check SLACK_BOT_TOKEN)",
        "missing_scope": " (the app needs the chat:write scope)",
    }.get(error or "", "")


def _split_state(saved: Optional[str]):
    """State is "status|time|ts". Entries saved before threading have no ts."""
    if saved is None:
        return None, None
    parts = saved.split("|")
    return "|".join(parts[:2]), (parts[2] if len(parts) > 2 and parts[2] else None)


def _should_post(o: Outcome, previous: Optional[str]) -> bool:
    if previous is None:
        return True  # first time we see this run
    if o.status == "kept" and previous.split("|")[0] in ("kept", "rescheduled"):
        return False  # it sits in the window because we moved it there
    return previous != o.fingerprint


# status -> (emoji, headline, attachment color)
STYLES = {
    "outside_window": (":warning:", "Maintenance outside your window", "#E8A317"),
    "crowded": (":warning:", "Maintenance too close to other maintenance", "#E8A317"),
    "no_slot": (":warning:", "No maintenance window before the deadline", "#E8A317"),
    "rescheduled": (":white_check_mark:", "Maintenance moved into your window", "#2EB67D"),
    "failed": (":x:", "Could not reschedule maintenance", "#E01E5A"),
    "not_applied": (":x:", "Reschedule did not take effect", "#E01E5A"),
    "kept": (":calendar:", "Maintenance already in your window", "#1D9BD1"),
}


def format_message(o: Outcome, label: str = "Update") -> dict:
    """A chat.postMessage payload: a headline, then a colored card with the details.

    The headline is also the text Slack shows in notifications.
    """
    icon, title, color = STYLES.get(o.status, STYLES["kept"])
    prefix = "Reminder: " if label == "Reminder" else ""
    headline = f"{icon} {prefix}*{title}* for {_resource(o)}"

    fields = [_field("Scheduled for", _when(o.scheduled_at, o.tz))]
    if o.deadline:
        fields.append(_field("Must happen before", _when(o.deadline, o.tz)))
    if o.status == "outside_window":
        fields.append(_field("Next window that fits", _when(o.new_time, o.tz)))
    elif o.status == "crowded":
        fields.append(_field("Next free start time", _when(o.new_time, o.tz)))
    elif o.status in ("rescheduled", "not_applied") and o.new_time:
        fields.append(_field("Moved to" if o.status == "rescheduled" else "Asked to move to",
                             _when(o.new_time, o.tz)))

    blocks = [{"type": "section", "fields": fields}]
    note = _note(o)
    if note:
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": note}})
    what = o.run.get("type") or "maintenance"
    blocks.append({"type": "context", "elements": [{
        "type": "mrkdwn", "text": f"{label} · {_esc(what)} · run `{o.run.get('id')}`",
    }]})
    return {"text": headline, "attachments": [{"color": color, "blocks": blocks}]}


def _note(o: Outcome) -> str:
    detail = _esc(o.detail[:1].upper() + o.detail[1:]) if o.detail else ""
    if o.status == "crowded":
        return (f"{detail[:1].upper() + detail[1:]}. Not changed: the job is in notify mode. "
                "Reschedule it in the Dashboard, or set `MODE` to `reschedule`.")
    if o.status == "outside_window":
        return ("Not changed: the job is in notify mode. Reschedule it in the Dashboard, "
                "or set `MODE` to `reschedule`.")
    if o.status == "no_slot":
        return f"{detail}, so it stays at Render's time."
    if o.status == "failed":
        return f"Render rejected the change: {detail}"
    if o.status == "not_applied":
        return f"{detail}."
    return ""


def _field(name: str, value: str) -> dict:
    return {"type": "mrkdwn", "text": f"*{name}*\n{value}"}


def _when(t: Optional[datetime], tz: ZoneInfo) -> str:
    """Two lines: the time in the window's zone, then UTC in italics."""
    if t is None:
        return "-"
    local, u = t.astimezone(tz), t.astimezone(timezone.utc)
    text = f"{local:%a %b} {local.day} {local:%Y}, {local:%H:%M %Z}"
    if tz.key != "UTC":
        text += f"\n_{u:%b} {u.day}, {u:%H:%M} UTC_"
    return text


def _esc(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _resource(o: Outcome) -> str:
    res = o.resource
    if res is None:
        return f"`{o.run.get('resourceId')}`"
    name = _esc(res.name) if res.name else res.id
    if res.url:
        name = f"<{res.url}|{name}>"
    elif not res.name:
        name = f"`{name}`"
    return f"{_esc(res.kind)} *{name}*" if res.name else f"{_esc(res.kind)} {name}"


def notifier_from_env() -> Optional[SlackNotifier]:
    token = os.environ.get("SLACK_BOT_TOKEN", "").strip()
    channel = os.environ.get("SLACK_CHANNEL", "").strip()
    if os.environ.get("SLACK_WEBHOOK_URL") and not token:
        log.warning("SLACK_WEBHOOK_URL is no longer used; set SLACK_BOT_TOKEN and SLACK_CHANNEL")
    if not token and not channel:
        return None
    if not token or not channel:
        log.warning("Slack is off: set both SLACK_BOT_TOKEN and SLACK_CHANNEL")
        return None
    how = os.environ.get("SLACK_NOTIFY", "every_run").strip().lower() or "every_run"
    if how not in REPEAT_MODES:
        log.warning("SLACK_NOTIFY must be one of %s, not %r; using every_run", ", ".join(REPEAT_MODES), how)
        how = "every_run"
    redis_url = os.environ.get("REDIS_URL")
    state = RedisState(redis_url) if redis_url else None
    if state is None:
        if how == "on_change":
            log.warning("SLACK_NOTIFY=on_change needs REDIS_URL; posting every run instead")
        log.info("REDIS_URL not set: Slack posts repeat every run; runs in the window are not posted")
    log.info("Slack: %s", how)
    return SlackNotifier(token, channel, state, repeat=(how == "every_run"))
