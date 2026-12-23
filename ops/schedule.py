"""Day types: what kind of day a date is (Haki day, job-search day, Shabbat, ...).

This used to be a hardcoded weekday map in planner.py, which meant the weekly
structure could only change by editing code, and a temporary change (a hiatus,
a new job, a holiday week) couldn't be expressed at all. The context files said
one thing; the label injected into every prompt said another, and the label won.

Now the schedule is data, read from `schedule.json` in the context dir:

    {
      "weekly": {
        "mon": "Haki development day",
        "tue": "Job search day",
        ...
        "sat": "Shabbat"
      },
      "overrides": [
        {
          "from": "2026-12-01",
          "to": "2027-01-12",
          "days": ["tue", "thu"],
          "label": "Unassigned (job-search hiatus)"
        }
      ]
    }

- `weekly` maps weekday -> label. Missing weekdays fall back to the default map.
- `overrides` are date ranges (inclusive). `days` is optional; without it the
  override covers every day in the range. The LAST matching override wins, so a
  newer entry appended to the list takes precedence over an older one.
- No file (or an unreadable one) -> the default map, i.e. the old behavior.

The file is re-read on every call, so editing it on the server takes effect
immediately — no restart. It's a tiny JSON file; the cost is nothing.

Deterministic on purpose: the code resolves the label, the LLM only receives it.
"""

import json
import logging
from datetime import date
from pathlib import Path

from context import CONTEXT_DIR

log = logging.getLogger(__name__)

SCHEDULE_FILE = "schedule.json"

_WEEKDAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]

DEFAULT_WEEKLY = {
    "mon": "Haki development day (Mon/Wed/Fri)",
    "tue": "Job search day (Tue/Thu)",
    "wed": "Haki development day (Mon/Wed/Fri)",
    "thu": "Job search day (Tue/Thu)",
    "fri": "Haki development day (Mon/Wed/Fri)",
    "sat": "Shabbat",
    "sun": "Sunday (marketability / independent income day)",
}


def _load(context_dir: Path) -> dict:
    path = context_dir / SCHEDULE_FILE
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as e:
        # Loud in the log, but never take the digest down over a typo.
        log.error("schedule.json unreadable, using default weekly map: %s", e)
        return {}
    return data if isinstance(data, dict) else {}


def _override_matches(o: dict, d: date, wd: str) -> bool:
    try:
        start = date.fromisoformat(o["from"])
        end = date.fromisoformat(o["to"])
    except (KeyError, TypeError, ValueError):
        log.error("schedule.json override missing/invalid from/to, skipped: %r", o)
        return False
    if not start <= d <= end:
        return False
    days = o.get("days")
    return not days or wd in [x.lower()[:3] for x in days]


def day_type_for(d: date, context_dir: Path | None = None) -> str:
    """The label for date `d`: last matching override, else weekly map, else default."""
    data = _load(context_dir or CONTEXT_DIR)
    wd = _WEEKDAYS[d.weekday()]

    label = None
    for o in data.get("overrides") or []:
        if isinstance(o, dict) and o.get("label") and _override_matches(o, d, wd):
            label = o["label"]  # keep scanning: last match wins
    if label:
        return label

    weekly = data.get("weekly") or {}
    return weekly.get(wd) or DEFAULT_WEEKLY[wd]
