"""time_of_day.py — a time-of-day nudge on a task (tasks plan, commit 8).

A task can carry an `at` time: a clock time ("15:00") or "bedtime". On a day
the task is on the agenda and still open, Telegram sends it at that time with
Done / Missed / Tomorrow buttons, not only in the morning "Due today".

"bedtime" is stored as the word, not a time: it's read from OPS_BEDTIME when
the nudge goes out, so changing the setting moves every bedtime nudge.

A nudge goes out once per task per day, from its time until GRACE later: a
restart inside that window still sends it, a restart hours later doesn't
send a stale one. No Telegram, MCP or LLM imports.
"""

from __future__ import annotations

import os
import re
from datetime import datetime, time, timedelta

BEDTIME = "bedtime"
DEFAULT_BEDTIME = "20:00"
GRACE = timedelta(hours=2)

_CLOCK = re.compile(r"(\d{1,2})(?::(\d{2}))?\s*(am|pm)?", re.IGNORECASE)


def parse_clock(text: str) -> time:
    """ "21:30", "9pm", "9:30 pm", "7" → a time. Raises ValueError."""
    m = _CLOCK.fullmatch((text or "").strip())
    if m is None:
        raise ValueError(f"Can't read {text!r} as a time; use 21:30, 9pm or bedtime.")
    h, mins, ampm = int(m.group(1)), int(m.group(2) or 0), (m.group(3) or "").lower()
    if ampm:
        if not 1 <= h <= 12:
            raise ValueError(f"{text!r}: the hour must be 1–12 with am/pm.")
        h = h % 12 + (12 if ampm == "pm" else 0)
    if not (0 <= h <= 23 and 0 <= mins <= 59):
        raise ValueError(f"{text!r} isn't a time of day.")
    return time(h, mins)


def parse_at(text: str) -> str:
    """What's stored: "bedtime", or "HH:MM". Raises ValueError."""
    raw = (text or "").strip().lower().removeprefix("at ").strip()
    if raw in (BEDTIME, "bed time", "bed"):
        return BEDTIME
    return parse_clock(raw).strftime("%H:%M")


def bedtime_from_env() -> time:
    """OPS_BEDTIME (default 20:00). A bad value fails loudly at startup."""
    raw = os.environ.get("OPS_BEDTIME", DEFAULT_BEDTIME)
    try:
        return parse_clock(raw)
    except ValueError as e:
        raise ValueError(f"OPS_BEDTIME: {e}") from None


def resolve(at: str, bedtime: time) -> time:
    return bedtime if at == BEDTIME else parse_clock(at)


def describe(at: str) -> str:
    """For a list: "🌙 bedtime" or "⏰ 15:00"."""
    return "🌙 bedtime" if at == BEDTIME else f"⏰ {at}"


def due_now(at: str, now: datetime, bedtime: time) -> bool:
    """Whether a nudge set for `at` should go out at `now` (inside its window)."""
    start = datetime.combine(now.date(), resolve(at, bedtime), tzinfo=now.tzinfo)
    return start <= now < start + GRACE
