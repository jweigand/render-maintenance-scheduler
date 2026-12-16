"""Maintenance-window math. Pure functions, no I/O, so it is easy to test."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import Dict, Iterable, List, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

DAY_NAMES = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}

Occurrence = Tuple[datetime, datetime]  # (opens, closes), both UTC


@dataclass(frozen=True)
class Window:
    """A weekly window. `days` are the days the window *opens* on.

    If `end` <= `start`, the window runs past midnight into the next day
    (for example 23:00-02:00).
    """

    days: frozenset
    start: time
    end: time

    @classmethod
    def from_dict(cls, raw: dict) -> "Window":
        days = raw.get("days") or list(DAY_NAMES)
        try:
            day_nums = frozenset(DAY_NAMES[d.strip().lower()[:3]] for d in days)
        except KeyError as exc:
            raise ValueError(f"unknown day {exc} in window {raw}") from None
        return cls(day_nums, _parse_hhmm(raw["start"]), _parse_hhmm(raw["end"]))


def parse_windows(text: str) -> List[dict]:
    """Parse the short window format used by MAINTENANCE_WINDOW.

    Windows are separated by ";". Each is optional days, then HH:MM-HH:MM:
      "sat,sun 02:00-05:00"        weekends, 02:00 to 05:00
      "mon-fri 23:00-01:00"        weeknights, running past midnight
      "03:00-04:00"                every day
      "sat 02:00-06:00; wed 22:00-23:30"
    Returns window dicts in the maintenance.json format.
    """
    windows = []
    for part in text.replace("\n", ";").split(";"):
        part = part.strip()
        if not part:
            continue
        *day_words, hours = part.split()
        if "-" not in hours or len(day_words) > 1:
            raise ValueError(f"can't read window {part!r}; expected something like 'sat,sun 02:00-05:00'")
        start, end = (h.strip() for h in hours.split("-", 1))
        window = {"start": start, "end": end}
        if day_words:
            window["days"] = _parse_days(day_words[0], part)
        Window.from_dict(window)  # validate now, with a clear error
        windows.append(window)
    if not windows:
        raise ValueError("MAINTENANCE_WINDOW is set but has no windows")
    return windows


def _parse_days(text: str, part: str) -> List[str]:
    names = list(DAY_NAMES)
    days: List[str] = []
    for item in text.lower().split(","):
        first, _, last = item.strip().partition("-")
        try:
            a = DAY_NAMES[first[:3]]
            b = DAY_NAMES[last[:3]] if last else a
        except KeyError:
            raise ValueError(f"unknown day in window {part!r}; use mon, tue, wed, thu, fri, sat, sun") from None
        i = a
        while True:  # a range like fri-mon wraps past Sunday
            days.append(names[i])
            if i == b:
                break
            i = (i + 1) % 7
    return days


@dataclass(frozen=True)
class Policy:
    tz: ZoneInfo
    windows: Tuple[Window, ...]

    @classmethod
    def from_dict(cls, raw: dict) -> "Policy":
        windows = tuple(Window.from_dict(w) for w in raw.get("windows", []))
        if not windows:
            raise ValueError("a policy needs at least one window")
        name = raw.get("timezone", "UTC")
        try:
            tz = ZoneInfo(name)
        except Exception:
            raise ValueError(f"unknown time zone {name!r}; use an IANA name like America/New_York") from None
        return cls(tz, windows)

    def occurrences(self, start: datetime, end: datetime) -> List[Occurrence]:
        """Window occurrences that overlap [start, end], sorted by open time."""
        found = []
        day = start.astimezone(self.tz).date() - timedelta(days=1)
        last = end.astimezone(self.tz).date()
        while day <= last:
            for w in self.windows:
                if day.weekday() not in w.days:
                    continue
                opens = _local(day, w.start, self.tz)
                close_day = day + timedelta(days=1) if w.end <= w.start else day
                closes = _local(close_day, w.end, self.tz)
                if closes > start and opens <= end:
                    found.append((opens, closes))
            day += timedelta(days=1)
        return sorted(set(found))

    def contains(self, t: datetime) -> bool:
        return any(o <= t < c for o, c in self.occurrences(t, t))


@dataclass(frozen=True)
class Decision:
    action: str  # "keep" | "reschedule" | "no_slot"
    reason: str
    new_time: Optional[datetime] = None
    crowded: bool = False  # inside the window, but too close to other maintenance


def decide(
    policy: Policy,
    now: datetime,
    scheduled_at: datetime,
    deadline: Optional[datetime],
    min_lead: timedelta = timedelta(hours=1),
    horizon: timedelta = timedelta(days=60),
    strategy: str = "earliest",
) -> Decision:
    """Decide whether and where to move one maintenance run."""
    if policy.contains(scheduled_at):
        return Decision("keep", "already inside a maintenance window")

    earliest = now + min_lead
    latest = deadline if deadline else now + horizon
    # Render requires scheduledAt to be strictly before pendingMaintenanceBy.
    slots = [o for o, _ in policy.occurrences(earliest, latest) if earliest <= o < latest]
    if not slots:
        why = f"before deadline {_fmt(deadline)}" if deadline else f"in the next {horizon.days} days"
        return Decision("no_slot", f"no window opens {why}")

    if strategy == "nearest":
        pick = min(slots, key=lambda s: abs(s - scheduled_at))
    elif strategy == "latest":
        pick = slots[-1]
    else:
        pick = slots[0]
    return Decision("reschedule", f"move to window opening {_fmt(pick)}", pick)


@dataclass(frozen=True)
class Item:
    """One maintenance run to place. `key` is whatever the caller uses to find it again."""

    key: str
    policy: Policy
    scheduled_at: datetime
    deadline: Optional[datetime]


def plan(
    items: Sequence[Item],
    now: datetime,
    min_lead: timedelta = timedelta(hours=1),
    horizon: timedelta = timedelta(days=60),
    strategy: str = "earliest",
    gap: timedelta = timedelta(0),
    end_buffer: timedelta = timedelta(0),
) -> Dict[str, Decision]:
    """Decide where every run goes, keeping starts at least `gap` apart.

    With no gap, each run is decided on its own, as `decide` does. With a gap,
    start times are slots `gap` apart from each window's opening, and none
    starts later than `end_buffer` before the window closes. Runs already at an
    allowed time hold it, earliest first. Runs too close to one of those, or
    outside the window, then take free slots, earliest deadline first.
    """
    if gap <= timedelta(0):
        return {i.key: decide(i.policy, now, i.scheduled_at, i.deadline, min_lead, horizon, strategy)
                for i in items}

    taken: List[datetime] = []

    def free(t: datetime) -> bool:
        return all(abs(t - u) >= gap for u in taken)

    decisions: Dict[str, Decision] = {}
    waiting: List[Tuple[Item, bool]] = []  # (item, crowded)
    earliest = now + min_lead
    for i in sorted(items, key=lambda i: i.scheduled_at):
        if not _allowed(i.policy, i.scheduled_at, end_buffer):
            waiting.append((i, False))
        elif free(i.scheduled_at) or i.scheduled_at < earliest:  # too soon to move anyway
            taken.append(i.scheduled_at)
            decisions[i.key] = Decision("keep", "already inside a maintenance window")
        else:
            waiting.append((i, True))

    far = now + timedelta(days=36500)
    for i, crowded in sorted(waiting, key=lambda w: (w[0].deadline or far, w[0].scheduled_at)):
        latest = i.deadline if i.deadline else now + horizon
        # Render requires scheduledAt to be strictly before pendingMaintenanceBy.
        slots = [s for s in slot_times(i.policy, earliest, latest, gap, end_buffer) if earliest <= s < latest]
        open_slots = [s for s in slots if free(s)]
        if not open_slots:
            why = f"before deadline {_fmt(i.deadline)}" if i.deadline else f"in the next {horizon.days} days"
            if slots:
                reason = f"every start time {why} is taken by other maintenance"
            else:
                reason = f"no window opens {why}"
            taken.append(i.scheduled_at)  # it will run where it is
            decisions[i.key] = Decision("no_slot", reason)
            continue
        if strategy == "nearest":
            pick = min(open_slots, key=lambda s: abs(s - i.scheduled_at))
        elif strategy == "latest":
            pick = open_slots[-1]
        else:
            pick = open_slots[0]
        taken.append(pick)
        minutes = int(gap.total_seconds() // 60)
        if crowded:
            reason = f"less than {minutes} minutes from other maintenance"
        else:
            reason = f"move to {_fmt(pick)}"
        decisions[i.key] = Decision("reschedule", reason, pick, crowded)
    return decisions


def slot_times(policy: Policy, start: datetime, end: datetime, gap: timedelta,
               end_buffer: timedelta = timedelta(0)) -> List[datetime]:
    """Start times `gap` apart from each window opening in [start, end], none
    later than `end_buffer` before the window closes."""
    found = []
    for opens, closes in policy.occurrences(start, end):
        t = opens
        while t < closes and t <= closes - end_buffer:
            if start <= t <= end:
                found.append(t)
            t += gap
    return sorted(set(found))


def _allowed(policy: Policy, t: datetime, end_buffer: timedelta) -> bool:
    """Inside a window and not later than `end_buffer` before it closes."""
    return any(o <= t < c and t <= c - end_buffer for o, c in policy.occurrences(t, t))


def _parse_hhmm(value: str) -> time:
    hh, mm = value.strip().split(":")
    return time(int(hh), int(mm))


def _local(day: date, t: time, tz: ZoneInfo) -> datetime:
    # Interpret wall-clock time in tz, then normalise to UTC. A time that falls
    # in a DST gap resolves forward by the gap (standard zoneinfo behaviour).
    naive = datetime.combine(day, t)
    utc = naive.replace(tzinfo=tz).astimezone(timezone.utc)
    return utc


def _fmt(t: Optional[datetime]) -> str:
    return t.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if t else "-"


def parse_ts(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)


def fmt_ts(t: datetime) -> str:
    return _fmt(t)


def human(t: Optional[datetime], tz: ZoneInfo) -> str:
    """Readable time in the window's zone, with UTC alongside.

    Example: "Sat Dec 12 2026, 02:00 EST (Dec 12 07:00 UTC)".
    """
    if t is None:
        return "-"
    local, u = t.astimezone(tz), t.astimezone(timezone.utc)
    text = f"{local:%a %b} {local.day} {local:%Y, %H:%M %Z}"
    if tz.key != "UTC":
        text += f" ({u:%b} {u.day} {u:%H:%M} UTC)"
    return text


__all__: Iterable[str] = ["Window", "Policy", "Decision", "Item", "decide", "plan", "slot_times", "parse_ts",
                          "fmt_ts", "human", "parse_windows"]
