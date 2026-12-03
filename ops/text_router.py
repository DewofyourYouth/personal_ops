"""Text router — the central inbound-message dispatcher.

A feature class (same shape as the other handlers): built with the bot and the
domain services it needs, with the conversation state it owns kept on the
instance rather than in module globals. `process_text` parses a free-text or
transcribed message, decides which command/log it is, and acts.

`bot.py`'s `handle_message` stays the composition point that knows about every
feature's pending-reply state; it delegates the candle/reminder-time/voice flows
and the final fall-through to the methods here. Voice intake (transcription +
the confirm/edit loop) self-registers via `register(app)`.

The small parsing helpers (`_parse_time`, `_parse_queue_date`, `_normalize`) and
the mood/energy keyboard are module-level so `bot.py` can reuse them without a
circular import (this module never imports bot.py).
"""

import asyncio
import difflib
import html
import logging
import os
import re
import tempfile
from datetime import date, datetime, timedelta
from html.parser import HTMLParser
from typing import Any

import latency
import location
import voice
from food_registry import parse_composition
from habit_handlers import exact_habit_match, match_habit
from habitify import HabitifyError
import threads as threads_mod
from llm import (
    classify_entry,
    parse_queue_entry,
    propose_corrections,
    split_message,
    transcribe_with_language_detection,
)
from location import current_tz
from media import send_sticker
from tags import PREFIXES
import time_of_day
from food_format import estimate_total as _estimate_total
from food_format import food_log_content as _food_log_content
from task_due import describe_due, parse_due
from projects import ProjectWriter
from tasks import TaskDue, TaskError, TaskStore, TaskWriter
from threads import ThreadStore
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Message, Update
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)
from tg_common import (
    encourage,
    inline_keyboard_markup,
    inline_keyboard_rows,
    safe_answer,
)

# Matches "feedback:", "feedback request", "question:", "I have a question", etc.
_FEEDBACK_RE = re.compile(
    r"^(?:feedback(?:\s+request)?|question|i\s+have\s+a\s+(?:question|thought)|i\s+want\s+(?:feedback|your\s+take))"
    r"(?:[,:.\s\-]+(.+))?$",
    re.IGNORECASE | re.DOTALL,
)

# Matches "checkin", "checking in", "check in", "update", "status update", etc.
_CHECKIN_RE = re.compile(
    r"^(?:check(?:ing|in)?(?:\s+in)?|update|status(?:\s+update)?)"
    r"(?:[,:.\s\-]+(.+))?$",
    re.IGNORECASE | re.DOTALL,
)

_NUM_WORDS = {
    "zero": "0",
    "one": "1",
    "two": "2",
    "three": "3",
    "four": "4",
    "five": "5",
    "six": "6",
    "seven": "7",
    "eight": "8",
    "nine": "9",
    "ten": "10",
}

_UNICODE_JUNK = re.compile("[\u200b-‏‪-‮⁠-⁤﻿]+")

# A "structured" nutrition entry already carries a calorie figure AND a macro breakdown
# (e.g. "chicken bowl — 550 kcal, 40g protein"). Requiring BOTH keeps offhand mentions
# ("burned 500 calories on my walk" — a checkin) out of #food. Used by the rules-first
# pass to tag these #food without an LLM call.
_KCAL_RE = re.compile(r"\d+\s*k?cal(?:ories)?\b", re.IGNORECASE)
_MACRO_RE = re.compile(
    r"\d+\s*g(?:rams)?\s*(?:of\s+)?(?:protein|fat|carb)", re.IGNORECASE
)


def _is_nutrition_breakdown(text: str) -> bool:
    return bool(_KCAL_RE.search(text) and _MACRO_RE.search(text))


# #default <alias> = 130kcal 24p 0f 3c — explicit registry seed (no auto-promotion
# round-trip needed). Values can appear in any order, spaced or not.
_FOOD_DEFAULT_RE = re.compile(r"^#?default\s+(.+?)\s*=\s*(.+)$", re.IGNORECASE)
_FOOD_VALUE_TOKEN_RE = re.compile(
    r"(\d+(?:\.\d+)?)\s*(kcal|cal|k|protein|p|carbs?|c|fat|f)\b", re.IGNORECASE
)
_FOOD_VALUE_UNIT_MAP = {
    "kcal": "kcal",
    "cal": "kcal",
    "k": "kcal",
    "protein": "protein_g",
    "p": "protein_g",
    "fat": "fat_g",
    "f": "fat_g",
    "carb": "carbs_g",
    "carbs": "carbs_g",
    "c": "carbs_g",
}


def _parse_food_default_values(value_str: str) -> dict | None:
    """Parse '130kcal 24p 0f 3c' into {"kcal","protein_g","fat_g","carbs_g"}.
    Requires all four values (first occurrence wins); None if any is missing."""
    found: dict = {}
    for num, unit in _FOOD_VALUE_TOKEN_RE.findall(value_str):
        key = _FOOD_VALUE_UNIT_MAP.get(unit.lower())
        if key and key not in found:
            found[key] = float(num)
    required = ("kcal", "protein_g", "fat_g", "carbs_g")
    return found if all(k in found for k in required) else None


# --- Explicit-only food retraction ---
# Never inferred from a narrative mention — deterministic pattern match only, the
# strictest gate in the system. Bare forms have no plausible non-retraction meaning
# and always intercept. Named/partial forms ("didn't finish the X", "only ate a
# third of the X") are natural language that collides with plausible non-food
# sentences ("didn't finish the report") — those only intercept when a matching
# food entry is actually found (see _find_food_entry_to_retract); on no match they
# fall through to normal processing instead of silently swallowing the message.
_RETRACT_BARE_RE = re.compile(
    r"^(?:#unlog|unlog\s+it|scratch\s+that)\.?$", re.IGNORECASE
)
_RETRACT_NAMED_RE = re.compile(
    r"^(?:unlog(?:\s+the)?|didn'?t\s+finish(?:\s+the|\s+my)?)\s+(.+?)\.?$",
    re.IGNORECASE,
)
_RETRACT_PARTIAL_RE = re.compile(
    r"^only\s+(?:ate|had)\s+(?:about\s+)?(?:a\s+)?(\w+)\s+(?:of\s+)?(?:the\s+|my\s+)?(.+?)\.?$",
    re.IGNORECASE,
)
# Unqualified forms ("unlog X", "didn't finish the X") default to a full (1.0)
# retraction — there's no deterministic way to guess a partial amount from
# unqualified phrasing, and the feature's motivating case (gagged and threw up)
# is inherently a full retraction.
_PARTIAL_FRACTION_WORDS = {
    "half": 0.5,
    "third": 1 / 3,
    "quarter": 0.25,
    "few": 0.15,
    "bites": 0.15,
}


# --- Food intent gate: narrative/complaint mention vs. a report of eating. ---
# Deterministic pre-gate for the "food" classifier tag. Only a confident NEGATIVE
# match blocks the food tag from being offered to the LLM classifier; anything
# else is left alone and falls through to classify_entry unchanged (see
# _classify_entry_with_llm) — a verb-based positive detector can't reliably tell
# "had a shake" from "had a rough day" without an NLP dependency this repo
# doesn't have, so this deliberately only ever narrows, never widens, what gets
# logged. False positives here are expensive (a real food log silently blocked);
# false negatives are cheap (today's behavior, unchanged). Structured nutrition
# breakdowns (_is_nutrition_breakdown) are never gated — literal kcal/macro
# numbers are inherently a real report, not a narrative mention.
_FOOD_ORDER_CUE_RE = re.compile(
    r"\b(?:ordered|ordering|arrived|got\s+here|delivered|delivery)\b", re.IGNORECASE
)
_FOOD_DESCRIPTIVE_RE = re.compile(
    r"\b\w+(?:'s)?\s+(?:was|were|is|are|looked?|smelled?|tasted?|seemed)\s+\w+",
    re.IGNORECASE,
)
_FOOD_THIRD_PERSON_RE = re.compile(
    r"\b(?:he|she|they|him|her|them)\s+\w*\s*(?:ordered|ate|had|got|made)\b",
    re.IGNORECASE,
)
_FOOD_HYPOTHETICAL_RE = re.compile(
    r"\b(?:thinking\s+about|might|may|could|considering|craving|want(?:ing)?\s+to|"
    r"planning\s+to)\b.{0,20}\b(?:order|get|make|try)\b",
    re.IGNORECASE,
)


def _food_negative_signal(text: str) -> bool:
    """True if the text reads as a narrative/complaint mention of food rather
    than a report of eating it (an order, a description, a third-person
    mention, a hypothetical)."""
    return bool(
        _FOOD_ORDER_CUE_RE.search(text)
        or _FOOD_DESCRIPTIVE_RE.search(text)
        or _FOOD_THIRD_PERSON_RE.search(text)
        or _FOOD_HYPOTHETICAL_RE.search(text)
    )


# An explicitly stated agenda destination ("add X to my agenda", "put X on the agenda").
# The classifier only extracts an action TYPE (→ #task) and silently drops the stated
# destination, so the item never reaches /agenda — this rules-first match routes it there.
_AGENDA_DEST_RE = re.compile(
    r"\b(?:on|to|in(?:to)?)\s+(?:my|the)\s+agenda\b", re.IGNORECASE
)

# "For tomorrow's agenda, ..." / "For Sunday's agenda: ..." — agenda-phrase-FIRST,
# item(s) after, the mirror image of _AGENDA_DEST_RE's "X to my agenda" shape (item
# before the phrase). A voice note phrased this way used to fall through to the
# classifier, get tagged a single generic #task, and never reach any agenda at all.
_AGENDA_FOR_DAY_RE = re.compile(
    r"^for\s+(my|the|today'?s?|tomorrow'?s?|monday'?s?|tuesday'?s?|wednesday'?s?|"
    r"thursday'?s?|friday'?s?|saturday'?s?|sunday'?s?)\s+agenda\s*[,:]?\s*(.*)$",
    re.IGNORECASE | re.DOTALL,
)


def _resolve_agenda_for_day(day_word: str) -> date | None:
    """Resolve the day token captured by _AGENDA_FOR_DAY_RE to a date.

    'my'/'the'/'today[\\'s]' all mean today. A weekday name or 'tomorrow[\\'s]' is
    resolved via _parse_queue_date, the same logic the explicit 'queue for <day>'
    command already uses — that function only takes bare day names (no possessive
    's'), so it's stripped first.
    """
    w = re.sub(r"'?s$", "", day_word.strip().lower())
    if w in ("my", "the", "today"):
        return date.today()
    return _parse_queue_date(w)


# A vague self-reference to unnamed past content ("whatever I missed", "what I
# didn't get to") rather than a concrete task — a tell that the regex extractor
# below grabbed meta-commentary, not an item. See _agenda_extraction_is_suspect.
_VAGUE_AGENDA_REFERENT_RE = re.compile(
    r"^(?:whatever|what)\b.*\bi\s+(?:missed|had|forgot|didn't\s+(?:get\s+to|do|finish))\b",
    re.IGNORECASE,
)

# Cheap pre-gate before paying for an LLM round-trip to interpret a free-text
# location statement ("I'm going to be in Djerba for Shabbos", "I'm in Florida
# now", "please update shabbat times for Djerba") — see parse_location_override
# and _propose_location_override. False positives just cost one Haiku call
# that comes back empty; false negatives fall through to normal classification.
_LOCATION_HINT_RE = re.compile(
    r"\bi'?m\s+(?:going\s+to\s+be\s+|gonna\s+be\s+)?in\b"
    r"|\bi(?:'ll|\s+will)\s+be\s+in\b"
    r"|\bheading\s+to\b|\bheaded\s+to\b|\bback\s+in\b"
    r"|\bshabbat\s+times\s+for\b|\bshabbos\s+times\s+for\b"
    r"|\bupdate\b.*\bshabbat\s+times\b|\bshabbat\s+location\b",
    re.IGNORECASE,
)

# Known-action registry for the general intent-dispatch step (see
# TextRouter._try_dispatch_known_intent): messages phrased indirectly rather
# than as one of the exact commands above ("if you don't have candle lighting
# time set, please set it" instead of "candle lighting HH:MM") never match any
# rules-first trigger and just get logged inertly. Each entry's keywords are a
# cheap pre-gate — same "false positives cost one Haiku call, false negatives
# fall through" tradeoff as _LOCATION_HINT_RE — so Planner.detect_action_intent
# (the actual LLM classification) only runs on messages that could plausibly
# be one of these. Deliberately narrow (see the intent-dispatch plan): habit/
# backlog/food etc. already have adequate NL coverage elsewhere. agenda_add is
# the deliberate exception to "narrow": _AGENDA_DEST_RE/_AGENDA_FOR_DAY_RE only
# catch two exact phrasings, and a regex miss must never mean silent failure —
# the whole point of capturing frictionlessly is not having to remember the
# magic words. This LLM layer is the actual safety net behind those regexes.
_INTENT_ACTION_KEYWORDS: dict[str, tuple[str, ...]] = {
    "candle_lighting": ("candle", "shabbat", "shabbos"),
    "reminder": ("remind", "forget"),
    "calendar_event": ("meeting", "appointment", "event", "calendar"),
    # Not bare "this week" — that phrase is common in ordinary checkins
    # ("this week has been rough") and would blow up the escalation rate.
    "weekly_focus": (
        "focus on",
        "focus for the week",
        "goal for the week",
        "goal this week",
        "priority this week",
    ),
    "agenda_add": ("agenda", "to-do", "todo", "to do list"),
}


def _intent_gate_matches(lower: str) -> bool:
    return any(
        any(kw in lower for kw in keywords)
        for keywords in _INTENT_ACTION_KEYWORDS.values()
    )


def _agenda_extraction_is_suspect(original: str, item: str) -> bool:
    """True when `_extract_agenda_item`'s regex result probably isn't a real task.

    Two independent tells, found from a real failure: 'Put whatever I missed on my
    agenda today on my agenda tomorrow...' extracted as item 'whatever I missed'.
    (1) The source mentions 'agenda' more than once — the regex's non-greedy match
    stops at the first mention, so a second one downstream usually means it captured
    commentary leading up to that first mention, not the task. (2) The captured item
    is itself a vague reference to unnamed past content rather than a named task.
    Either signal routes the ambiguous case to an LLM instead of committing garbage.
    """
    if len(re.findall(r"\bagenda\b", original, re.IGNORECASE)) > 1:
        return True
    return bool(_VAGUE_AGENDA_REFERENT_RE.search(item))


# "add X habit" / "add habit X" — natural-language habit creation, the conversational
# mirror of /addhabit. The word "habit" can land right after the imperative verb or
# trail the name, so two shapes are matched.
_ADD_HABIT_PREFIX_RE = re.compile(
    r"^(?:add|create|start|new)\s+(?:a\s+|an\s+)?habit"
    r"(?:\s+(?:called|named))?\s*[:\-]?\s*(.+)$",
    re.IGNORECASE,
)
_ADD_HABIT_SUFFIX_RE = re.compile(
    r"^(?:add|create|start|new)\s+(?:a\s+|an\s+)?(.+?)\s+habit\.?$",
    re.IGNORECASE,
)

# "remove/delete habit X" / "remove X habit" / "stop tracking X" — the natural-
# language mirror of /managehabits' 🗑 delete button.
_REMOVE_HABIT_PREFIX_RE = re.compile(
    r"^(?:remove|delete|drop|untrack)\s+(?:the\s+|my\s+)?habit"
    r"(?:\s+(?:called|named))?\s*[:\-]?\s*(.+)$",
    re.IGNORECASE,
)
_REMOVE_HABIT_SUFFIX_RE = re.compile(
    r"^(?:remove|delete|drop|untrack)\s+(?:the\s+|my\s+)?(.+?)\s+habit\.?$",
    re.IGNORECASE,
)
_STOP_TRACKING_HABIT_RE = re.compile(
    r"^stop\s+tracking\s+(?:the\s+|my\s+)?(.+?)(?:\s+habit)?\.?$",
    re.IGNORECASE,
)

# A cheap pre-filter for whether a task/agenda note might name more than one distinct
# item ("add applying to jobs and cleaning the room to today's agenda"). Only gates
# whether the (LLM-backed) split is worth attempting — never does the split itself,
# since "and"/commas show up inside plenty of genuinely single tasks too.
_MULTI_ITEM_HINT_RE = re.compile(r"\band\b|[;,]", re.IGNORECASE)


def _extract_agenda_item(text: str) -> str:
    """Pull the item out of a 'add X to my agenda' utterance.

    Takes everything before the '… to/on my agenda' phrase and strips a leading
    imperative verb, so 'Add goal reflection to my agenda and …' → 'goal reflection'.
    """
    m = re.search(
        r"^(.*?)\s+(?:on|to|in(?:to)?)\s+(?:my|the)\s+agenda\b",
        text,
        re.IGNORECASE | re.DOTALL,
    )
    item = (m.group(1) if m else text).strip()
    item = re.sub(
        r"^(?:please\s+)?(?:add|put|note|log)\s+", "", item, flags=re.IGNORECASE
    ).strip()
    return item.strip(" .,:;-")


def _format_agenda_items(items: list[str]) -> str:
    """Render an add-to-agenda confirmation: inline for one item, a bulleted
    list once the note was split into more than one."""
    if len(items) == 1:
        return items[0]
    return "\n" + "\n".join(f"• {t}" for t in items)


def _parse_metric_body(rest: str) -> tuple[str, float, str, str] | None:
    """Parse the body of a `metric(s):` entry into (key, value, unit, raw_val).

    Handles key/value in either order and tolerates a filler word between the prefix
    and the key ("yesterday's steps 7095" → steps=7095). Returns None if no numeric
    value is present. The key is the alphabetic word adjacent to the number (the one
    before it when present, else the one after).
    """
    rest = rest.strip()
    # A unit is only the letters glued directly to the number ("92.9kg"); a word after a
    # space ("8000 steps") is the key, not a unit.
    num_m = re.search(r"(\d[\d.]*)([A-Za-z%]*)", rest)
    if not num_m:
        return None
    value = float(num_m.group(1))
    unit = num_m.group(2)
    raw_val = num_m.group(0).strip()
    before = re.findall(r"[A-Za-z_][A-Za-z_-]*", rest[: num_m.start()])
    after = re.findall(r"[A-Za-z_][A-Za-z_-]*", rest[num_m.end() :])
    key_word = before[-1] if before else (after[0] if after else None)
    if key_word is None:
        return None
    return key_word.lower().replace("-", "_"), value, unit, raw_val


def _normalize(text: str) -> str:
    def _replace(w: str) -> str:
        clean = w.strip(".,!?;:")
        return _NUM_WORDS.get(clean, w)

    return " ".join(_replace(w) for w in text.split())


def _parse_time(text: str) -> str | None:
    text = text.strip().lower()
    if text in ("now", "עכשיו"):
        now = datetime.now(current_tz())
        return f"{now.hour:02d}:{now.minute:02d}"
    m = re.search(r"(\d{1,2}):(\d{2})", text)
    if m:
        return f"{int(m.group(1)):02d}:{m.group(2)}"
    m = re.search(r"(\d{1,2})\s*(am|pm)", text)
    if m:
        h = int(m.group(1))
        if m.group(2) == "pm" and h != 12:
            h += 12
        elif m.group(2) == "am" and h == 12:
            h = 0
        return f"{h:02d}:00"
    m = re.match(r"^(\d{1,2})$", text)
    if m:
        return f"{int(m.group(1)):02d}:00"
    return None


def _parse_queue_date(day_str: str):
    from datetime import date as _date
    from datetime import timedelta as _td

    today = _date.today()
    day_str = day_str.strip().lower()
    weekdays = {
        "monday": 0,
        "tuesday": 1,
        "wednesday": 2,
        "thursday": 3,
        "friday": 4,
        "saturday": 5,
        "sunday": 6,
    }
    # "sunday", "next monday", etc.
    for name, num in weekdays.items():
        if name in day_str:
            days_ahead = (num - today.weekday()) % 7 or 7
            return today + _td(days=days_ahead)
    if day_str in ("tomorrow", "tmrw"):
        return today + _td(days=1)
    # try ISO date
    try:
        return _date.fromisoformat(day_str)
    except ValueError:
        pass
    return None


_BACKDATE_WEEKDAYS = {
    "monday": 0,
    "mon": 0,
    "tuesday": 1,
    "tue": 1,
    "tues": 1,
    "wednesday": 2,
    "wed": 2,
    "thursday": 3,
    "thu": 3,
    "thurs": 3,
    "friday": 4,
    "fri": 4,
    "saturday": 5,
    "sat": 5,
    "sunday": 6,
    "sun": 6,
}


def _parse_backdate(text: str) -> tuple[date | None, str]:
    """Pull a leading past-date token off `text` for the /backdate command.

    Returns (resolved_date, remaining_entry_text). Recognises ISO dates, "yesterday",
    "today", "-N" / "N days ago", and weekday names ("friday" / "last friday" → the most
    recent past occurrence). Returns (None, text) when no date is recognised or it would
    resolve to the future — backdating only ever points at today or earlier.
    """
    s = text.strip()
    low = s.lower()
    today = date.today()

    def past_weekday(num: int) -> date:
        return today - timedelta(days=(today.weekday() - num) % 7)

    def iso(token: str) -> date | None:
        try:
            return date.fromisoformat(token)
        except ValueError:
            return None

    def weekday(token: str) -> date | None:
        return (
            past_weekday(_BACKDATE_WEEKDAYS[token])
            if token in _BACKDATE_WEEKDAYS
            else None
        )

    rules = [
        (r"(\d{4}-\d{2}-\d{2})", lambda m: iso(m.group(1))),
        (r"(\d+)\s+days?\s+ago", lambda m: today - timedelta(days=int(m.group(1)))),
        (r"-(\d+)", lambda m: today - timedelta(days=int(m.group(1)))),
        (r"yesterday|yest", lambda m: today - timedelta(days=1)),
        (r"today", lambda m: today),
        (r"last\s+(\w+)", lambda m: weekday(m.group(1))),
        (r"(\w+)", lambda m: weekday(m.group(1))),
    ]
    for pattern, resolve in rules:
        m = re.match(pattern, low)
        if not m:
            continue
        d = resolve(m)
        if d is None:
            continue
        if d > today:
            return None, s
        return d, s[m.end() :].strip()
    return None, s


class _TextExtractor(HTMLParser):
    """Collect visible text from HTML, skipping <script>/<style> contents."""

    def __init__(self) -> None:
        super().__init__()
        self._skip = 0
        self.parts: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self._skip += 1

    def handle_endtag(self, tag):
        if tag in ("script", "style") and self._skip:
            self._skip -= 1

    def handle_data(self, data):
        if not self._skip and (t := data.strip()):
            self.parts.append(t)


def _html_to_text(markup: str) -> str:
    """Best-effort HTML → readable text (stdlib only; no bs4 dependency)."""
    parser = _TextExtractor()
    try:
        parser.feed(markup)
    except Exception:
        pass
    return "\n".join(parser.parts)


MOOD_OPTIONS = [
    ("😄", "great"),
    ("😊", "good"),
    ("😐", "okay"),
    ("😕", "low"),
    ("😞", "bad"),
]
ENERGY_OPTIONS = [("⚡", "high"), ("🔋", "okay"), ("🪫", "drained")]


def _mood_energy_keyboard(
    locked_mood: str = "", locked_energy: str = ""
) -> InlineKeyboardMarkup:
    mood_row = [
        InlineKeyboardButton(
            f"✅ {e} {v}" if locked_mood == v else f"{e} {v}",
            callback_data="noop" if locked_mood == v else f"me_mood:{e}:{v}",
        )
        for e, v in MOOD_OPTIONS
    ]
    energy_row = [
        InlineKeyboardButton(
            f"✅ {e} {v}" if locked_energy == v else f"{e} {v}",
            callback_data="noop" if locked_energy == v else f"me_energy:{e}:{v}",
        )
        for e, v in ENERGY_OPTIONS
    ]
    return inline_keyboard_markup([mood_row, energy_row])


def _food_keyboard() -> InlineKeyboardMarkup:
    return inline_keyboard_markup(
        [
            [
                InlineKeyboardButton("✅ Log it", callback_data="food_confirm"),
                InlineKeyboardButton("✏️ Adjust", callback_data="food_adjust"),
            ],
            [InlineKeyboardButton("❌ Didn't eat it", callback_data="food_cancel")],
        ]
    )


def _hypothesis_summary(result: dict) -> str:
    """Compact test-setup message for a logged hypothesis — a summary and the tracking
    that's now live, not a prose read. Escapes user/LLM text for HTML parse mode."""

    def esc(s: str | None) -> str:
        return html.escape(s or "")

    lines = [f"🔬 <b>{esc(result.get('restatement'))}</b>"]
    if result.get("confirm_if"):
        lines.append(f"✅ Confirm: {esc(result['confirm_if'])}")
    if result.get("falsify_if"):
        lines.append(f"❌ Falsify: {esc(result['falsify_if'])}")
    if result.get("current_read"):
        lines.append("")
        lines.append(f"📈 Already: {esc(result['current_read'])}")

    if result.get("metrics"):
        lines.append("")
        for m in result["metrics"]:
            key = esc(m["key"])
            lines.append(
                f"📊 <b>{key}</b> — {esc(m.get('description', ''))} "
                f"(<code>metric: {key} &lt;value&gt;</code>)"
            )
    if result.get("habits"):
        lines.append("👁 Watch: " + esc(", ".join(result["habits"])))
    if result.get("follow_up_date"):
        fu = date.fromisoformat(result["follow_up_date"])
        lines.append(f"⏰ Check back {fu.strftime('%a %b %d')}")
    return "\n".join(lines)


def _format_food_estimate(raw: str, estimate: dict) -> str:
    """Telegram preview of the itemised estimate awaiting confirmation."""
    t = estimate["total"]
    item_lines = []
    for i in estimate["items"]:
        item_lines.append(
            f"• {html.escape(i['name'])} ({html.escape(str(i.get('portion', '')))}): "
            f"{round(i.get('kcal', 0))} kcal, {round(i.get('protein_g', 0))}g P"
        )
    breakdown = (
        f"<blockquote>{chr(10).join(item_lines)}</blockquote>" if item_lines else ""
    )
    total = (
        f"<b>Total:</b> ~{t['kcal']} kcal, {t['protein_g']}g protein, "
        f"{t['fat_g']}g fat, {t['carbs_g']}g carbs"
    )
    return (
        f"🍽 <b>Estimated:</b> {html.escape(raw)}\n\n"
        f"{breakdown}\n"
        f"{total}\n\n"
        f"<i>Estimates are approximate. Look right?</i>"
    )


def _registry_items(
    parts: list[tuple[str, float]], food_registry
) -> tuple[list[dict], list[tuple[str, float]], bool]:
    """Classify composition parts against the personal food registry.

    Returns (known_items, unmatched_parts, all_exact):
      known_items — item dicts (same shape planner.estimate_food returns) for every
        part with a registry hit, scaled by its multiplier — no LLM call needed.
      unmatched_parts — parts with no registry hit at all, to estimate via the LLM.
      all_exact — True only if every part matched exactly (alias/synonym) — the only
        case eligible to skip the confirm step entirely. A looser fuzzy/substring hit
        still seeds known values here, but doesn't count toward an instant log — the
        overall entry still goes through the normal confirm flow.
    """
    known_items: list[dict] = []
    unmatched_parts: list[tuple[str, float]] = []
    all_exact = True
    for item_text, mult in parts:
        hit = food_registry.lookup(item_text)
        if hit is None:
            unmatched_parts.append((item_text, mult))
            all_exact = False
            continue
        if not hit["exact"]:
            all_exact = False
        portion = hit.get("serving_note") or ""
        if mult != 1:
            portion = f"{portion} ×{mult:g}".strip()
        known_items.append(
            {
                "name": hit["alias"],
                "portion": portion,
                "kcal": hit["kcal"] * mult,
                "protein_g": hit["protein_g"] * mult,
                "fat_g": hit["fat_g"] * mult,
                "carbs_g": hit["carbs_g"] * mult,
            }
        )
    return known_items, unmatched_parts, all_exact


def _part_display_text(item_text: str, mult: float) -> str:
    """Reconstruct a part's phrasing (with its multiplier) for an LLM estimate
    call on the unmatched remainder, e.g. ("chicken curry", 2.0) -> 'chicken curry x2'."""
    return f"{item_text} x{mult:g}" if mult != 1 else item_text


def _apply_registry_defaults(estimate: dict, food_registry) -> dict:
    """Swap in the user's saved defaults for any vision-identified item that matches
    the food registry, in place of the model's per-photo guess — the same "your own
    numbers beat a fresh guess" rule the text `food:` path applies via `_registry_items`.
    Unmatched items keep whatever the vision call estimated."""
    items = estimate["items"]
    parts = [(item.get("name", ""), 1.0) for item in items]
    known_items, unmatched_parts, _ = _registry_items(parts, food_registry)
    if not known_items:
        return estimate
    unmatched_names = {p[0] for p in unmatched_parts}
    kept = [i for i in items if i.get("name", "") in unmatched_names]
    merged = known_items + kept
    return {"items": merged, "total": _estimate_total(merged)}


# "repeat <N | name> <rule>": the rule starts at the last rule word
_REPEAT_RE = re.compile(
    r"^repeat\s+(.+)\s+((?:every|daily|weekly|monthly|quarterly|yearly|annually"
    r"|off|never|stop)\b.*)$",
    re.IGNORECASE,
)
# "nudge <N | name> at <time | bedtime>" or "nudge <N | name> off"
_NUDGE_AT_RE = re.compile(r"^nudge\s+(.+)\s+(?:at\s+(.+?)|(off))$", re.IGNORECASE)
_NEXT_STEP_RE = re.compile(r"\s*(?:→|->|\bnext\s*:)\s*", re.IGNORECASE)


def _split_next_step(text: str) -> tuple[str, str]:
    """ "sent the PDF → follow up Sunday" → ("sent the PDF", "follow up Sunday").
    The separator is →, -> or "next:"; without one it's all outcome."""
    outcome, _, next_step = _NEXT_STEP_RE.sub("\x00", text, count=1).partition("\x00")
    return outcome.strip(), next_step.strip()


class TextRouter:
    def __init__(self, bot, services, shabbat, allowed_user: int) -> None:
        self.bot = bot
        self.logs = services.logs
        self.agenda = services.agenda
        self.backlog = services.backlog
        self.reminders = services.reminders
        self.gcal = services.gcal
        self.weekly_goals = services.weekly_goals
        self.planner = services.planner
        self.hypotheses = services.hypotheses
        self.food_registry = services.food_registry
        # "#task … tomorrow" → the task's due date (see tasks.TaskDue).
        self.task_due = TaskDue(self.logs)
        self.tasks = TaskWriter(self.logs)
        self.projects = ProjectWriter(self.logs)
        # Phase 5c thread state (set by bot.py). None = no corrections-by-number
        # and no multi-item split, e.g. in tests that don't need them.
        self.threads: ThreadStore | None = None
        self.shabbat = shabbat
        self.allowed_user = allowed_user
        # Set by bot.py once both features exist — process_text commits user-added
        # agenda items through the agenda feature. Typed Any (not the concrete
        # AgendaHandlers) to avoid importing bot.py's composition-root modules here.
        self.agenda_feature: Any = None
        # Set by bot.py — the grocery plugin, so confirmed voice transcripts opening
        # with "grocery"/"groceries" route into the list instead of a plain log.
        self.grocery: Any = None
        # Set by bot.py — the habit plugin, so "add X habit" / "remove habit X"
        # utterances route into the tracked-habits list instead of a plain log.
        self.habit_feature: Any = None
        # Set by bot.py after plugins are built — used to collect plugin classification
        # tags for the LLM and to dispatch LLM-classified messages to plugin handlers.
        self.plugins: list = []
        # Set by bot.py — the reclassify feature, which owns the Edit/Reclassify
        # buttons attached to every classified message (unsure tags wait for the evening review).
        self.reclassify: Any = None
        # Conversation state owned here (single-user bot, in-memory is fine).
        self._awaiting_time: dict = {}  # chat_id -> partial reminder dict waiting for a time reply
        self._awaiting_candles: dict = {}  # chat_id -> True
        self._awaiting_voice_edit: dict = {}  # chat_id -> pending transcript text
        # chat_id -> prosodic features of the pending voice note (survives the
        # transcript-edit loop — the audio doesn't change when the text does).
        self._pending_affect: dict = {}
        # chat_id -> {"raw", "estimate", "adjusting": bool, "was_adjusted": bool}
        # for the food confirm flow
        self._awaiting_food: dict = {}
        # chat_id -> entry_id of the most recently logged food entry this session —
        # the target for a bare retraction ("scratch that") with no food named.
        self._last_food_entry: dict = {}
        # chat_id -> {"alias", "values"} for a pending "save as default?" prompt.
        self._awaiting_food_default: dict = {}
        # chat_id -> {"kind": "shabbat"|"travel", "resolved": LocationInfo} for a
        # pending location-override confirmation (exact command or LLM guess) —
        # nothing is applied until the user confirms it.
        self._pending_location: dict = {}

    def register(self, app: Application) -> None:
        app.add_handler(MessageHandler(filters.VOICE, self.handle_voice))
        app.add_handler(MessageHandler(filters.Document.ALL, self.handle_document))
        app.add_handler(MessageHandler(filters.PHOTO, self.handle_photo))
        app.add_handler(CommandHandler("backdate", self.cmd_backdate))
        app.add_handler(CommandHandler("undofood", self.cmd_undo_food))
        app.add_handler(
            CallbackQueryHandler(self.handle_voice_callback, pattern="^voice_")
        )
        app.add_handler(
            CallbackQueryHandler(self.handle_food_callback, pattern="^food_(?!del:)")
        )
        app.add_handler(
            CallbackQueryHandler(self.handle_food_delete_callback, pattern="^food_del:")
        )
        app.add_handler(
            CallbackQueryHandler(self.handle_food_default_callback, pattern="^fdreg:")
        )
        app.add_handler(
            CallbackQueryHandler(self.handle_route_callback, pattern="^route:")
        )
        app.add_handler(
            CallbackQueryHandler(self.handle_location_callback, pattern="^loc:")
        )

    # --- Candle-lighting prompt state (shared with the morning_plan job) ---

    def expect_candle_time(self, chat_id: int) -> None:
        self._awaiting_candles[chat_id] = True

    # --- Pending-reply interceptors (called by bot.py's handle_message) ---

    async def try_handle_voice_edit(self, update: Update) -> bool:
        """If the user is editing a voice transcript, capture their reply and
        re-show the confirm/edit buttons. Returns True if it consumed the message."""
        # Only ever called from bot.py's handle_message, registered for
        # filters.TEXT — a text message always has a chat and non-None text.
        assert update.effective_chat is not None
        assert update.message is not None and update.message.text is not None
        chat_id = update.effective_chat.id
        if (
            chat_id in self._awaiting_voice_edit
            and self._awaiting_voice_edit[chat_id] == "__edit__"
        ):
            text = update.message.text.strip()
            self._awaiting_voice_edit[chat_id] = text
            keyboard = inline_keyboard_markup(
                [
                    [
                        InlineKeyboardButton("✅ OK", callback_data="voice_ok"),
                        InlineKeyboardButton("✏️ Edit", callback_data="voice_edit"),
                    ]
                ]
            )
            await update.message.reply_text(f'🎙 "{text}"', reply_markup=keyboard)
            return True
        return False

    async def try_handle_candle_reply(self, update: Update) -> bool:
        """If we asked for candle-lighting time, parse this reply. Returns True if
        it consumed the message."""
        # Only ever called from bot.py's handle_message, registered for
        # filters.TEXT — a text message always has a chat and non-None text.
        assert update.effective_chat is not None
        assert update.message is not None and update.message.text is not None
        chat_id = update.effective_chat.id
        if not self._awaiting_candles.pop(chat_id, False):
            return False
        text = update.message.text.strip()
        t = _parse_time(text)
        if t:
            self.shabbat.save_candle_lighting(t)
            await update.message.reply_text(self.shabbat.candle_confirmation(t))
            return True
        # Not a valid time. Only re-prompt if it actually looks like a time attempt;
        # otherwise the user has moved on (e.g. a check-in), so drop the candle prompt
        # and let this message be handled normally instead of hijacking it.
        if re.fullmatch(r"\s*\d{1,2}[:.\s]?\d{0,2}\s*", text):
            self._awaiting_candles[chat_id] = True
            await update.message.reply_text(
                "Couldn't parse that time. Send it again (e.g. 19:45)."
            )
            return True
        return False  # fall through — the candle await was already cleared by .pop()

    async def try_handle_time_reply(self, update: Update) -> bool:
        """If a reminder is waiting on a time, finish creating it. Returns True if
        it consumed the message."""
        # Only ever called from bot.py's handle_message, registered for
        # filters.TEXT — a text message always has a chat and non-None text.
        assert update.effective_chat is not None
        assert update.message is not None and update.message.text is not None
        chat_id = update.effective_chat.id
        if chat_id not in self._awaiting_time:
            return False
        partial = self._awaiting_time.pop(chat_id)
        text = update.message.text.strip()
        t = _parse_time(text)
        if not t:
            await update.message.reply_text(
                "Couldn't parse that as a time. Reminder cancelled."
            )
            return True
        from datetime import date as _date

        entry = self.reminders.add(
            text=partial["text"],
            reminder_type=partial["type"],
            **{k: v for k, v in partial.items() if k not in ("text", "type")},
            time=t,
        )
        d = entry.get("date", _date.today().isoformat())
        when = "today" if d == _date.today().isoformat() else d
        await update.message.reply_text(
            f'⏰ Reminder set: "{entry["text"]}" on {when} at {t}'
        )
        return True

    # --- Voice intake ---

    async def handle_voice(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        # Registered for filters.VOICE — a voice message always has a sender,
        # a chat, and a populated .voice field.
        assert update.effective_user is not None
        if update.effective_user.id != self.allowed_user:
            return
        assert update.effective_chat is not None
        assert update.message is not None and update.message.voice is not None

        trace = latency.start("voice")
        latency.note(audio_seconds=update.message.voice.duration)
        try:
            await self._handle_voice(update, context)
        finally:
            latency.finish(self.logs.db, trace)

    async def _handle_voice(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        assert update.effective_chat is not None
        assert update.message is not None and update.message.voice is not None
        with latency.stage("download.get_file"):
            tg_file = await update.message.voice.get_file()
        with tempfile.NamedTemporaryFile(suffix=".ogg", delete=False) as tmp:
            tmp_path = tmp.name

        chat_id = update.effective_chat.id
        try:
            with latency.stage("download"):
                await tg_file.download_to_drive(tmp_path)
            # Synchronous Whisper round-trip (may be two passes for Arabic/Hebrew).
            # Off-load to a thread so the event loop stays free during the network call.
            result = await asyncio.to_thread(
                transcribe_with_language_detection, tmp_path
            )
            text = result["text"]
            # Local prosodic features from the same audio (librosa, no network).
            # Best-effort: a failed feature pass must never block the transcript.
            try:
                from affect import extract_affect

                with latency.stage("affect"):
                    self._pending_affect[chat_id] = await asyncio.to_thread(
                        extract_affect, tmp_path, len(text.split())
                    )
            except Exception:
                logging.getLogger(__name__).exception("Affect extraction failed")
                self._pending_affect.pop(chat_id, None)
        finally:
            os.unlink(tmp_path)

        # Log immediately, correct afterwards: no OK/Edit tap. The transcript is
        # echoed so a mis-hearing is visible, then routed exactly as an OK tap was.
        with latency.stage("echo"):
            await update.message.reply_text(f'🎙 "{text}"')

        def reply(msg, **kw):
            return context.bot.send_message(chat_id=chat_id, text=msg, **kw)

        await self._route_voice_text(chat_id, text, reply)

    async def _route_voice_text(self, chat_id: int, text: str, reply) -> None:
        """Send a transcript down the normal intake path: grocery notes to the
        grocery list, everything else through process_text (classify + log, with
        the voice note's affect features attached)."""
        affect = self._pending_affect.pop(chat_id, None)
        # "grocery …" voice notes go to the grocery list; anything else (or a
        # note that only looked like groceries) falls through to a normal log.
        if self.grocery and await self.grocery.handle_voice_text(text, reply):
            return
        await self.process_text(
            text,
            reply,
            chat_id=chat_id,
            extra={"affect_features": affect} if affect else None,
        )

    async def handle_document(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Ingest an uploaded HTML/text document: extract tasks + insights, add the
        tasks to today's agenda, log the insights, and report what was captured."""
        # Registered for filters.Document.ALL — a document message always has
        # a sender and a populated .document field.
        assert update.effective_user is not None
        if update.effective_user.id != self.allowed_user:
            return
        assert update.message is not None
        doc = update.message.document
        if not doc:
            return
        name = doc.file_name or "document"
        lower = name.lower()
        is_text = lower.endswith((".html", ".htm", ".txt", ".md")) or (
            doc.mime_type or ""
        ).startswith("text")
        if not is_text:
            await update.message.reply_text(
                f"I can only read HTML/text files right now (got <code>{html.escape(name)}</code>).",
                parse_mode="HTML",
            )
            return
        if doc.file_size and doc.file_size > 2_000_000:
            await update.message.reply_text(
                "That file is over 2 MB — send a smaller export, please."
            )
            return

        await update.message.reply_text("📄 Reading the document…")
        tg_file = await doc.get_file()
        raw = bytes(await tg_file.download_as_bytearray())
        markup = raw.decode("utf-8", errors="replace")
        text = (
            _html_to_text(markup) if lower.endswith((".html", ".htm")) else markup
        ).strip()
        if not text:
            await update.message.reply_text("Couldn't extract any text from that file.")
            return

        try:
            actions = await self.planner.extract_actions(text, source=name)
        except Exception as e:
            await update.message.reply_text(f"Couldn't process the document: {e}")
            return

        tasks, insights = actions.get("tasks", []), actions.get("insights", [])
        for ins in insights:
            self.logs.write("insight", ins)
        # Tasks go to the someday/backlog, not today's agenda — an uploaded doc is usually
        # planning material to review and pull from later, not today's to-dos.
        for t in tasks:
            self.backlog.add(t)

        if not tasks and not insights:
            await update.message.reply_text(
                f"📄 Read <b>{html.escape(name)}</b>, but found no clear action items.",
                parse_mode="HTML",
            )
            return

        lines = [f"📄 <b>From {html.escape(name)}:</b>"]
        if tasks:
            lines.append("\n<b>Added to your backlog</b> (review with /backlog)")
            lines += [f"• {html.escape(t)}" for t in tasks]
        if insights:
            lines.append("\n<b>Logged as insights</b>")
            lines += [f"• {html.escape(i)}" for i in insights]
        msg = await update.message.reply_text("\n".join(lines), parse_mode="HTML")
        await voice.offer(self.bot, msg)

    async def handle_photo(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """A photo is treated as food: read the label / identify the dish via vision,
        then hand off to the same confirm/adjust UI the `food:` text path uses."""
        # Registered for filters.PHOTO — a photo message always has a sender,
        # a chat, and a populated .photo field.
        assert update.effective_user is not None
        if update.effective_user.id != self.allowed_user:
            return
        assert update.effective_chat is not None
        assert update.message is not None
        photos = update.message.photo
        if not photos:
            return
        chat_id = update.effective_chat.id
        caption = (update.message.caption or "").strip()
        hint = re.sub(
            r"^(food|ate)\s*[:\s]\s*", "", caption, flags=re.IGNORECASE
        ).strip()

        await update.message.reply_text("📷 Looking at that…")
        tg_file = await photos[-1].get_file()  # [-1] = highest resolution
        img = bytes(await tg_file.download_as_bytearray())
        try:
            estimate = await self.planner.estimate_food_from_image(
                img, "image/jpeg", hint
            )
        except Exception as e:
            await update.message.reply_text(f"Couldn't read the image: {e}")
            return
        if not estimate:
            await update.message.reply_text(
                "Couldn't spot any food in that photo. If it is food, add a caption like "
                "<code>food: a bottle of kefir</code>.",
                parse_mode="HTML",
            )
            return
        estimate = _apply_registry_defaults(estimate, self.food_registry)

        raw = hint or "this"
        self._awaiting_food[chat_id] = {
            "raw": raw,
            "estimate": estimate,
            "adjusting": False,
        }
        await update.message.reply_text(
            _format_food_estimate(raw, estimate),
            reply_markup=_food_keyboard(),
            parse_mode="HTML",
        )

    async def handle_voice_callback(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ):
        """Legacy: voice notes are now logged without a confirm step. Kept so
        OK/Edit buttons still in the chat from before that change keep working
        (and, via try_handle_voice_edit, an edited transcript still gets logged).
        Safe to remove once no such buttons matter."""
        # Registered as a CallbackQueryHandler — update.callback_query is
        # always present for a callback-query update.
        assert update.callback_query is not None
        query = update.callback_query
        await safe_answer(query)
        if not isinstance(query.message, Message):
            return  # button on a message Telegram can no longer give us (deleted/expired)
        chat_id = query.message.chat_id

        if query.data == "voice_ok":
            text = self._awaiting_voice_edit.pop(chat_id, None)
            if not text or text == "__edit__":
                await query.edit_message_text("⚠️ No pending transcript.")
                return
            await query.edit_message_text(f'🎙 "{text}"')

            def reply(msg, **kw):
                return context.bot.send_message(chat_id=chat_id, text=msg, **kw)

            await self._route_voice_text(chat_id, text, reply)

        elif query.data == "voice_edit":
            current = self._awaiting_voice_edit.get(chat_id, "")
            self._awaiting_voice_edit[chat_id] = "__edit__"
            await query.edit_message_text(
                f"✏️ Copy, edit, and send back:\n\n<code>{html.escape(current)}</code>",
                parse_mode="HTML",
            )

    async def handle_food_callback(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Confirm or adjust a pending food estimate."""
        # Registered as a CallbackQueryHandler — update.callback_query is
        # always present for a callback-query update.
        assert update.callback_query is not None
        query = update.callback_query
        await query.answer()
        if query.from_user.id != self.allowed_user:
            return
        if not isinstance(query.message, Message):
            return  # button on a message Telegram can no longer give us (deleted/expired)
        chat_id = query.message.chat_id
        pending = self._awaiting_food.get(chat_id)
        if not pending:
            await query.edit_message_text("⚠️ No pending food entry.")
            return

        if query.data == "food_confirm":
            self._awaiting_food.pop(chat_id, None)
            content = _food_log_content(pending["raw"], pending["estimate"])
            entry_id = self.logs.write("food", content)
            self._last_food_entry[chat_id] = entry_id
            await query.edit_message_text(
                _format_food_estimate(pending["raw"], pending["estimate"])
                + "\n\n✅ <b>Logged.</b>",
                parse_mode="HTML",
            )
            # Only an Adjust round-trip is a deliberate correction — a plain confirm
            # of the raw LLM guess isn't training signal for "this alias's true value".
            if pending.get("was_adjusted"):
                await self._maybe_prompt_food_default(
                    chat_id, pending["raw"], pending["estimate"]["total"], context
                )
        elif query.data == "food_adjust":
            pending["adjusting"] = True
            pending["was_adjusted"] = True
            await query.edit_message_text(
                _format_food_estimate(pending["raw"], pending["estimate"])
                + "\n\n✏️ Tell me the correction (e.g. <i>the lasagna was ~400g, no salad</i>).",
                parse_mode="HTML",
            )
        elif query.data == "food_cancel":
            self._awaiting_food.pop(chat_id, None)
            await query.edit_message_text("👍 OK, not logged.")

    async def _maybe_prompt_food_default(
        self, chat_id: int, alias: str, totals: dict, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """After a corrected food entry is confirmed, check whether this alias has
        now been corrected twice with materially the same values — if so, offer to
        save it as a default so future logs skip estimation entirely."""
        proposal = self.food_registry.record_correction(
            alias,
            totals["kcal"],
            totals["protein_g"],
            totals["fat_g"],
            totals["carbs_g"],
        )
        if proposal is None:
            return
        self._awaiting_food_default[chat_id] = proposal
        await context.bot.send_message(
            chat_id=chat_id,
            text=(
                f"💾 Save <b>{html.escape(proposal['alias'])}</b> as a default: "
                f"~{proposal['kcal']:g} kcal, {proposal['protein_g']:g}g protein, "
                f"{proposal['fat_g']:g}g fat, {proposal['carbs_g']:g}g carbs?"
            ),
            parse_mode="HTML",
            reply_markup=inline_keyboard_markup(
                [
                    [
                        InlineKeyboardButton(
                            "✅ Save default", callback_data="fdreg:yes"
                        ),
                        InlineKeyboardButton("❌ No thanks", callback_data="fdreg:no"),
                    ]
                ]
            ),
        )

    async def handle_food_default_callback(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Confirm or decline the "save as default?" auto-promotion prompt."""
        # Registered as a CallbackQueryHandler — update.callback_query is
        # always present for a callback-query update.
        assert update.callback_query is not None
        query = update.callback_query
        await safe_answer(query)
        if query.from_user.id != self.allowed_user:
            return
        if not isinstance(query.message, Message):
            return  # button on a message Telegram can no longer give us (deleted/expired)
        chat_id = query.message.chat_id
        proposal = self._awaiting_food_default.pop(chat_id, None)
        if not proposal:
            await query.edit_message_text("⚠️ No pending default to save.")
            return
        if query.data == "fdreg:yes":
            self.food_registry.set_default(
                proposal["alias"],
                proposal["kcal"],
                proposal["protein_g"],
                proposal["fat_g"],
                proposal["carbs_g"],
            )
            await query.edit_message_text(
                f"✅ Saved <b>{html.escape(proposal['alias'])}</b> as a default.",
                parse_mode="HTML",
            )
        else:
            self.food_registry.suppress_prompt(proposal["alias"])
            await query.edit_message_text("👍 Won't ask again for a while.")

    async def _estimate_food_retrying(
        self, text: str, correction: str = ""
    ) -> dict | None:
        """planner.estimate_food, with one retry — Anthropic hiccups (timeouts, rate
        limits) are usually transient, and silently falling back to a macro-less log
        entry on the first failure is worse than one extra call. Logs both failures
        so a persistent problem is visible instead of just showing up as unexplained
        macro-less entries in /macros."""
        for attempt in (1, 2):
            try:
                estimate = await self.planner.estimate_food(text, correction)
                if estimate:
                    return estimate
            except Exception:
                logging.getLogger(__name__).exception(
                    "estimate_food failed (attempt %d/2) for %r", attempt, text
                )
        return None

    async def try_handle_food_adjust(self, update: Update) -> bool:
        """If a food estimate is awaiting a portion correction, re-estimate from the
        user's reply. Returns True if it consumed the message."""
        # Only ever called from bot.py's handle_message, registered for
        # filters.TEXT — a text message always has a chat and non-None text.
        assert update.effective_chat is not None
        assert update.message is not None and update.message.text is not None
        chat_id = update.effective_chat.id
        pending = self._awaiting_food.get(chat_id)
        if not pending or not pending.get("adjusting"):
            return False
        correction = update.message.text.strip()
        estimate = await self._estimate_food_retrying(pending["raw"], correction)
        if not estimate:
            pending["adjusting"] = False
            await update.message.reply_text(
                "Couldn't re-estimate that. Log the original estimate, or cancel?",
                reply_markup=inline_keyboard_markup(
                    [
                        [
                            InlineKeyboardButton(
                                "✅ Log original", callback_data="food_confirm"
                            ),
                            InlineKeyboardButton(
                                "❌ Don't log", callback_data="food_cancel"
                            ),
                        ]
                    ]
                ),
            )
            return True
        pending["estimate"] = estimate
        pending["adjusting"] = False
        await update.message.reply_text(
            _format_food_estimate(pending["raw"], estimate),
            reply_markup=_food_keyboard(),
            parse_mode="HTML",
        )
        return True

    # --- The dispatcher ---

    @staticmethod
    def _classify_entry(text: str) -> tuple[str, str]:
        """Map a raw message to (tag, content) using the prefix rules: a check-in, a
        known prefix (insight:, habit:, injection: …), or a bare #log. Shared by the live
        dispatcher and /backdate so both classify entries identically."""
        lower = _normalize(text.lower()).strip(".,!?;: ")
        checkin_m = _CHECKIN_RE.match(text)
        if checkin_m:
            return "checkin", (checkin_m.group(1) or "").strip()
        first_word_m = re.match(r"^(\w+)[,:.\s]\s*(.*)", lower, re.DOTALL)
        first_word = first_word_m.group(1) if first_word_m else ""
        for prefix, t in PREFIXES.items():
            keyword = prefix.rstrip(": ")
            if first_word == keyword or lower.startswith(prefix):
                content = re.sub(
                    r"^\w+[,:.\s]\s*", "", text, count=1, flags=re.IGNORECASE
                ).strip()
                return t.lstrip("#"), content
        # Rules-first: an entry carrying an explicit calorie + macro breakdown is
        # unambiguously food — tag it without an LLM call.
        if _is_nutrition_breakdown(text):
            return "food", text
        return "log", text

    def _find_food_entry_to_retract(self, chat_id: int, item: str | None):
        """Resolve the target for a retraction command. `item` given -> fuzzy-match
        against today's food entries (DB-backed, works across restarts); `item` is
        None (a bare "scratch that") -> the last food entry logged this session
        (in-memory, matches the acceptance test's "same session" framing — a bare
        retraction after a restart with nothing tracked correctly no-ops)."""
        today = datetime.now(current_tz()).date()
        food_rows = [
            r for r in self.logs.db.entries_for_date(today) if r["tag"] == "food"
        ]
        if not food_rows:
            return None

        if item is None:
            last_id = self._last_food_entry.get(chat_id)
            if last_id is None:
                return None
            return next((r for r in food_rows if r["id"] == last_id), None)

        query_text = item.strip().lower()
        contents = [r["content"].lower() for r in food_rows]
        matches_idx = [
            i
            for i, c in enumerate(contents)
            if query_text in c or c.split(" — ")[0] in query_text
        ]
        if not matches_idx:
            close = difflib.get_close_matches(query_text, contents, n=1, cutoff=0.3)
            if close:
                matches_idx = [contents.index(close[0])]
        if not matches_idx:
            return None
        # food_rows is chronological (ORDER BY ts) — the last match index is the
        # most recently logged entry among the matches.
        return food_rows[matches_idx[-1]]

    async def _apply_food_retraction(self, reply, entry, fraction: float) -> None:
        negation_id = self.logs.log_food_negation(entry["id"], fraction, note="retract")
        if negation_id is None:
            await reply("Found that entry, but it has no parseable macros to retract.")
            return
        pct = round(fraction * 100)
        first_line = entry["content"].splitlines()[0]
        await reply(
            f'↩️ Noted — retracted ~{pct}% of "{first_line}". '
            f"Original entry kept; today's total updated."
        )

    def _food_manage_message(self) -> tuple[str, InlineKeyboardMarkup]:
        today = datetime.now(current_tz()).date()
        rows = self.logs.db.entries_for_date(today)
        food_rows = [r for r in rows if r["tag"] == "food"]
        if food_rows:
            # Already-fully-retracted entries (net eaten fraction <= 0) drop off the
            # picker so a repeated tap can't double-negate one into net-negative totals.
            negations = self.logs.db.food_negations_for_entry_ids(
                [r["id"] for r in food_rows]
            )
            retracted: dict[int, float] = {}
            for n in negations:
                retracted[n["ref_entry_id"]] = (
                    retracted.get(n["ref_entry_id"], 0.0) + n["fraction"]
                )
            food_rows = [r for r in food_rows if retracted.get(r["id"], 0.0) < 1.0]
        if not food_rows:
            return "No food logged today.", inline_keyboard_markup([])
        kbd_rows = []
        for r in food_rows:
            label = r["content"][:40] + ("…" if len(r["content"]) > 40 else "")
            t = r["ts"][11:16]
            kbd_rows.append(
                [
                    InlineKeyboardButton(f"{t} {label}", callback_data="noop"),
                    InlineKeyboardButton("↩️", callback_data=f"food_del:{r['id']}"),
                ]
            )
        return "🍽 <b>Today's food — tap ↩️ to retract:</b>", inline_keyboard_markup(
            kbd_rows
        )

    async def cmd_undo_food(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """/undofood — pick a food entry from today to retract (never deletes)."""
        # Registered as a CommandHandler — a command always arrives as a
        # message, with a sender.
        assert update.effective_user is not None
        if update.effective_user.id != self.allowed_user:
            return
        assert update.message is not None
        text, keyboard = self._food_manage_message()
        await update.message.reply_text(text, parse_mode="HTML", reply_markup=keyboard)

    async def handle_food_delete_callback(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Fully retract a food entry — appends a negation via the same path
        _apply_food_retraction uses; never deletes or mutates the original row."""
        # Registered as a CallbackQueryHandler — update.callback_query is
        # always present for a callback-query update.
        assert update.callback_query is not None
        query = update.callback_query
        await query.answer()
        if query.from_user.id != self.allowed_user:
            return
        assert query.data is not None  # every button we create sets callback_data
        entry_id = int(query.data.split(":", 1)[1])
        self.logs.log_food_negation(entry_id, 1.0, note="undofood")
        text, keyboard = self._food_manage_message()
        if not inline_keyboard_rows(keyboard):
            await query.edit_message_text("↩️ Retracted. No more food entries today.")
        else:
            await query.edit_message_text(
                text, parse_mode="HTML", reply_markup=keyboard
            )

    async def _classify_entry_with_llm(
        self, text: str
    ) -> tuple[str, str, float | None]:
        """Like _classify_entry but falls back to Haiku when no prefix is detected.

        Gathers classification_tags from registered plugins so each plugin's tags
        are included in the LLM enum and prompt without hardcoding them here.

        Returns (tag, content, confidence). Confidence is only reported by the
        embedding classifier (its KNN vote share); prefix rules and the LLM path
        return None, which downstream treats as "no low-confidence prompt".
        """
        tag, content = self._classify_entry(text)
        if tag != "log":
            return tag, content, None
        # Rules-first: a bare entry that exactly matches a known habit string ("daily
        # walk") is routed to #habit deterministically — no LLM classification call.
        try:
            if habit := exact_habit_match(text, self.logs.db):
                return "habit", habit, None
        except Exception:
            pass
        # Only the genuinely ambiguous middle reaches a classifier. Which classifier is
        # swappable via OPS_CLASSIFIER: "hybrid" (default) runs the local KNN first and
        # only pays for an LLM call when its vote is weak; "embedding" and "llm" run one
        # path alone, so the two can still be compared side-by-side.
        confidence = None
        try:
            extra_tags = [
                t
                for plugin in self.plugins
                for t in getattr(plugin, "classification_tags", [])
            ]
            if _food_negative_signal(text):
                # The intent gate fired: the LLM classifier is structurally unable
                # to tag this "food" for this call, rather than relying on prompt
                # instructions alone. Everything else about the message (habit,
                # checkin, task, ...) is still classified normally.
                extra_tags = [t for t in extra_tags if t.get("tag") != "food"]
            mode = os.environ.get("OPS_CLASSIFIER", "hybrid")
            if mode == "embedding":
                from classifier import classify_entry_embedding_confidence

                tag, confidence = await classify_entry_embedding_confidence(
                    text, self.logs.db, extra_tags=extra_tags or None
                )
            elif mode == "hybrid":
                tag, confidence = await self._classify_hybrid(text, extra_tags)
            else:
                tag = await classify_entry(text, extra_tags=extra_tags or None)
        except Exception:
            pass  # keep "log" on any classifier failure
        return tag, content, confidence

    async def _classify_hybrid(
        self, text: str, extra_tags: list[dict]
    ) -> tuple[str, float | None]:
        """Embedding-KNN first; the LLM is only consulted as a tie-break when the
        vote is weak. Agreement upgrades a weak vote to confident (no picker);
        disagreement defers to the LLM's tag but keeps the low confidence so the
        entry goes to the evening review. If the embedding path fails entirely (no OpenAI
        key, empty reference set), the LLM alone answers with no confidence —
        the same behavior as the old default."""
        threshold = self.reclassify.confidence_threshold if self.reclassify else 0.55
        try:
            from classifier import classify_entry_embedding_confidence, known_tags

            tag, confidence = await classify_entry_embedding_confidence(
                text, self.logs.db, extra_tags=extra_tags or None
            )
        except Exception:
            return await classify_entry(text, extra_tags=extra_tags or None), None
        # A plugin tag with zero reference examples (e.g. "grocery" before any of its
        # entries land in the DB) can never win the KNN vote — its absence doesn't
        # lower the winner's confidence, it just means the right answer was never on
        # the ballot. Treat that as low confidence so the LLM tie-break still runs.
        cold_start_tags = {t["tag"] for t in extra_tags} - known_tags()
        if confidence >= threshold and not cold_start_tags:
            return tag, confidence
        try:
            llm_tag = await classify_entry(text, extra_tags=extra_tags or None)
        except Exception:
            return tag, confidence  # tie-break unavailable — keep the KNN vote
        if llm_tag == tag:
            return tag, threshold  # both agree — treat as confident
        return llm_tag, confidence

    async def cmd_backdate(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """/backdate <date> <entry> — log an entry as of a past day (e.g. yesterday's
        Daf Yomi that never got logged). The remainder is parsed exactly like a normal
        message, but written with the resolved date so streaks and daily logs see it."""
        # Registered as a CommandHandler — a command always arrives as a
        # message, with a sender.
        assert update.effective_user is not None
        if update.effective_user.id != self.allowed_user:
            return
        assert update.message is not None
        reply = update.message.reply_text
        usage = (
            "Usage: <code>/backdate &lt;when&gt; &lt;entry&gt;</code>\n"
            "e.g. <code>/backdate yesterday habit: daf yomi</code>\n"
            "when can be: yesterday, today, a weekday (fri / last fri), "
            "<code>2 days ago</code>, <code>-1</code>, or an ISO date "
            "(<code>2026-06-06</code>)."
        )

        args = (update.message.text or "").split(maxsplit=1)
        if len(args) < 2 or not args[1].strip():
            await reply(usage, parse_mode="HTML")
            return

        when_date, entry_text = _parse_backdate(args[1])
        if when_date is None:
            await reply(
                "Couldn't read a past date there.\n\n" + usage, parse_mode="HTML"
            )
            return
        if not entry_text:
            await reply(
                "Got the date, but nothing to log.\n\n" + usage, parse_mode="HTML"
            )
            return

        tag, content, _ = await self._classify_entry_with_llm(entry_text)

        # Resolve free-text habit logs to a defined habit name, same as the live path, so
        # the backfilled day matches the checklist exactly and counts toward the streak.
        if tag == "habit":
            try:
                matched = await match_habit(content, self.logs.db)
                if matched:
                    content = matched
            except Exception:
                pass

        # Stamp the entry at the current time-of-day on the target date — habits/logs only
        # use the day, and a plausible time keeps within-day ordering sane.
        now = datetime.now(current_tz())
        when = datetime.combine(when_date, now.timetz())
        try:
            if tag == "habit" and self.habit_feature:
                await self.habit_feature.record_habit_completion(content, when=when)
            else:
                self.logs.write(tag, content, when=when)
        except Exception as e:
            await reply(f"Couldn't save that: {e}")
            return

        await reply(
            f"⏪ Logged #{html.escape(tag)} for "
            f"<b>{when_date.strftime('%a %b %d')}</b>: {html.escape(content)}",
            parse_mode="HTML",
        )

    async def process_text(
        self,
        text: str,
        reply,
        chat_id: int = 0,
        extra: dict | None = None,
        reply_to_message_id: int | None = None,
    ) -> None:
        """Handle one message's text. Timed as a "text" trace unless it is part
        of a voice note's trace already (see latency.py)."""
        if latency.current() is not None:
            await self._process_in_thread(
                text, reply, chat_id, extra, reply_to_message_id
            )
            return
        trace = latency.start("text")
        try:
            await self._process_in_thread(
                text, reply, chat_id, extra, reply_to_message_id
            )
        finally:
            latency.finish(self.logs.db, trace)

    async def _process_in_thread(
        self,
        text: str,
        reply,
        chat_id: int,
        extra: dict | None,
        reply_to_message_id: int | None,
    ) -> None:
        """Phase 5c: a follow-up that corrects the open thread (or the bot
        message it replies to) is applied as operations on numbered entries;
        anything else is processed normally, and whatever it logs becomes the
        chat's new open thread, with each bot reply mapped to its entries."""
        if self.threads is None or not chat_id:
            await self._process_text(text, reply, chat_id, extra)
            return
        with latency.stage("correction"):
            lines = await threads_mod.try_correct(
                self.threads,
                self.logs,
                propose_corrections,
                chat_id,
                text,
                reply_to_message_id,
            )
        if lines:
            await reply("\n".join(lines))
            return

        before = self._max_entry_id()
        sent: list[tuple[Any, str]] = []

        async def tracking_reply(msg, **kw):
            message = await reply(msg, **kw)
            sent.append((message, msg))
            return message

        await self._process_text(text, tracking_reply, chat_id, extra)

        entry_ids = [
            r["id"]
            for r in self.logs.db.query(
                "SELECT id FROM entries WHERE id > ? AND tag NOT IN "
                "('edit', 'reminder', 'agenda', 'habit_missed') ORDER BY id",
                (before,),
            )
        ]
        if not entry_ids:
            return
        turns = [{"role": "user", "text": text}] + [
            {"role": "bot", "text": str(msg)} for _, msg in sent
        ]
        self.threads.open_thread(chat_id, entry_ids, turns)
        for message, _ in sent:
            message_id = getattr(message, "message_id", None)
            if isinstance(message_id, int):
                self.threads.remember_message(chat_id, message_id, entry_ids)

    def _max_entry_id(self) -> int:
        rows = self.logs.db.query("SELECT COALESCE(MAX(id), 0) AS m FROM entries")
        return rows[0]["m"]

    # Tags a split item may land on. Anything with its own flow (food's
    # estimate/confirm, Habitify, hypothesis evaluation, feedback, plugin tags)
    # or its own privacy (#discrete is never echoed back) makes the message
    # fall back to being handled whole, as before.
    _SPLIT_SIMPLE_TAGS = frozenset(
        {"note", "insight", "task", "friction", "win", "checkin", "log", "backlog"}
    )

    async def _split(self, text: str) -> list[str]:
        """Multi-item message → items (each a verbatim piece of the text), or []
        to keep it whole. Lines/bullets split deterministically; one paragraph
        only asks the model when it might hold several items."""
        if self.threads is None:
            return []
        items = threads_mod.split_lines(text)
        if items:
            return items
        if not threads_mod.might_hold_several(text):
            return []
        try:
            with latency.stage("split"):
                proposed = await split_message(text)
        except Exception:
            return []
        return threads_mod.validate_split(text, proposed)

    async def _log_items(self, items: list[str], reply, extra: dict | None) -> bool:
        """Log each split item as its own entry and echo them numbered.
        Returns False (nothing written) if any item needs its own flow."""
        classified = []
        for item in items:
            with latency.stage("classify"):
                tag, content, confidence = await self._classify_entry_with_llm(item)
            if tag not in self._SPLIT_SIMPLE_TAGS:
                return False
            classified.append((tag, content, confidence))
        lines = [f"Logged {len(items)}:"]
        for n, (tag, content, confidence) in enumerate(classified, 1):
            item_extra = dict(extra) if (extra and n == 1) else {}
            note = ""
            if self._is_low_confidence(confidence):
                item_extra["review"] = {
                    "guess": tag,
                    "confidence": round(confidence or 0, 2),
                }
                note = " (unsure, in tonight's review)"
            elif tag == "task" and (due := self.task_due.due_for(content)):
                item_extra["due"] = due.isoformat()
                note = f" 📅 due {describe_due(due, date.today())}"
            with latency.stage("write"):
                self.logs.write(tag, content, extra=item_extra or None)
            lines.append(f"{n}. #{tag} — {content}{note}")
        lines.append("Reply to fix one, e.g. “2 is a task”.")
        await reply("\n".join(lines))
        return True

    async def _try_project_command(self, text: str, reply) -> bool:
        new_m = re.match(
            r"^new\s+project[:\s]+(.+?)\s*(?:→|->|:)\s*(.+)$", text.strip(), re.I
        )
        next_m = re.match(r"^next\s+(?:for\s+)?(.+?)\s*:\s*(.+)$", text.strip(), re.I)
        post_m = re.match(
            r"^new\s+post[:\s]+(.+?)(?:\s*(?:→|->)\s*(.+))?$", text.strip(), re.I
        )
        stage_m = re.match(
            r"^post\s+(.+?)\s*:\s*(idea|outline|draft|published)\b\s*(\S*)$",
            text.strip(),
            re.I,
        )
        pnote_m = re.match(
            r"^post\s+(.+?)\s*:\s*note\s+(.+)$", text.strip(), re.I | re.S
        )
        try:
            if post_m:
                p = self.projects.create(
                    post_m.group(1),
                    "",
                    post_m.group(2) or "",
                    source="telegram",
                    kind="content",
                )
                na = f' Next: "{p.next_action.title}".' if p.next_action else ""
                await reply(f'💡 New piece: "{p.name}" (idea).{na} /content')
                return True
            if stage_m:
                p = self.projects.set_stage(
                    stage_m.group(1),
                    stage_m.group(2),
                    stage_m.group(3),
                    source="telegram",
                )
                if p.stage == "published":
                    await reply(
                        f'🎉 "{p.name}" published.{" " + p.url if p.url else ""}'
                    )
                else:
                    stalled = (
                        " It needs a next action: next <name>: <step>"
                        if p.stalled
                        else ""
                    )
                    await reply(f'📝 "{p.name}" is now at {p.stage}.{stalled}')
                return True
            if pnote_m:
                p = self.projects.add_note(
                    pnote_m.group(1), pnote_m.group(2), source="telegram"
                )
                await reply(f'📝 Note added to "{p.name}" ({len(p.notes)} notes).')
                return True
            if new_m:
                p = self.projects.create(
                    new_m.group(1), "", new_m.group(2), source="telegram"
                )
                await reply(
                    f'📂 Project "{p.name}" started. Next action: '
                    f'"{p.next_action.title if p.next_action else "?"}". /projects'
                )
                return True
            if next_m:
                p = self.projects.set_next_action(
                    next_m.group(1), next_m.group(2), source="telegram"
                )
                await reply(
                    f'▶️ {p.name} → "{p.next_action.title if p.next_action else "?"}"'
                )
                return True
        except TaskError as e:
            if (next_m or stage_m or pnote_m) and str(e).startswith(
                "No project matches"
            ):
                return False  # just a message starting with "next …:" / "post …:"
            await reply(str(e))
            return True
        return False

    async def _task_by_ref(self, ref: str, reply) -> int | None:
        """A task's entry id from a number on today's /agenda or a part of an
        open task's name that matches exactly one. Replies and returns None
        when it can't tell which."""
        if ref.isdigit():
            open_items = self.agenda.get_open()
            n = int(ref)
            if n < 1 or n > len(open_items):
                await reply(f"No open item #{n}.")
                return None
            return open_items[n - 1]["id"]
        hits = [
            t
            for t in TaskStore(self.tasks.logs.db).all()
            if t.status == "open" and ref.lower() in t.title.lower()
        ]
        if len(hits) != 1:
            names = "; ".join(f'"{t.title}"' for t in hits[:5])
            await reply(
                f'No open task matches "{ref}".'
                if not hits
                else f'"{ref}" matches {len(hits)} tasks ({names}). Be more specific.'
            )
            return None
        return hits[0].entry_id

    async def _try_at_command(self, text: str, reply) -> bool:
        """`nudge 2 at bedtime`, `nudge mock OPI at 15:00`, `nudge 2 off`:
        a time-of-day nudge on a task (see time_of_day.py)."""
        m = _NUDGE_AT_RE.match(text.strip())
        if m is None:
            return False
        task_id = await self._task_by_ref(m.group(1).strip(), reply)
        if task_id is None:
            return True
        try:
            task = self.tasks.set_at(
                task_id, (m.group(2) or m.group(3)).strip(), source="telegram"
            )
        except TaskError as e:
            await reply(str(e))
            return True
        if task.at is None:
            await reply(f'"{task.title}" has no time-of-day nudge now.')
        else:
            await reply(
                f'{time_of_day.describe(task.at)}: I\'ll send "{task.title}" then '
                "on each day it's due and still open."
            )
        return True

    async def _try_repeat_command(self, text: str, reply) -> bool:
        """`repeat 2 every 3 months`, `repeat mock OPI quarterly`, `repeat 2
        off`. The task is a number on today's /agenda, or a part of an open
        task's name that matches exactly one."""
        m = _REPEAT_RE.match(text.strip())
        if m is None:
            return False
        ref, every = m.group(1).strip(), m.group(2).strip()
        task_id = await self._task_by_ref(ref, reply)
        if task_id is None:
            return True
        try:
            task = self.tasks.set_repeat(task_id, every, source="telegram")
        except TaskError as e:
            await reply(str(e))
            return True
        if task.rule is None:
            await reply(f'"{task.title}" no longer repeats.')
        else:
            due = date.fromisoformat(task.due) if task.due else None
            when = f", due {describe_due(due, self.tasks.today())}" if due else ""
            await reply(
                f'🔁 "{task.title}" repeats {task.rule.describe()}{when}. '
                "Marking it done or missed brings the next one; dropping it ends it."
            )
        return True

    async def _try_task_command(self, text: str, lower: str, reply) -> bool:
        """Task changes on today's open agenda items, by their number in
        /agenda. Returns True if the message was one of these commands."""
        defer_m = re.match(r"^(?:not\s+today|defer|skip)\s+(\d+)$", lower)
        push_m = re.match(r"^(?:push|defer)\s+(\d+)\s+(?:to|till|until)\s+(.+)$", lower)
        drop_m = re.match(r"^drop\s+(\d+)\b\s*(.*)$", lower)
        note_m = re.match(r"^note\s+(\d+)\s*[:\-–]?\s*(.*)$", lower)
        wait_m = re.match(r"^(?:waiting|blocked)\s+(\d+)\s+on\s+(.+)$", lower)
        # "done 2: sent it → follow up Sunday" (the colon/dash keeps plain
        # "done 2" and "done <name>" for the handlers below)
        close_m = re.match(r"^done\s+(\d+)\s*[:\-–]\s*(.+)$", lower)
        m = defer_m or push_m or drop_m or note_m or wait_m or close_m
        if m is None:
            return False
        n = int(m.group(1))
        open_items = self.agenda.get_open()
        if n < 1 or n > len(open_items):
            await reply(f"No open item #{n}.")
            return True
        item = open_items[n - 1]
        # the user's own casing for reasons and notes
        rest = ""
        if m is drop_m or m is note_m or m is wait_m or m is close_m:
            orig = re.match(m.re.pattern, text.strip(), re.IGNORECASE)
            rest = (orig.group(2) if orig else m.group(2)).strip()
        try:
            if m is defer_m:
                task = self.tasks.defer(item["id"], source="telegram")
                await reply(
                    f'⏭ "{item["text"]}" moved to tomorrow'
                    + (f" (pushed {task.deferrals}×)" if task.deferrals > 1 else "")
                    + "."
                )
            elif m is push_m:
                today = self.tasks.today()
                until = parse_due(m.group(2), today)[0]
                if until is None:
                    await reply(f'Couldn\'t read a day from "{m.group(2)}".')
                    return True
                task = self.tasks.defer(item["id"], until, source="telegram")
                await reply(
                    f'⏭ "{item["text"]}" moved to {describe_due(until, today)}'
                    + (f" (pushed {task.deferrals}×)" if task.deferrals > 1 else "")
                    + "."
                )
            elif m is drop_m:
                if not rest:
                    await reply(f"Why drop it? Send: drop {n} <reason>")
                    return True
                self.tasks.drop(item["id"], rest, source="telegram")
                await reply(f'🗑 "{item["text"]}" dropped: {rest}')
            elif m is close_m:
                outcome, next_step = _split_next_step(rest)
                done, nxt = self.tasks.complete(
                    item["id"], outcome, next_step, source="telegram"
                )
                msg = f'✅ "{item["text"]}" done. {encourage()}'
                if nxt:
                    when = (
                        f" (due {describe_due(date.fromisoformat(nxt.due), self.tasks.today())})"
                        if nxt.due
                        else ""
                    )
                    msg += f'\n➡️ Next: "{nxt.title}"{when}'
                await reply(msg)
            elif m is wait_m:
                task = self.tasks.block(item["id"], rest, source="telegram")
                await reply(
                    f'⏳ "{item["text"]}" is waiting on {rest}. Off the agenda; '
                    f"I'll ask on {date.fromisoformat(task.nudge_after):%a %-d %b}. "
                    "/waiting lists it."
                )
            else:
                if not rest:
                    await reply(f"Send: note {n} <text>")
                    return True
                self.tasks.add_note(item["id"], rest, source="telegram")
                await reply(f'📝 Note added to "{item["text"]}".')
        except TaskError as e:
            await reply(str(e))
        return True

    async def _process_text(
        self, text: str, reply, chat_id: int = 0, extra: dict | None = None
    ) -> None:
        # `extra` rides on the logged entry's record (DB extra column + JSONL
        # line) — today that's a voice note's affect_features from handle_voice.
        text = _UNICODE_JUNK.sub("", text).strip()
        update_chat_id = chat_id
        lower = _normalize(text.lower()).strip(".,!?;: ")
        if self.habit_feature:
            refresh = getattr(self.habit_feature, "refresh_habits_from_habitify", None)
            if refresh is not None:
                await refresh()

        # edit N <text> — update agenda item text
        edit_match = re.match(r"^edit\s+(\d+)\s+(.+)$", lower)
        if edit_match:
            n = int(edit_match.group(1))
            open_items = self.agenda.get_open()
            if n < 1 or n > len(open_items):
                await reply(f"No open item #{n}.")
                return
            actual_id = open_items[n - 1]["id"]
            orig_match = re.match(
                r"^edit\s+\S+\s+(.*?)[\s.,!?;:]*$", text, re.IGNORECASE
            )
            new_text = orig_match.group(1) if orig_match else edit_match.group(2)
            old_text = self.agenda.edit_item(actual_id, new_text)
            self.logs.write("edit", f"item {n}: '{old_text}' → '{new_text}'")
            await reply(f"✏️ Item {n} updated.")
            return

        # repeat <N | part of a task's name> every 3 months / … off
        if await self._try_repeat_command(text, reply):
            return
        # nudge <N | part of a task's name> at bedtime / at 15:00 / off
        if await self._try_at_command(text, reply):
            return
        # not today N / push N to <day> / drop N <reason> / note N <text>
        if await self._try_task_command(text, lower, reply):
            return
        # new project <name> → <action> / next <project>: <action>
        if await self._try_project_command(text, reply):
            return

        # done N / missed N — mark by number
        done_match = re.match(r"^(done|missed)\s+(\d+)$", lower)
        if done_match:
            action, n = done_match.group(1), int(done_match.group(2))
            open_items = self.agenda.get_open()
            if n < 1 or n > len(open_items):
                await reply(f"No open item #{n}.")
                return
            actual_id = open_items[n - 1]["id"]
            self.agenda.mark_status(actual_id, action)
            icon = "✅" if action == "done" else "❌"
            suffix = f" {encourage()}" if action == "done" else ""
            await reply(f"{icon} Item {n} marked {action}.{suffix}")
            return

        # done <name> / missed <name> — mark by fuzzy name match
        name_match = re.match(r"^(done|missed)\s+(.+)$", lower)
        if name_match:
            action, query_text = name_match.group(1), name_match.group(2)
            open_items = self.agenda.get_open()
            if open_items:
                item_texts = [i["text"].lower() for i in open_items]
                matches = difflib.get_close_matches(
                    query_text, item_texts, n=1, cutoff=0.3
                )
                if not matches:
                    # fallback: substring match
                    matches = [
                        t for t in item_texts if query_text in t or t in query_text
                    ]
                if matches:
                    item = open_items[item_texts.index(matches[0])]
                    self.agenda.mark_status(item["id"], action)
                    icon = "✅" if action == "done" else "❌"
                    suffix = f" {encourage()}" if action == "done" else ""
                    await reply(f'{icon} "{item["text"]}" marked {action}.{suffix}')
                    return
            await reply(f'Couldn\'t match "{query_text}" to any open agenda item.')
            return

        # Explicit-only food retraction — deterministic, no LLM. Bare forms always
        # intercept; named/partial forms only intercept on an actual match (see
        # _find_food_entry_to_retract's docstring and the module-level comment above
        # the regexes for why).
        stripped = text.strip()
        partial_m = _RETRACT_PARTIAL_RE.match(stripped)
        if partial_m:
            frac_word = partial_m.group(1).lower()
            eaten_frac = _PARTIAL_FRACTION_WORDS.get(frac_word)
            if eaten_frac is not None:
                item = partial_m.group(2).strip(" .,!?;:")
                entry = self._find_food_entry_to_retract(chat_id, item)
                if entry is not None:
                    await self._apply_food_retraction(reply, entry, 1 - eaten_frac)
                    return
                # No match — don't guess, fall through to normal processing.

        if _RETRACT_BARE_RE.match(stripped):
            entry = self._find_food_entry_to_retract(chat_id, None)
            if entry is None:
                await reply("Nothing to retract.")
            else:
                await self._apply_food_retraction(reply, entry, 1.0)
            return

        named_m = _RETRACT_NAMED_RE.match(stripped)
        if named_m:
            item = named_m.group(1).strip(" .,!?;:")
            entry = self._find_food_entry_to_retract(chat_id, item)
            if entry is not None:
                await self._apply_food_retraction(reply, entry, 1.0)
                return
            # No match — don't guess, fall through to normal processing.

        # event: / new event / add to calendar / etc — create a Google Calendar event
        _event_pattern = re.match(
            r"^(?:new\s+)?(?:calendar\s+)?event[:\s]+(.+)$"
            r"|^add(?:\s+(?:calendar\s+)?event)[:\s]+(.+)$"
            r"|^add\s+to\s+(?:(?:google\s+)?calendar)[:\s]+(.+)$",
            lower,
        )
        if _event_pattern:
            event_text = next(g for g in _event_pattern.groups() if g is not None)
            # use original text with preserved case, same offset as matched group
            event_text = text[lower.index(event_text) :].strip()
            await self._dispatch_calendar_event(event_text, reply)
            return

        # remind: / remind me — create a recurring reminder
        if lower.startswith("remind:") or lower.startswith("remind me"):
            reminder_text = re.sub(
                r"^remind(:|(\s+me\b))\s*", "", text, flags=re.IGNORECASE
            ).strip()
            await self._dispatch_reminder(reminder_text, update_chat_id, reply)
            return

        # backlog: / someday: — add to backlog
        if re.match(r"^(backlog|someday)[:\s]", lower):
            item_text = re.sub(
                r"^(backlog|someday)[:\s]\s*", "", text, flags=re.IGNORECASE
            ).strip()
            if item_text:
                self.backlog.add(item_text)
                await reply(f"📋 Added to backlog: {item_text}")
                return

        # focus: — explicit weekly-focus goal, shapes the daily agenda proposal
        # while active. Conversational phrasing ("this week I want to focus
        # on...") is handled separately by the intent-dispatch step below.
        if re.match(r"^focus[:\s]", lower):
            item_text = re.sub(r"^focus[:\s]\s*", "", text, flags=re.IGNORECASE).strip()
            if item_text:
                self.weekly_goals.add(item_text)
                await reply(f"🎯 This week's focus: {item_text}")
                return

        # shabbat / candle lighting — set quiet mode manually. A raw time
        # ("candle lighting 19:13") is unambiguous and applies immediately; a
        # place to visit for Shabbat ("candle lighting in Tzfat") is geocoded
        # and held for confirmation first (see _propose_location_override).
        if re.match(r"^(shabbat mode|candle lighting|shabbos mode)", lower):
            rest = re.sub(
                r"^(shabbat mode|candle lighting|shabbos mode)[:\s]*",
                "",
                text,
                count=1,
                flags=re.IGNORECASE,
            ).strip()
            t = _parse_time(rest) if rest else None
            if t:
                self.shabbat.save_candle_lighting(t)
                await reply(self.shabbat.candle_confirmation(t))
            elif rest:
                place = re.sub(r"^in\s+", "", rest, flags=re.IGNORECASE).strip()
                await self._propose_location_override(
                    update_chat_id, "shabbat", place, reply
                )
            else:
                self._awaiting_candles[update_chat_id] = True
                await reply("🕯️ What time is candle lighting?")
            return

        # traveling to <place> — general travel override (changes the active
        # timezone app-wide, not just Shabbat sun-time math), also held for
        # confirmation first. "back home" clears it — safe to apply straight
        # away, since reverting to the default is the safe direction.
        travel_match = re.match(
            r"^(?:traveling|travelling) to\s+(.+)$", text, re.IGNORECASE
        )
        if travel_match:
            await self._propose_location_override(
                update_chat_id, "travel", travel_match.group(1).strip(), reply
            )
            return
        if re.match(
            r"^(back home|done traveling|done travelling|stop traveling|stop travelling)$",
            lower,
        ):
            location.clear_travel()
            await reply(f"🏠 Back to {location.DEFAULT_NAME} ({location.DEFAULT_TZ}).")
            return

        # "add X to my agenda" / "X on the agenda" — an explicitly stated destination.
        # Must run before the queue matcher below (whose "add to" prefix would otherwise
        # swallow "add to my agenda") and before LLM classification (which would tag it
        # #task and drop the destination, so it never reached /agenda).
        if _AGENDA_DEST_RE.search(lower) and self.agenda_feature:
            item = _extract_agenda_item(text)
            if item:
                item, needs_clarification = await self._resolve_agenda_item(text, item)
                if needs_clarification:
                    await reply(
                        "Not sure what to add — could you name the specific task? "
                        'e.g. "add finish the deck to my agenda"'
                    )
                    return
                assert item is not None  # guaranteed by _resolve_agenda_item's contract
                items = await self._agenda_items_from_text(item)
                self.agenda_feature.commit_agenda(items, source="user")
                await reply(f"🗓 Added to agenda: {_format_agenda_items(items)}")
                return

        # "For tomorrow's agenda, I need to X, Y, and Z" — agenda-phrase-first,
        # possibly several items in one breath. 'today' commits straight to today's
        # real agenda (same as the block above); a future day queues each item, the
        # same destination the explicit 'queue for <day>: <item>' command below uses
        # — so this is just a differently-phrased, multi-item way into that queue.
        for_day_m = _AGENDA_FOR_DAY_RE.match(text.strip())
        if for_day_m and self.agenda_feature:
            target = _resolve_agenda_for_day(for_day_m.group(1))
            rest = for_day_m.group(2).strip()
            if target and rest:
                items = await self._agenda_items_from_text(rest)
                await self._commit_or_queue_agenda_items(items, target, reply)
                return

        # "add X habit" / "add habit X" / "remove habit X" / "stop tracking X" —
        # natural-language habit list management, the conversational mirror of
        # /addhabit and /managehabits' delete button. Checked before the "add to"
        # queue matcher below since it also starts with an imperative "add".
        if self.habit_feature:
            stripped = text.strip()
            add_m = _ADD_HABIT_PREFIX_RE.match(stripped) or _ADD_HABIT_SUFFIX_RE.match(
                stripped
            )
            if add_m:
                name = add_m.group(1).strip(" .,:;-")
                if name:
                    try:
                        added = await self.habit_feature.add_habit_from_text(name)
                    except HabitifyError as exc:
                        await reply(
                            f"⚠️ Couldn't create it in Habitify ({exc}). Not added "
                            "locally either, so it doesn't end up untracked next "
                            "sync — try again?"
                        )
                        return
                    await reply(
                        f"➕ Added habit: <b>{html.escape(added)}</b>",
                        parse_mode="HTML",
                    )
                    return

            remove_m = (
                _REMOVE_HABIT_PREFIX_RE.match(stripped)
                or _REMOVE_HABIT_SUFFIX_RE.match(stripped)
                or _STOP_TRACKING_HABIT_RE.match(stripped)
            )
            if remove_m:
                name = remove_m.group(1).strip(" .,:;-")
                if name:
                    if getattr(self.habit_feature, "habitify_is_source", False):
                        await reply(
                            "Habitify owns the habit list. Archive or delete it there; "
                            "Personal Ops will update automatically."
                        )
                        return
                    removed = await self.habit_feature.remove_habit_by_text(name)
                    if removed:
                        await reply(
                            f"🗑 Removed habit: <b>{html.escape(removed)}</b>",
                            parse_mode="HTML",
                        )
                    else:
                        await reply(f"No habit matching “{html.escape(name)}”.")
                    return

        # queue for <day> [: | ,] <item> — add to a future agenda (works with voice)
        if re.match(r"^(?:queue|schedule|defer|add to)\b", lower):
            parsed = await parse_queue_entry(text)
            if parsed:
                target = _parse_queue_date(parsed["day"])
                if target:
                    self.agenda.add([parsed["item"]], target, source="user")
                    await reply(
                        f"📅 Queued for {target.strftime('%A %b %d')}: {parsed['item']}"
                    )
                    return
            await reply(
                "Couldn't parse that. Try: 'schedule for Sunday: deploy to VPS'"
            )

        # add: — user adds their own agenda item
        if lower.startswith("add:"):
            item_text = text[4:].strip()
            items = await self._agenda_items_from_text(item_text)
            self.agenda_feature.commit_agenda(items, source="user")
            await reply(f"Added to agenda: {_format_agenda_items(items)}")
            return

        # sleep: 7 / slept 7 hours — log last night's sleep as the `sleep` metric. Only
        # fires when an explicit number is present, so "slept badly" stays a checkin.
        # (_normalize already turned "slept seven hours" → "slept 7 hours".)
        if re.match(r"^(?:sleep|slept)\b[:\s]", lower):
            hours_m = re.search(r"\d+(?:\.\d+)?", lower)
            if hours_m:
                hours = float(hours_m.group(0))
                self.logs.write_metric("sleep", hours, "h")
                await reply(f"😴 Sleep logged: {hours}h")
                return

        # #default <alias> = <values> — explicit registry seed, in case the user
        # wants to skip the auto-promotion round-trip and seed a default directly.
        default_m = _FOOD_DEFAULT_RE.match(text.strip())
        if default_m:
            alias, value_str = default_m.group(1).strip(), default_m.group(2).strip()
            values = _parse_food_default_values(value_str)
            if values is None:
                await reply(
                    "Couldn't parse those values. Use e.g. "
                    "<code>#default protein shake = 130kcal 24p 0f 3c</code>",
                    parse_mode="HTML",
                )
                return
            self.food_registry.set_default(alias, **values)
            await reply(
                f"✅ Saved default for <b>{html.escape(alias)}</b>: "
                f"~{values['kcal']:g} kcal, {values['protein_g']:g}g protein, "
                f"{values['fat_g']:g}g fat, {values['carbs_g']:g}g carbs",
                parse_mode="HTML",
            )
            return

        # metric(s): <key> <value> — structured metric entry. Accepts the plural
        # "metrics:", key/value in either order, and a filler word before the key
        # ("metrics: yesterday's steps 7095"). This was silently dropping plural /
        # possessive entries to #log, losing quantified readings.
        metric_prefix = re.match(
            r"^metrics?\b[,:.\s]+(.+)$", text, re.IGNORECASE | re.DOTALL
        )
        parsed_metric = (
            _parse_metric_body(metric_prefix.group(1)) if metric_prefix else None
        )
        if parsed_metric:
            key, value, unit, raw_val = parsed_metric
            try:
                self.logs.write_metric(key, value, unit)
            except Exception as e:
                # Don't fail silently: the reading is safe in JSONL (recoverable via
                # sync_jsonl_to_db), but tell the user it didn't reach the database.
                await reply(
                    f"⚠️ Metric NOT saved to DB: {key} = {raw_val}\n{e}\n(Kept in the log; run a sync to recover.)"
                )
                return
            await reply(f"📊 Metric logged: {key} = {raw_val}")
            return

        # feedback request — log it and respond with Claude's take
        feedback_m = _FEEDBACK_RE.match(text)
        if feedback_m:
            content = (feedback_m.group(1) or "").strip()
            if not content:
                await reply(
                    "What's on your mind? Send your idea or question after 'feedback:'"
                )
                return
            self.logs.write("feedback", content)
            await reply("💭 Thinking…")
            try:
                response_text = await self.planner.feedback(content)
                msg = await reply(response_text)
                await voice.offer(self.bot, msg)
            except Exception as e:
                await reply(f"Feedback failed: {e}")
            return

        # Free-text location statement ("I'm going to be in Djerba for
        # Shabbos", "I'm in Florida now") that didn't match one of the exact
        # commands above — a best-effort LLM fallback, gated by a cheap regex
        # so most messages never pay for the round-trip. On a hit, held for
        # confirmation exactly like every other location change; on failure or
        # a miss, falls straight through to normal classification below.
        if _LOCATION_HINT_RE.search(lower):
            try:
                parsed = await self.planner.parse_location_override(text)
            except Exception:
                parsed = None
            if parsed and parsed.get("place"):
                await self._propose_location_override(
                    update_chat_id, parsed["kind"], parsed["place"], reply
                )
                return

        # Indirectly-phrased request for one of a small set of known actions
        # ("if you don't have candle lighting time set, please set it" instead
        # of "candle lighting HH:MM") that didn't match any exact command
        # above — same cheap-gate-then-LLM shape as the location check just
        # above. On a hit, dispatches through the same code the explicit
        # command uses; on a miss, falls straight through to classification.
        if await self._try_dispatch_known_intent(text, lower, update_chat_id, reply):
            return

        # Multi-item message: split once into separate entries, then frozen.
        items = await self._split(text)
        if items and await self._log_items(items, reply, extra):
            return

        # standard log entry — match prefix keyword regardless of trailing punctuation/case
        try:
            with latency.stage("classify"):
                tag, content, confidence = await self._classify_entry_with_llm(text)
        except Exception:
            # LLM unavailable or any other failure — fall back to prefix-only so the
            # message is never lost. The user sees the correct (if less rich) tag.
            tag, content = self._classify_entry(text)
            confidence = None

        # Dispatch plugin-owned tags to the plugin that declared them. Each plugin
        # optionally implements handle_classified_text(tag, content, reply) → bool.
        for plugin in self.plugins:
            handler = getattr(plugin, "handle_classified_text", None)
            if handler is None:
                continue
            plugin_tags = [t["tag"] for t in getattr(plugin, "classification_tags", [])]
            if tag in plugin_tags:
                if await handler(tag, content, reply):
                    return

        # Food gets an itemised nutrition estimate the user confirms/adjusts before it's
        # logged. We hold the entry until they tap "Log it" rather than writing immediately.
        if tag == "food":
            parts = parse_composition(content)
            known_items, unmatched_parts, all_exact = _registry_items(
                parts, self.food_registry
            )

            if known_items and all_exact:
                # Every part matched a personal default exactly — skip estimation
                # and confirmation entirely, just log and confirm in one line.
                estimate = {"items": known_items, "total": _estimate_total(known_items)}
                log_content = _food_log_content(content, estimate)
                entry_id = self.logs.write(tag, log_content, extra=extra)
                self._last_food_entry[chat_id] = entry_id
                await reply(
                    f"🍽 Logged (from your defaults): {log_content}",
                    reply_markup=self._entry_keyboard(entry_id, tag, confidence, extra),
                )
                return

            estimate = None
            if unmatched_parts:
                remainder = " + ".join(
                    _part_display_text(p, m) for p, m in unmatched_parts
                )
                llm_estimate = await self._estimate_food_retrying(remainder)
                if llm_estimate:
                    merged = known_items + llm_estimate["items"]
                    estimate = {"items": merged, "total": _estimate_total(merged)}
            elif known_items:
                # Everything matched, but only via a fuzzy/substring hit — skip the
                # LLM call, but still confirm since we're not fully certain.
                estimate = {"items": known_items, "total": _estimate_total(known_items)}
            else:
                estimate = await self._estimate_food_retrying(content)

            if estimate:
                self._awaiting_food[chat_id] = {
                    "raw": content,
                    "estimate": estimate,
                    "adjusting": False,
                    "was_adjusted": False,
                }
                await reply(
                    _format_food_estimate(content, estimate),
                    reply_markup=_food_keyboard(),
                    parse_mode="HTML",
                )
                return
            # No usable estimate even after a retry — fall back to logging the raw
            # description, but say so plainly so it isn't mistaken for a normal log
            # with macros just not shown (this entry won't count toward /macros totals).
            entry_id = self.logs.write(tag, content, extra=extra)
            self._last_food_entry[chat_id] = entry_id
            await reply(
                f"🍽 Logged (no macro estimate — nutrition lookup failed): {content}",
                reply_markup=self._entry_keyboard(entry_id, tag, confidence, extra),
            )
            return

        # For free-text habit logs (e.g. "habit: took a stroll"), resolve which defined
        # habit it satisfies once, at log time, and store the canonical habit name — so the
        # checklist renders by exact match. The habit-specific resolution lives in the habit
        # module; the dispatcher just delegates.
        if tag == "habit":
            try:
                matched = await match_habit(content, self.logs.db)
                if matched:
                    content = matched
            except Exception:
                pass  # fall back to the raw text

        # Route through logs.write() so the entry lands in SQLite (primary) AND the JSONL
        # backup. Writing the file directly here bypassed the DB — the bug that made
        # prefix entries (values, insight, note, …) invisible to /values and other readers.
        if tag == "habit" and self.habit_feature:
            try:
                entry_id = await self.habit_feature.record_habit_completion(
                    content, extra=extra
                )
            except HabitifyError:
                await reply(
                    "⚠️ Habitify couldn't record that completion. Nothing was logged; please try again."
                )
                return
        else:
            # A confident #task with a date phrase ("tomorrow", "on Sunday") is
            # scheduled now; an unsure one waits until the review confirms it as a
            # task (ReclassifyHandlers), so a mislabel doesn't land on the agenda.
            due = None
            if self._is_low_confidence(confidence):
                # Confidence gate: log the best guess now, check it in the
                # evening review batch (ReviewHandlers) instead of a picker tap.
                extra = {
                    **(extra or {}),
                    "review": {"guess": tag, "confidence": round(confidence or 0, 2)},
                }
            if tag == "task" and not self._is_low_confidence(confidence):
                due = self.task_due.due_for(content)
                if due:
                    extra = {**(extra or {}), "due": due.isoformat()}
            with latency.stage("write"):
                entry_id = self.logs.write(tag, content, extra=extra)
            if due:
                await reply(
                    f"Logged #task ✓ — 📅 due {describe_due(due, date.today())}",
                    reply_markup=self._entry_keyboard(entry_id, tag, confidence, extra),
                )
                return

        if tag in ("insight", "hypothesis"):
            await send_sticker(self.bot, chat_id, "idea")

        if tag == "discrete":
            await reply(
                "🔒 Logged.",
                reply_markup=self._entry_keyboard(entry_id, tag, confidence, extra),
            )
        elif tag == "checkin":
            # Mood/energy rows stay on top; the Edit/Reclassify row (or the
            # unsure note) rides along underneath.
            mood_rows = inline_keyboard_rows(_mood_energy_keyboard())
            keyboard = self._entry_keyboard(entry_id, tag, confidence, extra)
            rc_rows = inline_keyboard_rows(keyboard)
            await reply(
                f"Logged #{tag} ✓",
                reply_markup=inline_keyboard_markup(mood_rows + rc_rows),
            )
        elif tag == "injection":
            await reply(
                f"💉 Injection logged: {html.escape(content)}",
                reply_markup=self._entry_keyboard(entry_id, tag, confidence, extra),
            )
        elif tag == "hypothesis":
            await reply(
                "Logged #hypothesis ✓ — setting up the test…",
                reply_markup=self._entry_keyboard(entry_id, tag, confidence, extra),
            )
            try:
                result = await self.planner.evaluate_hypothesis(content)
                metric_keys = [m["key"] for m in result.get("metrics", [])]
                self.hypotheses.add(
                    content,
                    restatement=result.get("restatement", ""),
                    confirm_if=result.get("confirm_if", ""),
                    falsify_if=result.get("falsify_if", ""),
                    metric_keys=metric_keys,
                    follow_up_date=result.get("follow_up_date", ""),
                )
                msg = await reply(_hypothesis_summary(result), parse_mode="HTML")
                await voice.offer(self.bot, msg)
            except Exception as e:
                await reply(f"Hypothesis logged but evaluation failed: {e}")
        else:
            if self._is_low_confidence(confidence):
                await reply(
                    f"Logged #{tag} ✓ (unsure, it's in tonight's review)",
                    reply_markup=self._entry_keyboard(entry_id, tag, confidence, extra),
                )
            else:
                await reply(
                    f"Logged #{tag} ✓",
                    reply_markup=self._entry_keyboard(entry_id, tag, confidence, extra),
                )

    # --- Reclassify keyboard helpers ---

    def _is_low_confidence(self, confidence: float | None) -> bool:
        return (
            self.reclassify is not None
            and confidence is not None
            and confidence < self.reclassify.confidence_threshold
        )

    def _entry_keyboard(
        self,
        entry_id: int | None,
        tag: str,
        confidence: float | None,
        extra: dict | None = None,
    ) -> InlineKeyboardMarkup | None:
        """Per-entry action buttons for a just-logged message: the collapsed
        Edit/Reclassify pair. An unsure tag no longer opens the picker here; it
        waits for the evening review batch (ReviewHandlers). Voice
        notes (extra carries affect_features) also get the optional 1-5
        self-mood-rating row — the ground truth for the local affect proxy.
        Skipped for checkins: the mood/energy row already captures a 1-5
        self-reported mood, so the rating row would be duplicate signal."""
        if self.reclassify is None or entry_id is None:
            return None
        from reclassify_handlers import entry_actions_keyboard, mood_rating_row

        extra_rows = (
            [mood_rating_row(entry_id)]
            if extra and extra.get("affect_features") and tag != "checkin"
            else []
        )
        if routing_row := self._routing_row(entry_id, tag):
            if not getattr(self.agenda_feature, "generation_enabled", True):
                routing_row = [
                    b
                    for b in routing_row
                    if not b.callback_data.startswith("route:agenda:")
                ]
            extra_rows = [routing_row] + extra_rows
        return entry_actions_keyboard(entry_id, extra_rows=extra_rows)

    @staticmethod
    def _routing_row(entry_id: int, tag: str) -> list | None:
        """One-tap destination buttons for actionable tags. A classified #task or
        #backlog used to be a label and nothing more — the entry never reached the
        agenda or the Backlog service unless retyped with an explicit prefix. The
        action stays deterministic: it only happens on the user's tap."""
        if tag == "task":
            return [
                InlineKeyboardButton(
                    "➕ Agenda today", callback_data=f"route:agenda:{entry_id}"
                ),
                InlineKeyboardButton(
                    "🗂 Backlog", callback_data=f"route:backlog:{entry_id}"
                ),
            ]
        if tag == "backlog":
            return [
                InlineKeyboardButton(
                    "🗂 Add to backlog", callback_data=f"route:backlog:{entry_id}"
                )
            ]
        return None

    async def _dispatch_calendar_event(self, event_text: str, reply) -> None:
        """Parse `event_text` and create the calendar event. Shared by the
        explicit event:/add event: trigger and _try_dispatch_known_intent so
        conversational phrasing ("I have a dentist appointment Thursday at 2,
        put it on my calendar") goes through the exact same code as the
        explicit command."""
        await reply("📅 Parsing event…")
        try:
            parsed = await self.planner.parse_event(event_text)
            if not parsed:
                await reply(
                    "Couldn't parse the event. Try: new calendar event: dentist tomorrow at 10am"
                )
                return
            tz = current_tz()
            start_dt = datetime.fromisoformat(
                f"{parsed['date']}T{parsed['start_time']}:00"
            ).replace(tzinfo=tz)
            event = await asyncio.to_thread(
                self.gcal.create_event,
                parsed["summary"],
                start_dt,
                parsed.get("duration_minutes", 60),
                parsed.get("description"),
            )
            link = event.get("htmlLink", "")
            await reply(
                f"✅ Created: <b>{html.escape(parsed['summary'])}</b> on {parsed['date']} at {parsed['start_time']}\n{link}",
            )
        except Exception as e:
            await reply(f"Failed to create event: {e}")

    async def _dispatch_reminder(
        self, reminder_text: str, update_chat_id, reply
    ) -> None:
        """Parse `reminder_text` and create the reminder, or ask for a missing
        time. Shared by the explicit remind:/remind me trigger and
        _try_dispatch_known_intent so conversational phrasing ("don't let me
        forget to call the dentist tomorrow") goes through the exact same code
        as the explicit command."""
        await reply("⏰ Parsing reminder…")
        try:
            parsed = await self.planner.parse_reminder(reminder_text)
            if not parsed:
                await reply(
                    "Couldn't parse the reminder. Try: remind: eat lunch at 13:00 or remind: drink water every 60 minutes"
                )
                return
            from datetime import date as _date

            extra = {k: v for k, v in parsed.items() if k not in ("text", "type")}
            if parsed["type"] == "once" and "date" not in extra:
                extra["date"] = _date.today().isoformat()
            if parsed["type"] == "weekly" and "day_of_week" in parsed:
                day_map = {
                    "monday": 0,
                    "tuesday": 1,
                    "wednesday": 2,
                    "thursday": 3,
                    "friday": 4,
                    "saturday": 5,
                    "sunday": 6,
                }
                extra["day"] = day_map.get(parsed["day_of_week"].lower(), 4)
            if parsed["type"] in ("once", "daily", "weekly") and "time" not in extra:
                # ask for the time rather than defaulting
                self._awaiting_time[update_chat_id] = {
                    "text": parsed["text"],
                    "type": parsed["type"],
                    **extra,
                }
                d = extra.get("date", _date.today().isoformat())
                when = "today" if d == _date.today().isoformat() else d
                await reply(f"What time on {when} should I remind you?")
                return
            entry = self.reminders.add(
                text=parsed["text"], reminder_type=parsed["type"], **extra
            )
            if entry["type"] == "once":
                d = entry.get("date", _date.today().isoformat())
                when = "today" if d == _date.today().isoformat() else d
                await reply(
                    f'⏰ Reminder set: "{entry["text"]}" on {when} at {entry["time"]}'
                )
            elif entry["type"] == "daily":
                await reply(
                    f'⏰ Reminder set: "{entry["text"]}" every day at {entry["time"]}'
                )
            elif entry["type"] == "weekly":
                days = [
                    "Monday",
                    "Tuesday",
                    "Wednesday",
                    "Thursday",
                    "Friday",
                    "Saturday",
                    "Sunday",
                ]
                day_name = days[entry.get("day", 4)]
                await reply(
                    f'⏰ Reminder set: "{entry["text"]}" every {day_name} at {entry["time"]}'
                )
            else:
                ws = entry.get("window_start", "08:00")
                we = entry.get("window_end", "22:00")
                await reply(
                    f'⏰ Reminder set: "{entry["text"]}" every {entry["interval_minutes"]} min ({ws}–{we})'
                )
        except Exception as e:
            await reply(f"Failed to set reminder: {e}")

    async def _dispatch_candle_lighting(self, update_chat_id, reply) -> None:
        """Check whether today's candle lighting is already set, and if not,
        kick off the exact same prompt the explicit "candle lighting" command
        uses when given no time. Indirect phrasing ("if you don't have candle
        lighting time set, please set it") essentially never carries an
        explicit time itself, so — unlike the explicit-command 3-way branch
        (time / place / neither) — this only ever needs the "neither" case,
        plus the already-set check the literal conditional asks for."""
        if self.shabbat.has_manual_candle_lighting():
            t = self.shabbat.load_candle_lighting().strftime("%H:%M")
            await reply(f"🕯️ Candle lighting is already set for {t} today.")
            return
        self._awaiting_candles[update_chat_id] = True
        await reply("🕯️ What time is candle lighting?")

    async def _dispatch_weekly_focus(self, text: str, reply) -> None:
        """Extract the goal from a conversational weekly-focus statement and
        store it. Asks for clarification rather than guessing if
        parse_weekly_focus can't identify a concrete goal — same honest-failure
        shape as _resolve_agenda_item."""
        try:
            parsed = await self.planner.parse_weekly_focus(text)
        except Exception:
            parsed = None
        goal = None
        if parsed and not parsed.get("clarification_needed") and parsed.get("goal"):
            goal = parsed["goal"]
        if goal is None:
            await reply("Not sure what to focus on — could you name the specific goal?")
            return
        self.weekly_goals.add(goal)
        await reply(f"🎯 This week's focus: {goal}")

    async def _commit_or_queue_agenda_items(
        self, items: list[str], target: date, reply
    ) -> None:
        """Land `items` on `target`'s agenda: each becomes a #task due that day
        (or moves an open task with the same text there). Today's show up in
        /agenda at once; later ones in that morning's 'Due today'."""
        if target == date.today():
            self.agenda_feature.commit_agenda(items, source="user")
            await reply(f"🗓 Added to today's agenda: {_format_agenda_items(items)}")
        else:
            self.agenda.add(items, target, source="user")
            await reply(
                f"📅 Queued for {target.strftime('%A %b %d')}: "
                f"{_format_agenda_items(items)}"
            )

    async def _dispatch_agenda_add(self, text: str, reply) -> None:
        """Extract the day + item(s) from a conversationally-phrased agenda
        request and land them, same honest-failure shape as _resolve_agenda_item
        and _dispatch_weekly_focus: ask rather than guess when nothing concrete
        comes back."""
        try:
            parsed = await self.planner.parse_agenda_for_day(text)
        except Exception:
            parsed = None
        if not parsed or not parsed.get("items"):
            await reply("Not sure what to add — could you name the specific task(s)?")
            return
        target = _resolve_agenda_for_day(parsed.get("day") or "today")
        if target is None:
            target = date.today()
        await self._commit_or_queue_agenda_items(parsed["items"], target, reply)

    async def _try_dispatch_known_intent(
        self, text: str, lower: str, update_chat_id, reply
    ) -> bool:
        """Last rules-first step before falling through to tag classification:
        for a message that matched none of the exact commands above but
        mentions a keyword from _INTENT_ACTION_KEYWORDS, ask the LLM whether
        it's indirectly asking for one of a small set of already-supported
        actions (see the intent-dispatch plan) and dispatch to the same code
        the explicit command would have used. Returns True if it dispatched
        (caller should return immediately), False to fall through as normal.
        """
        if not _intent_gate_matches(lower):
            return False
        try:
            action = await self.planner.detect_action_intent(text)
        except Exception:
            action = None
        if action is None:
            return False
        if action == "candle_lighting":
            await self._dispatch_candle_lighting(update_chat_id, reply)
        elif action == "reminder":
            await self._dispatch_reminder(text, update_chat_id, reply)
        elif action == "calendar_event":
            await self._dispatch_calendar_event(text, reply)
        elif action == "weekly_focus":
            await self._dispatch_weekly_focus(text, reply)
        elif action == "agenda_add" and self.agenda_feature:
            await self._dispatch_agenda_add(text, reply)
        else:
            return False
        if getattr(self, "logs", None) is not None:
            try:
                self.logs.log_label_event(
                    0,
                    "dispatched",
                    text,
                    action,
                    source="auto_intent",
                    call_site="intent_router",
                )
            except Exception:
                logging.getLogger(__name__).exception(
                    "Failed to log intent_router dispatch event"
                )
        return True

    async def _resolve_agenda_item(
        self, text: str, item: str
    ) -> tuple[str | None, bool]:
        """Resolve the regex-extracted `item`, escalating to the LLM when
        `_agenda_extraction_is_suspect` flags it. Returns `(resolved_item, False)` on
        success, or `(None, True)` when neither the regex nor the LLM can name a
        concrete task and the user should be asked instead.

        Every escalation is logged to label_events (call_site='agenda_extraction')
        via the same append-only corrections table the tag classifier's retrain
        loop uses — the accumulating labeled data a future few-shot/DSPy pass over
        this call site would train against."""
        if not _agenda_extraction_is_suspect(text, item):
            return item, False
        try:
            parsed = await self.planner.parse_agenda_item(text)
        except Exception:
            parsed = None
        resolved = None
        if parsed and not parsed.get("clarification_needed") and parsed.get("item"):
            resolved = parsed["item"]
        if getattr(self, "logs", None) is not None:
            try:
                self.logs.log_label_event(
                    0,
                    "reclassify" if resolved else "unresolved",
                    item,
                    resolved or "",
                    source="auto_escalation",
                    call_site="agenda_extraction",
                )
            except Exception:
                logging.getLogger(__name__).exception(
                    "Failed to log agenda_extraction correction event"
                )
        if resolved is None:
            return None, True
        return resolved, False

    async def _agenda_items_from_text(self, text: str) -> list[str]:
        """Split `text` into distinct agenda items when it plausibly names more
        than one ("apply to 2 jobs and clean the room" -> two items instead of
        both landing in a single item). Skips the LLM round-trip entirely for
        the common case where there's no and/comma/semicolon at all."""
        if not _MULTI_ITEM_HINT_RE.search(text):
            return [text]
        try:
            return await self.planner.split_task_items(text)
        except Exception:
            return [text]

    async def handle_route_callback(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """route:<agenda|backlog>:<entry_id> — send a logged entry to its destination,
        then lock the routing row in place (the Edit/Reclassify row stays live)."""
        # Registered as a CallbackQueryHandler — update.callback_query is
        # always present for a callback-query update.
        assert update.callback_query is not None
        query = update.callback_query
        await safe_answer(query)
        if query.from_user.id != self.allowed_user:
            return
        if not isinstance(query.message, Message):
            return  # button on a message Telegram can no longer give us (deleted/expired)
        assert query.data is not None  # every button we create sets callback_data
        _, dest, entry_id = query.data.split(":")
        entry = self.logs.db.entry_by_id(int(entry_id))
        if entry is None:
            await query.edit_message_reply_markup(reply_markup=None)
            return
        if dest == "agenda" and self.agenda_feature:
            items = await self._agenda_items_from_text(entry["content"])
            self.agenda_feature.commit_agenda(items, source="user")
            label = "Added to today's agenda"
        else:
            self.backlog.add(entry["content"])
            label = "Added to backlog"
        rows = []
        for row in inline_keyboard_rows(query.message.reply_markup):
            if any((btn.callback_data or "").startswith("route:") for btn in row):
                rows.append([InlineKeyboardButton(f"✅ {label}", callback_data="noop")])
            else:
                rows.append(list(row))
        await query.edit_message_reply_markup(reply_markup=inline_keyboard_markup(rows))

    # --- Location override (Shabbat-only or general travel) ---
    #
    # Every location change — whether typed as an exact command ("traveling to
    # X", "candle lighting in X") or guessed from free text by the LLM fallback
    # — goes through the same resolve-then-confirm flow. Nothing is ever
    # applied on a guess alone: resolve() only geocodes (no side effects), and
    # apply happens solely from handle_location_callback, after the user taps
    # Confirm. This is deliberate — a wrong guess here doesn't just log a bad
    # entry, it can silently shift quiet hours and reminder times for days.

    async def _propose_location_override(
        self, chat_id: int, kind: str, place: str, reply
    ) -> None:
        """Resolve place and, if found, hold it as a pending confirmation and ask
        the user to approve it. Never applies anything itself."""
        resolved = await asyncio.to_thread(location.resolve, place)
        if not resolved:
            await reply(f'Couldn\'t find "{place}" — try a different name.')
            return
        self._pending_location[chat_id] = {"kind": kind, "resolved": resolved}
        keyboard = inline_keyboard_markup(
            [
                [
                    InlineKeyboardButton("✅ Confirm", callback_data="loc:confirm"),
                    InlineKeyboardButton("❌ Cancel", callback_data="loc:cancel"),
                ]
            ]
        )
        name = html.escape(resolved.name)
        if kind == "shabbat":
            text = f"📍 Set Shabbat candle-lighting location to <b>{name}</b>?"
        else:
            text = f"🌍 Set your location to <b>{name}</b> ({resolved.timezone})?"
        await reply(text, parse_mode="HTML", reply_markup=keyboard)

    async def handle_location_callback(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """loc:confirm / loc:cancel — apply or discard a pending location change
        proposed by _propose_location_override."""
        # Registered as a CallbackQueryHandler — update.callback_query is
        # always present for a callback-query update.
        assert update.callback_query is not None
        query = update.callback_query
        await safe_answer(query)
        if query.from_user.id != self.allowed_user:
            return
        if not isinstance(query.message, Message):
            return  # button on a message Telegram can no longer give us (deleted/expired)
        chat_id = query.message.chat_id
        assert query.data is not None  # every button we create sets callback_data
        action = query.data.split(":", 1)[1]
        pending = self._pending_location.pop(chat_id, None)
        if not pending:
            await query.edit_message_text("⚠️ No pending location change.")
            return
        if action == "cancel":
            await query.edit_message_text("Cancelled — no change made.")
            return
        kind, resolved = pending["kind"], pending["resolved"]
        if kind == "shabbat":
            self.shabbat.apply_location_override(resolved)
            computed = self.shabbat.load_candle_lighting()
            msg = self.shabbat.candle_confirmation(computed.strftime("%H:%M"))
        else:
            location.apply(resolved)
            msg = f"🌍 Location set to {resolved.name} ({resolved.timezone})."
        await query.edit_message_text(msg)
