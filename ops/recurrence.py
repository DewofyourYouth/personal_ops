"""recurrence.py — repeat rules for recurring tasks (tasks plan, commit 7).

A rule is "every N units", read by a fixed grammar, no model:

    daily | weekly | monthly | quarterly | yearly
    every day | every 2 weeks | every 3 months | every year | every sunday
    … after done     (count from the day it was finished, not from its due date)

Two ways to count the next due date:

- on schedule (default): from the instance's due date. A quarterly OPI due on
  10 Dec is next due 10 Mar, whenever it was actually done. Periods that are
  already past are skipped, so a long-missed weekly task comes back once, on
  the next date in the future, not as a pile.
- after done: from the day it was finished. "Haircut every 4 weeks after done"
  done on the 12th is next due 4 weeks after the 12th.

Months keep the day of the month they started on: a series that started on 31
Jan is due 28 Feb, then 31 Mar (not 28 Mar). That day is stored in the rule as
`day`. No Telegram, MCP or LLM imports.
"""

from __future__ import annotations

import calendar
import re
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

UNITS = ("day", "week", "month", "year")
_NAMED = {
    "daily": (1, "day"),
    "weekly": (1, "week"),
    "monthly": (1, "month"),
    "quarterly": (3, "month"),
    "yearly": (1, "year"),
    "annually": (1, "year"),
}
_WEEKDAYS = [d.lower() for d in calendar.day_name]  # monday … sunday
_EVERY = re.compile(
    r"every\s+(?:(\d{1,3}|other)\s+)?(day|week|month|year|quarter)s?", re.IGNORECASE
)
_EVERY_WEEKDAY = re.compile(r"every\s+(" + "|".join(_WEEKDAYS) + r")", re.IGNORECASE)
_AFTER_DONE = re.compile(r"\s*(?:after|from)\s+(?:done|completion|finishing)\s*$", re.I)


@dataclass(frozen=True)
class Rule:
    n: int
    unit: str  # day | week | month | year
    after_done: bool = False
    day: int | None = None  # day of month to keep (month/year units)
    weekday: int | None = None  # 0=Monday; "every sunday"

    def as_fields(self) -> dict[str, Any]:
        out: dict[str, Any] = {"n": self.n, "unit": self.unit}
        if self.after_done:
            out["after_done"] = True
        if self.day is not None:
            out["day"] = self.day
        if self.weekday is not None:
            out["weekday"] = self.weekday
        return out

    @classmethod
    def from_fields(cls, f: dict[str, Any]) -> Rule | None:
        if f.get("unit") not in UNITS or not isinstance(f.get("n"), int):
            return None
        return cls(
            n=f["n"],
            unit=f["unit"],
            after_done=bool(f.get("after_done")),
            day=f.get("day"),
            weekday=f.get("weekday"),
        )

    def describe(self) -> str:
        if self.weekday is not None:
            text = f"every {calendar.day_name[self.weekday]}"
        elif self.n == 3 and self.unit == "month":
            text = "quarterly"
        elif self.n == 1:
            text = f"every {self.unit}"
        else:
            text = f"every {self.n} {self.unit}s"
        return text + (" after done" if self.after_done else "")


def parse_rule(text: str) -> Rule:
    """A Rule from text like "every 3 months" or "weekly after done".
    Raises ValueError with what's accepted."""
    raw = (text or "").strip().lower()
    after_done = bool(_AFTER_DONE.search(raw))
    raw = _AFTER_DONE.sub("", raw).strip()
    if raw in _NAMED:
        n, unit = _NAMED[raw]
        return Rule(n, unit, after_done)
    if m := _EVERY_WEEKDAY.fullmatch(raw):
        return Rule(1, "week", after_done, weekday=_WEEKDAYS.index(m.group(1)))
    if m := _EVERY.fullmatch(raw):
        count, unit = m.group(1), m.group(2)
        n = 2 if count == "other" else int(count or 1)
        if unit == "quarter":
            n, unit = n * 3, "month"
        if not 1 <= n <= 366:
            raise ValueError(f"Repeat every 1–366 {unit}s; got {n}.")
        return Rule(n, unit, after_done)
    raise ValueError(
        f"Can't read {text!r} as a repeat. Use daily, weekly, monthly, quarterly, "
        "yearly, 'every N days|weeks|months|years' or 'every <weekday>', "
        "optionally followed by 'after done'."
    )


def anchored(rule: Rule, first_due: date | None) -> Rule:
    """The rule with what it must remember from the first due date: the day
    of the month (month/year units)."""
    if rule.unit in ("month", "year") and rule.day is None and first_due:
        return Rule(rule.n, rule.unit, rule.after_done, day=first_due.day)
    return rule


def first_due(rule: Rule, today: date) -> date:
    """When a series with no due date starts: the next matching weekday, or
    today."""
    if rule.weekday is not None:
        return today + timedelta(days=(rule.weekday - today.weekday()) % 7)
    return today


def _add(d: date, rule: Rule) -> date:
    match rule.unit:
        case "day":
            return d + timedelta(days=rule.n)
        case "week":
            return d + timedelta(weeks=rule.n)
        case _:
            months = rule.n * (12 if rule.unit == "year" else 1)
            y, m = divmod(d.month - 1 + months, 12)
            year, month = d.year + y, m + 1
            day = min(rule.day or d.day, calendar.monthrange(year, month)[1])
            return date(year, month, day)


def next_due(rule: Rule, due: date | None, done_on: date, today: date) -> date:
    """The next instance's due date. On schedule: the instance's due date plus
    the interval, stepped forward past today. After done (or with no due
    date): `done_on` plus the interval."""
    nxt = _add(due if (due and not rule.after_done) else done_on, rule)
    while nxt <= today:
        nxt = _add(nxt, rule)
    return nxt
