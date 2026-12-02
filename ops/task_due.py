"""Due dates for #task entries — deterministic, no LLM.

A task like "tomorrow bring the cups" used to be logged as a bare label: the
"tomorrow" was never read, so nothing surfaced it on the day. Here the date phrase
is parsed with plain rules and the task is scheduled through the existing agenda
plumbing:

- due today  → straight onto today's agenda
- due later  → the AgendaQueue for that date; the morning `deliver_due` job
  (AgendaHandlers) moves it onto that day's agenda and says so

The entry itself is never rewritten; the due date rides along in the entry's
`extra` and the agenda item gets the text with the date phrase removed.
"""

import re
from datetime import date, timedelta

from agenda import Agenda
from agenda_queue import AgendaQueue

_WEEKDAYS = {
    "monday": 0,
    "tuesday": 1,
    "wednesday": 2,
    "thursday": 3,
    "friday": 4,
    "saturday": 5,
    "sunday": 6,
}
_WEEKDAY_ABBR = {
    "mon": 0,
    "tue": 1,
    "tues": 1,
    "wed": 2,
    "thu": 3,
    "thur": 3,
    "thurs": 3,
    "fri": 4,
    "sat": 5,
    "sun": 6,
}
_PREP = r"(?:(?:on|by|for|before|until|this|next|due)\s+)*"
_NUMBER_WORDS = {"a": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5}

# Order matters: the first pattern that matches wins, so the longer phrases
# ("day after tomorrow") come before their substrings ("tomorrow").
_PATTERNS: list[tuple[re.Pattern, str]] = [
    (re.compile(rf"\b{_PREP}(\d{{4}}-\d{{2}}-\d{{2}})\b", re.I), "iso"),
    (re.compile(rf"\b{_PREP}(?:the\s+)?day\s+after\s+tomorrow\b", re.I), "+2"),
    (re.compile(rf"\b{_PREP}(?:tomorrow|tmrw|tmr)\b", re.I), "+1"),
    (re.compile(rf"\b{_PREP}(?:today|tonight|this\s+evening)\b", re.I), "+0"),
    (
        re.compile(r"\bin\s+(\d+|a|one|two|three|four|five)\s+(days?|weeks?)\b", re.I),
        "in",
    ),
    (re.compile(rf"\b{_PREP}({'|'.join(_WEEKDAYS)})\b", re.I), "weekday"),
    # Abbreviations only after a preposition: a bare "sat"/"sun"/"wed" is too
    # often an ordinary word ("I sat down").
    (
        re.compile(
            rf"\b(?:on|by|this|next|before|until)\s+({'|'.join(_WEEKDAY_ABBR)})\b\.?",
            re.I,
        ),
        "abbr",
    ),
]


def _next_weekday(today: date, num: int) -> date:
    # Strictly in the future (1–7 days), the same rule 'queue for <day>' uses.
    return today + timedelta(days=(num - today.weekday()) % 7 or 7)


def parse_due(text: str, today: date) -> tuple[date | None, str]:
    """Find a due-date phrase in `text`. Returns (due date or None, the text with
    that phrase removed). Dates in the past are ignored (None)."""
    for pattern, kind in _PATTERNS:
        m = pattern.search(text)
        if not m:
            continue
        match kind:
            case "iso":
                try:
                    due = date.fromisoformat(m.group(1))
                except ValueError:
                    continue
            case "in":
                raw = m.group(1).lower()
                n = int(raw) if raw.isdigit() else _NUMBER_WORDS[raw]
                due = today + timedelta(
                    days=n * 7 if m.group(2).lower().startswith("week") else n
                )
            case "weekday":
                due = _next_weekday(today, _WEEKDAYS[m.group(1).lower()])
            case "abbr":
                due = _next_weekday(today, _WEEKDAY_ABBR[m.group(1).lower()])
            case _:
                due = today + timedelta(days=int(kind))
        if due < today:
            return None, text
        rest = (text[: m.start()] + " " + text[m.end() :]).strip()
        rest = re.sub(r"\s{2,}", " ", rest)
        rest = re.sub(r"\s+([,.!?;:])", r"\1", rest).strip(" ,;:-")
        return due, rest or text
    return None, text


def describe_due(due: date, today: date) -> str:
    """Short human label for the reply: 'today', 'tomorrow', 'Thu 3 Dec'."""
    if due == today:
        return "today"
    if due == today + timedelta(days=1):
        return "tomorrow"
    return due.strftime("%a %-d %b")


class TaskDue:
    """Schedules a #task by its due-date phrase. Idempotent: scheduling the same
    task twice (logged, then confirmed in the picker) lands it once."""

    def __init__(self, agenda: Agenda, queue: AgendaQueue) -> None:
        self.agenda = agenda
        self.queue = queue

    def schedule(self, content: str, today: date | None = None) -> date | None:
        """Parse `content`; put it on today's agenda or queue it for its day.
        Returns the due date, or None when the text names no date."""
        today = today or date.today()
        due, item = parse_due(content, today)
        if due is None:
            return None
        if due == today:
            new_items = self.agenda.accept_items([item], source="task")
            if new_items:
                self.agenda.write_to_markdown(new_items)
        else:
            self.queue.add(item, due)
        return due
