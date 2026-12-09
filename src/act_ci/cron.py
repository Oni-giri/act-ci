"""A small parser for standard 5-field cron expressions, always in UTC (ACT-39).

Fields: minute (0-59), hour (0-23), day of month (1-31), month (1-12 or JAN-DEC) and day of
week (0-7 or SUN-SAT, where 0 and 7 are Sunday). Each field is ``*`` or a comma-separated list
of numbers, ranges (``1-5``) and steps (``*/15``, ``0-30/10``, ``5/20``). The shortcuts
``@hourly``, ``@daily``, ``@midnight``, ``@weekly``, ``@monthly``, ``@yearly`` and ``@annually``
also work.

Like classic cron, when both day of month and day of week are restricted (neither starts with
``*``), a day matches if either one matches.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

MAX_EXPRESSION_CHARS = 100

_MONTH_NAMES = {
    name: i + 1
    for i, name in enumerate(
        ("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC")
    )
}
_DOW_NAMES = {name: i for i, name in enumerate(("SUN", "MON", "TUE", "WED", "THU", "FRI", "SAT"))}

_SHORTCUTS = {
    "@hourly": "0 * * * *",
    "@daily": "0 0 * * *",
    "@midnight": "0 0 * * *",
    "@weekly": "0 0 * * 0",
    "@monthly": "0 0 1 * *",
    "@yearly": "0 0 1 1 *",
    "@annually": "0 0 1 1 *",
}

# (label, lowest, highest, names)
_FIELDS: tuple[tuple[str, int, int, dict[str, int] | None], ...] = (
    ("minute", 0, 59, None),
    ("hour", 0, 23, None),
    ("day of month", 1, 31, None),
    ("month", 1, 12, _MONTH_NAMES),
    ("day of week", 0, 7, _DOW_NAMES),
)

# A 28-year span holds every combination of weekday, date and leap day (2001-2028 has no
# skipped Gregorian leap year), so a schedule that never matches a day in it never runs.
_SCAN_START = date(2001, 1, 1)
_SCAN_END = date(2028, 12, 31)


class CronError(ValueError):
    """An invalid cron expression. The message is shown to the admin as is."""


def _is_number(text: str) -> bool:
    """ASCII digits only: ``str.isdigit()`` also accepts ``²`` or ``①``, which ``int()`` refuses."""
    return text.isascii() and text.isdigit()


def _parse_value(text: str, label: str, lo: int, hi: int, names: dict[str, int] | None) -> int:
    upper = text.upper()
    if names and upper in names:
        return names[upper]
    if not _is_number(text):
        hint = " or a name like " + next(iter(names)) if names else ""
        raise CronError(f"{label}: '{text}' isn't a number{hint}")
    value = int(text)
    if not lo <= value <= hi:
        raise CronError(f"{label}: {value} is out of range {lo}-{hi}")
    return value


def _parse_field(text: str, label: str, lo: int, hi: int, names: dict[str, int] | None) -> set[int]:
    values: set[int] = set()
    for item in text.split(","):
        if not item:
            raise CronError(f"{label}: empty item in '{text}'")
        base, slash, step_text = item.partition("/")
        step = 1
        if slash:
            if not _is_number(step_text) or int(step_text) < 1:
                raise CronError(f"{label}: step '{step_text}' must be a whole number from 1")
            step = int(step_text)
        if base == "*":
            start, end = lo, hi
        elif "-" in base:
            a, _, b = base.partition("-")
            start = _parse_value(a, label, lo, hi, names)
            end = _parse_value(b, label, lo, hi, names)
            if start > end:
                raise CronError(f"{label}: range {base} goes backwards")
        else:
            start = _parse_value(base, label, lo, hi, names)
            end = hi if slash else start
        if step > hi - lo + 1 and slash:
            raise CronError(f"{label}: step {step} is larger than the field")
        values.update(range(start, end + 1, step))
    return values


@dataclass(frozen=True)
class CronExpression:
    text: str
    minutes: tuple[int, ...]
    hours: tuple[int, ...]
    days: frozenset[int]
    months: frozenset[int]
    weekdays: frozenset[int]  # 0 = Sunday ... 6 = Saturday
    days_restricted: bool
    weekdays_restricted: bool

    @classmethod
    def parse(cls, raw: str) -> "CronExpression":
        text = " ".join((raw or "").split())
        if not text:
            raise CronError("Enter a cron expression, for example '0 3 * * *' (03:00 UTC every day)")
        if len(text) > MAX_EXPRESSION_CHARS:
            raise CronError(f"A cron expression can't be longer than {MAX_EXPRESSION_CHARS} characters")
        expanded = _SHORTCUTS.get(text.lower(), text)
        if expanded.startswith("@"):
            raise CronError(f"Unknown shortcut '{text}'; use one of {', '.join(_SHORTCUTS)}")
        parts = expanded.split(" ")
        if len(parts) != 5:
            raise CronError(
                "Use 5 fields: minute hour day-of-month month day-of-week "
                f"(got {len(parts)}), for example '0 3 * * *'"
            )
        parsed = [_parse_field(p, *spec) for p, spec in zip(parts, _FIELDS)]
        weekdays = frozenset(d % 7 for d in parsed[4])
        return cls(
            text=text,
            minutes=tuple(sorted(parsed[0])),
            hours=tuple(sorted(parsed[1])),
            days=frozenset(parsed[2]),
            months=frozenset(parsed[3]),
            weekdays=weekdays,
            days_restricted=not parts[2].startswith("*"),
            weekdays_restricted=not parts[4].startswith("*"),
        )

    def matches_day(self, day: date) -> bool:
        if day.month not in self.months:
            return False
        dom = day.day in self.days
        dow = (day.isoweekday() % 7) in self.weekdays
        if self.days_restricted and self.weekdays_restricted:
            return dom or dow
        return dom and dow

    def next_after(self, after: datetime) -> datetime:
        """The first time strictly after ``after`` (in UTC, whole minutes) that matches."""
        if after.tzinfo is None:
            after = after.replace(tzinfo=timezone.utc)
        t = after.astimezone(timezone.utc).replace(second=0, microsecond=0) + timedelta(minutes=1)
        day = t.date()
        first_hour, first_minute = t.hour, t.minute
        for _ in range((_SCAN_END - _SCAN_START).days + 2):
            if self.matches_day(day):
                for h in self.hours:
                    if h < first_hour:
                        continue
                    floor = first_minute if h == first_hour else 0
                    for m in self.minutes:
                        if m >= floor:
                            return datetime(day.year, day.month, day.day, h, m, tzinfo=timezone.utc)
            day += timedelta(days=1)
            first_hour = first_minute = 0
        raise CronError(f"'{self.text}' never runs")

    def shortest_gap_minutes(self) -> int | None:
        """The shortest time between two runs, or None if it runs at most once a day."""
        times = [h * 60 + m for h in self.hours for m in self.minutes]
        gaps = [b - a for a, b in zip(times, times[1:])]
        overnight = 1440 - times[-1] + times[0]
        if overnight < 1440 and self._runs_on_two_days_in_a_row():
            gaps.append(overnight)
        return min(gaps) if gaps else None

    def _runs_on_two_days_in_a_row(self) -> bool:
        day = _SCAN_START
        previous = False
        while day <= _SCAN_END:
            current = self.matches_day(day)
            if current and previous:
                return True
            previous = current
            day += timedelta(days=1)
        return False

    def runs_at_all(self) -> bool:
        day = _SCAN_START
        while day <= _SCAN_END:
            if self.matches_day(day):
                return True
            day += timedelta(days=1)
        return False


def parse_schedule(raw: str, *, min_gap_minutes: int) -> CronExpression:
    """Parse a cron expression and check it runs, and never more often than allowed."""
    cron = CronExpression.parse(raw)
    if not cron.runs_at_all():
        raise CronError(f"'{cron.text}' never runs (no date matches it)")
    gap = cron.shortest_gap_minutes()
    if gap is not None and gap < min_gap_minutes:
        raise CronError(
            f"'{cron.text}' can start runs {gap} minute{'s' if gap != 1 else ''} apart; "
            f"schedules must be at least {min_gap_minutes} minutes apart"
        )
    return cron
