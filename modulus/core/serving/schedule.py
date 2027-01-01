# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Times for scheduled triggers: an interval (`every = "30m"`) or a five-field cron expression
(`cron = "0 9 * * 1-5"`: minute, hour, day of the month, month, day of the week).

A schedule only answers "is it due?" given when it last fired: the deployment's sweeper asks every minute or so
(see Sweeper.fire_schedules), records the time it fired in the state store, and starts the run. Cron times are
read in the schedule's time zone (the machine's by default). A time missed while nothing was running is skipped,
unless `catch_up` is set, which runs it once (however many were missed) when Modulus is back.
"""

import datetime
import re
from collections.abc import Iterable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from modulus.core.text import whole_number

UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}
DURATION = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([smhdw])\s*$", re.IGNORECASE)
# The shortest interval: the sweeper looks every 30 seconds by default, so anything shorter can't be kept
MIN_EVERY = 60
# How far back a missed cron time still runs: a tick or two late without catch_up, a week with it
LATE = 300
CATCH_UP = 7 * 86400
FIELDS = (("minute", 0, 59), ("hour", 0, 23), ("day of the month", 1, 31), ("month", 1, 12),
          ("day of the week", 0, 7))
NAMES = {"jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6, "jul": 7, "aug": 8, "sep": 9, "oct": 10,
         "nov": 11, "dec": 12, "sun": 0, "mon": 1, "tue": 2, "wed": 3, "thu": 4, "fri": 5, "sat": 6}


def parse_every(text: str) -> float:
    """"30m" -> 1800.0 (s, m, h, d or w). Raises ValueError."""
    match = DURATION.match(str(text))
    if not match:
        raise ValueError(f"every = {text!r}: use a number and a unit, like \"30m\", \"2h\" or \"1d\"")
    seconds = float(match.group(1)) * UNITS[match.group(2).lower()]
    if seconds < MIN_EVERY:
        raise ValueError(f"every = {text!r}: the shortest interval is one minute")
    return seconds


def _field(text: str, name: str, low: int, high: int) -> set[int]:
    values: set[int] = set()
    for part in text.lower().split(","):
        step: int | None = 1
        if "/" in part:
            part, step_text = part.split("/", 1)
            step = whole_number(step_text)
            if not step:
                raise ValueError(f"the {name} field has a bad step: {step_text!r}")
        if part == "*":
            start, end = low, high
        elif "-" in part:
            a, b = part.split("-", 1)
            start, end = _number(a, name, low, high), _number(b, name, low, high)
        else:
            start = _number(part, name, low, high)
            end = high if step > 1 else start
        if start > end:
            raise ValueError(f"the {name} field's range {part!r} runs backwards")
        values.update(range(start, end + 1, step))
    return values


def _number(text: str, name: str, low: int, high: int) -> int:
    value = NAMES.get(text, whole_number(text))
    if value is None or not low <= value <= high:
        raise ValueError(f"the {name} field has {text!r}, which isn't between {low} and {high}")
    return value


class Cron:
    """A five-field cron expression; `matches(when)` for a local datetime."""

    def __init__(self, expression: str):
        parts = str(expression).split()
        if len(parts) != 5:
            raise ValueError(f"cron = {expression!r}: it needs five fields (minute hour day month weekday), "
                             f"like \"0 9 * * 1-5\"")
        try:
            sets = [_field(p, name, low, high) for p, (name, low, high) in zip(parts, FIELDS)]
        except ValueError as e:
            raise ValueError(f"cron = {expression!r}: {e}") from None
        self.minutes, self.hours, self.days, self.months, weekdays = sets
        self.weekdays = {d % 7 for d in weekdays}     # 7 is Sunday too
        # Like cron: when both day fields are restricted, either one matching is enough
        self.either_day = parts[2] != "*" and parts[4] != "*"

    def matches(self, when: datetime.datetime) -> bool:
        if when.minute not in self.minutes or when.hour not in self.hours or when.month not in self.months:
            return False
        day = when.day in self.days
        weekday = (when.isoweekday() % 7) in self.weekdays
        return (day or weekday) if self.either_day else (day and weekday)

    def times(self, after: float, until: float, zone: datetime.tzinfo | None) -> Iterable[float]:
        """The matching minutes in (after, until], as timestamps."""
        start = int(after // 60 + 1) * 60
        for stamp in range(start, int(until) + 1, 60):
            if self.matches(datetime.datetime.fromtimestamp(stamp, zone)):
                yield float(stamp)


def zone(name: str | None) -> datetime.tzinfo | None:
    """A time zone by name ("Europe/Berlin"), or None for the machine's. Raises ValueError."""
    if not name:
        return None
    try:
        return ZoneInfo(str(name))
    except (ZoneInfoNotFoundError, ValueError):
        raise ValueError(f"timezone = {name!r} isn't a time zone name, like \"America/New_York\"") from None


def check(config: dict) -> list[str]:
    """Problems with a schedule's settings."""
    every, cron = config.get("every"), config.get("cron")
    if bool(every) == bool(cron):
        return ["needs either every (like \"30m\") or cron (like \"0 9 * * 1-5\"), not both"]
    problems = []
    for test in (lambda: parse_every(every) if every else Cron(str(cron)), lambda: zone(config.get("timezone"))):
        try:
            test()
        except ValueError as e:
            problems.append(str(e))
    return problems


def due(config: dict, last: float, now: float) -> bool:
    """Whether a schedule that last fired at `last` (a timestamp) should fire at `now`."""
    if config.get("every"):
        return now - last >= parse_every(config["every"])
    window = CATCH_UP if config.get("catch_up") else LATE
    return next(iter(Cron(config["cron"]).times(max(last, now - window), now, zone(config.get("timezone")))),
                None) is not None
