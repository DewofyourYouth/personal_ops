import json
import re
from datetime import date, datetime, timedelta
from pathlib import Path

import anthropic
from baseline_tracker import Baseline
from context import Context
from insights import KINDS as INSIGHT_KINDS
from insights import Insights
from location import current_tz
from logs import Logs
from weekly_goals import WeeklyGoals
from weight import Weight


def _day_type_for(d: date) -> str:
    day = d.weekday()
    if day in (0, 2, 4):
        return "Haki development day (Mon/Wed/Fri)"
    elif day in (1, 3):
        return "Job search day (Tue/Thu)"
    elif day == 6:
        return "Sunday (marketability / independent income day)"
    else:  # Saturday
        return "Shabbat"


def day_type() -> str:
    return _day_type_for(date.today())


_SQL_WRITE_KEYWORDS = re.compile(
    r"\b(insert|update|delete|drop|alter|attach|detach|pragma|create|replace|vacuum|reindex)\b",
    re.IGNORECASE,
)


def _is_safe_select(sql: str) -> bool:
    """True if `sql` is a single, read-only SELECT.

    The guard between an LLM-generated query and the real database: rejects
    multi-statement strings (so a stacked '; DROP TABLE ...' can't ride along) and
    anything carrying a write/DDL keyword. Deliberately conservative — the model can
    always ask a differently-shaped SELECT instead.
    """
    s = sql.strip().rstrip(";").strip()
    if not s or ";" in s:
        return False
    if not re.match(r"(?is)^select\b", s):
        return False
    return not _SQL_WRITE_KEYWORDS.search(s)


# Shared across every LLM call that has to reason about what's already measurable.
# The obvious columns (entries.content/tag, metrics.key's common values) undersell
# what's actually tracked — without this note, a call has no way to discover the
# real taxonomy and will confidently invent a redundant new tracking mechanism for
# something that already exists automatically. This independently bit both
# feedback()'s query planning and evaluate_hypothesis's test setup before each
# carried this note — kept as one shared fact so it can't drift out of sync again.
_HIDDEN_DATA_NOTE = (
    "`entries.extra` and `metrics.key` hold more than the obvious columns "
    "suggest — don't assume you already know the full taxonomy. `extra` is a "
    "JSON blob carrying tag-specific structured data (e.g. a voice note's "
    'entry carries {"affect_features": {speech_rate, pause_ms, pitch_var, '
    "energy, ...}} — prosody extracted from the audio automatically, no manual "
    "logging involved). `metrics.key` is not limited to mood/energy/sleep/"
    "steps/weight — e.g. 'self_mood_rating' is a separate ground-truth tap "
    "already collected right after voice notes, specifically to compare "
    "against that automatic affect data."
)


# Pre-built analyses the feedback/hypothesis query planner can request instead of
# writing raw SQL for them. Some things a question might need — a correlation, a
# nearest-timestamp pairing — aren't expressible as a single SELECT and asking an
# LLM to eyeball a wall of joined rows and estimate a correlation itself is not
# reliable; this is exactly the "deterministic core" the rest of this file keeps
# to. One entry today (the voice-affect proxy mine_logs.py's /mine affect already
# computes); add more here as the same gap shows up for other data shapes.
_FEEDBACK_REPORTS: dict[str, str] = {
    "voice_affect_correlation": (
        "Correlates each voice note's auto-extracted prosody (speech rate, pause "
        "length/count, pitch variance, energy) against the nearest "
        "self_mood_rating tap within 30 minutes, reporting r and n per feature. "
        "Use this for any question about whether voice/speech characteristics "
        "relate to mood or energy — never estimate a correlation yourself from "
        "raw joined rows."
    ),
}


def _run_feedback_report(db_path: str, name: str) -> str:
    """Run one named report. Caught by the caller — a report blowing up (e.g. no
    pairs yet) must degrade to less context, same as a failed SQL query."""
    import mine_logs

    if name == "voice_affect_correlation":
        return mine_logs.affect_report_for(db_path)
    return ""


class Planner:
    def __init__(self, model: str, logs: Logs, context: Context | None = None):
        self.model = model
        self.logs = logs
        self.context = context or Context()
        self.baseline = Baseline(logs.log_dir)
        self.insights = Insights(logs.log_dir)
        self.weight = Weight(logs.db)
        self.weekly_goals = WeeklyGoals(logs.log_dir)

    def _context_block(self) -> str:
        """The `## User context` system block: context files, the Habitify
        schedule rendered from the synchronized DB projection (no habits.md),
        and this week's active focus goals (distinct from the static
        long-term goals.md — see ops/context/agenda-rules.md for how heavily
        these should weigh in a proposal)."""
        from habit_tracker import format_habits_for_prompt

        ctx = self.context.load_all()
        habits = format_habits_for_prompt(self.logs.db)
        weekly_focus = self.weekly_goals.format_for_prompt()
        block = f"## User context\n\n{ctx}"
        if habits:
            block += f"\n\n{habits}"
        if weekly_focus:
            block += f"\n\n{weekly_focus}"
        return block

    async def propose(
        self, calendar_events: str = "", existing_summary: str = ""
    ) -> list[str]:
        client = anthropic.AsyncAnthropic(max_retries=4)
        history = self._completion_history()

        user_content = f"Today is a {day_type()}.\n\n"
        if calendar_events:
            user_content += f"Today's calendar:\n{calendar_events}\n\n"
        if existing_summary:
            user_content += f"Today's agenda so far:\n{existing_summary}\n\n"
        if history:
            user_content += f"{history}\n\n"
        user_content += f"Recent log entries:\n{self.logs.read_recent(days=3)}\n\nPropose today's agenda."

        response = await client.messages.create(
            model=self.model,
            max_tokens=512,
            system=[
                {
                    "type": "text",
                    "text": (
                        "You are a personal ops assistant. "
                        "Propose a focused, realistic agenda for today based on the user's goals, constraints, calendar, and recent activity. "
                        "Follow the rules in agenda-rules.md exactly. "
                        "Return a plain numbered list (e.g. '1. Do X'). Nothing else."
                    ),
                    "cache_control": {"type": "ephemeral"},
                },
                {
                    "type": "text",
                    "text": self._context_block(),
                    "cache_control": {"type": "ephemeral"},
                },
            ],
            messages=[{"role": "user", "content": user_content}],
        )

        raw = response.content[0].text.strip()
        return [
            re.sub(r"^\d+\.\s*", "", line.strip())
            for line in raw.splitlines()
            if re.match(r"^\d+\.", line.strip())
        ]

    async def dedupe(self, existing: list[str], proposed: list[str]) -> list[str]:
        """Collapse semantically-duplicate agenda items in `proposed`.

        Returns the proposed list with (a) internal duplicates merged to one line and
        (b) any item that just restates an `existing` open agenda item dropped — those
        are already on the agenda. This is the fuzzy "is this the same task?" judgment
        the exact-match guard in Agenda can't make (e.g. "3 p.m. set call Rev Galai" vs
        "Complete the 3 p.m. call with Rev Galai"). Pure dedup: it never adds tasks and
        keeps the clearest surviving phrasing verbatim. On any error it falls back to the
        proposed list unchanged — dedup is a convenience, never a gate on planning.
        """
        if not proposed:
            return []
        client = anthropic.AsyncAnthropic(max_retries=2)
        existing_block = "\n".join(f"- {t}" for t in existing) or "(none)"
        proposed_block = "\n".join(f"{i + 1}. {t}" for i, t in enumerate(proposed))
        try:
            response = await client.messages.create(
                model=self.model,
                max_tokens=512,
                system=[
                    {
                        "type": "text",
                        "text": (
                            "You deduplicate a proposed to-do list. Two items are duplicates "
                            "if they describe the SAME concrete task, even if worded "
                            "differently or at different specificity. Return the proposed items "
                            "to KEEP, as a plain numbered list, with: duplicate clusters "
                            "collapsed to a single item (keep the clearest existing wording "
                            "verbatim — do not invent new wording), and any proposed item that "
                            "duplicates one already on the agenda omitted entirely. Never add, "
                            "split, or reword tasks. Output only the numbered list, nothing else."
                        ),
                    }
                ],
                messages=[
                    {
                        "role": "user",
                        "content": (
                            f"Already on today's agenda:\n{existing_block}\n\n"
                            f"Proposed items:\n{proposed_block}\n\n"
                            "Return the deduplicated proposed items to keep."
                        ),
                    }
                ],
            )
            raw = response.content[0].text.strip()
            deduped = [
                re.sub(r"^\d+\.\s*", "", line.strip())
                for line in raw.splitlines()
                if re.match(r"^\d+\.", line.strip())
            ]
            return deduped if deduped else proposed
        except Exception:
            return proposed  # never block the proposal on a dedup hiccup

    async def classify_backlog_domains(
        self, texts: list[str], existing: list[str]
    ) -> list[str]:
        """Assign a short domain label to each backlog item, in order.

        `existing` are domains already in use — reuse one verbatim when it fits, rather than
        coining a near-duplicate ("Writing" vs "writing"). Returns one label per input text
        (same length/order); falls back to "General" per item on any error.
        """
        if not texts:
            return []
        client = anthropic.AsyncAnthropic(max_retries=2)
        numbered = "\n".join(f"{i + 1}. {t}" for i, t in enumerate(texts))
        existing_block = ", ".join(existing) if existing else "(none yet)"
        try:
            response = await client.messages.create(
                model=self.model,
                max_tokens=600,
                tools=[
                    {
                        "name": "classify",
                        "description": "Assign a short domain/category to each backlog item.",
                        "input_schema": {
                            "type": "object",
                            "properties": {
                                "domains": {
                                    "type": "array",
                                    "items": {"type": "string"},
                                    "description": "One short domain label per item, in the same order. 1-3 words each.",
                                }
                            },
                            "required": ["domains"],
                        },
                    }
                ],
                tool_choice={"type": "tool", "name": "classify"},
                system=(
                    "Group personal backlog items by life domain (e.g. Tour guiding, Writing, "
                    "Daily Derja, Marketing, Torah, Health, Family, Dev). Give each item ONE "
                    "short label. Reuse an existing label verbatim whenever it fits; only coin "
                    "a new one when none apply. Keep the total number of distinct domains small."
                ),
                messages=[
                    {
                        "role": "user",
                        "content": f"Existing domains: {existing_block}\n\nItems:\n{numbered}\n\nLabel each item.",
                    }
                ],
            )
            for block in response.content:
                if block.type == "tool_use":
                    domains = block.input.get("domains", [])
                    # Pad/truncate to exactly len(texts) so the caller can zip safely.
                    domains = [(d or "General").strip() for d in domains]
                    if len(domains) < len(texts):
                        domains += ["General"] * (len(texts) - len(domains))
                    return domains[: len(texts)]
        except Exception:
            pass
        return ["General"] * len(texts)

    async def extract_actions(self, text: str, source: str = "document") -> dict:
        """Pull action items out of an uploaded document's text.

        Returns {"tasks": [...], "insights": [...]}: concrete to-dos and notable
        findings worth remembering. Selective — only real, specific items. Returns empty
        lists on any error so the caller can report 'nothing actionable' rather than fail.
        """
        client = anthropic.AsyncAnthropic(max_retries=2)
        try:
            response = await client.messages.create(
                model=self.model,
                max_tokens=900,
                tools=[
                    {
                        "name": "extract_actions",
                        "description": "Extract concrete action items and insights from a document.",
                        "input_schema": {
                            "type": "object",
                            "properties": {
                                "tasks": {
                                    "type": "array",
                                    "items": {"type": "string"},
                                    "description": "Concrete, actionable to-dos the document implies for the user. Short imperative phrases. Empty if none.",
                                },
                                "insights": {
                                    "type": "array",
                                    "items": {"type": "string"},
                                    "description": "Findings/recommendations worth remembering that are NOT tasks. Empty if none.",
                                },
                            },
                            "required": ["tasks", "insights"],
                        },
                    }
                ],
                tool_choice={"type": "tool", "name": "extract_actions"},
                system=(
                    "You extract action items from a document the user wants their personal-ops "
                    "bot to act on. Separate concrete tasks (things to do) from insights (things "
                    "worth remembering). Be highly selective: return only the highest-signal, "
                    "near-term, concretely-actionable tasks — at most ~8. Skip vague aspirations, "
                    "far-future/dated items (e.g. 'in 2028', 'at launch'), and anything that just "
                    "restates a long-term goal. Fold related steps into one. Keep each to one short line."
                ),
                messages=[
                    {
                        "role": "user",
                        "content": f"Document ({source}):\n\n{text[:16000]}\n\nExtract tasks and insights.",
                    }
                ],
            )
            for block in response.content:
                if block.type == "tool_use":
                    return {
                        "tasks": [t for t in block.input.get("tasks", []) if t.strip()],
                        "insights": [
                            i for i in block.input.get("insights", []) if i.strip()
                        ],
                    }
        except Exception:
            pass
        return {"tasks": [], "insights": []}

    async def split_task_items(self, text: str) -> list[str]:
        """Split a task/agenda note into its distinct, separately-completable
        items (e.g. "apply to 2 jobs and clean the room" -> two items). A single
        task that just happens to contain "and" (e.g. "clean and organize the
        closet") comes back as one item unchanged — only the LLM can tell the
        difference reliably, so this is never done with a regex split.
        """
        client = anthropic.AsyncAnthropic(max_retries=2)
        try:
            response = await client.messages.create(
                model="claude-haiku-4-5-20251001",
                max_tokens=256,
                tools=[
                    {
                        "name": "split_items",
                        "description": "Split a task note into its distinct, separately-completable action items.",
                        "input_schema": {
                            "type": "object",
                            "properties": {
                                "items": {
                                    "type": "array",
                                    "items": {"type": "string"},
                                    "description": (
                                        "Each distinct task as its own phrase, preserving the "
                                        "original wording/details. If the note is really just "
                                        "one task (even if it contains 'and'), return a "
                                        "single-element array with the note unchanged."
                                    ),
                                }
                            },
                            "required": ["items"],
                        },
                    }
                ],
                tool_choice={"type": "tool", "name": "split_items"},
                messages=[
                    {
                        "role": "user",
                        "content": f"Split this into its distinct action items:\n\n{text}",
                    }
                ],
            )
        except Exception:
            return [text]
        for block in response.content:
            if block.type == "tool_use":
                items = [i for i in block.input.get("items", []) if i.strip()]
                if items:
                    return items
        return [text]

    async def digest(self, days: int = 7) -> str:
        client = anthropic.AsyncAnthropic(max_retries=4)
        history = self._completion_history(days=days)
        metrics_text = self.logs.format_metrics_for_prompt(days=days)

        stats_text = self.logs.format_stats_for_prompt(days=days)

        earliest = self.logs.earliest_log_date()
        earliest_habit = self.logs.earliest_habit_date()
        if earliest:
            days_of_data = (date.today() - earliest).days + 1
            user_content = (
                f"Review the last {days} days.\n"
                f"Note: the bot has only been running since {earliest} ({days_of_data} day{'s' if days_of_data != 1 else ''} of data). "
                f"There is no data before that date — absence of logs before {earliest} is not a behavioral pattern, "
                f"it simply means the system did not exist yet. Do not comment on or penalize low coverage for the full {days}-day window.\n"
            )
        else:
            user_content = f"Review the last {days} days.\n"
        habit_days = (date.today() - earliest_habit).days + 1 if earliest_habit else 0
        # Only while tracking is younger than the review window — once it's months
        # old, "low counts are expected" just licenses ignoring a real drop-off.
        if earliest_habit and habit_days <= days:
            user_content += (
                f"Note: habit tracking started {earliest_habit} ({habit_days} day{'s' if habit_days != 1 else ''} ago). "
                f"Low habit log counts are expected — do not flag them as a pattern.\n"
            )
        user_content += "\n"
        if stats_text:
            user_content += f"{stats_text}\n\n"
        if history:
            user_content += f"{history}\n\n"
        if metrics_text:
            user_content += f"{metrics_text}\n\n"
        food_text = self.logs.format_food_for_prompt(days=days)
        if food_text:
            user_content += f"{food_text}\n\n"
        tod_text = self.logs.format_time_of_day_for_prompt(days=max(days, 14))
        if tod_text:
            user_content += f"{tod_text}\n\n"
        baseline_text = self.baseline.format_for_prompt()
        if baseline_text:
            user_content += f"{baseline_text}\n\n"
        ledger_text = self.insights.format_for_prompt()
        if ledger_text:
            user_content += f"{ledger_text}\n\n"
        weight_synopsis = await self.weight_synopsis_cached()
        if weight_synopsis:
            user_content += f"Weight progress: {weight_synopsis}\n\n"
        from habit_tracker import struggling_habits

        strugglers = struggling_habits(self.logs)
        if strugglers:
            lines = [
                f"- {s['name']}: {s['done']}/{s['of']} recent due days"
                f"{' (cue: ' + s['cue'] + ')' if s['cue'] else ''}"
                for s in strugglers
            ]
            user_content += (
                "Struggling habits (low recent completion):\n"
                + "\n".join(lines)
                + "\n\n"
            )
        try:
            cutoff = (date.today() - timedelta(days=days)).isoformat()
            note_rows = self.logs.db.query(
                "SELECT date, habit, note FROM habit_notes WHERE date >= ? ORDER BY id",
                (cutoff,),
            )
            if note_rows:
                notes = "\n".join(
                    f"- {r['date']} {r['habit']}: {r['note']}" for r in note_rows
                )
                user_content += f"Habit notes (this week):\n{notes}\n\n"
        except Exception:
            pass  # habit_notes table may not exist in minimal/test setups
        daily_summaries = self._read_daily_digests(days=days)
        if daily_summaries:
            user_content += f"Daily summaries (this week):\n{daily_summaries}"
        else:
            user_content += f"Log entries:\n{self.logs.read_recent(days=days)}"

        response = await client.messages.create(
            model=self.model,
            max_tokens=700,
            system=[
                {
                    "type": "text",
                    "text": (
                        "You are a personal ops assistant doing a periodic review. "
                        "Follow the review rules, tone, and structure defined in the user context (review-rules.md and bot-personality.md). "
                        "Analyze the user's recent logs and agenda completion data. "
                        "Return a digest in exactly this format — no extra text:\n\n"
                        "✅ Wins: (2-3 bullet points of things going well or completed)\n"
                        "⚠️ Patterns to watch: (2-3 recurring issues, missed items, or friction points — classify the cause, don't just list them)\n"
                        "💡 Insight: (1 sentence — the most useful non-obvious observation)\n"
                        "🔧 Suggested adjustment: (1 concrete change — the smallest correction, not a grand reset)\n\n"
                        "Be specific and direct. Reference actual log content. No generic advice. No shame. No hype.\n\n"
                        "Important caveats:\n"
                        "- If coverage is fewer than 5 days, say so and treat all patterns as tentative. Do not state patterns as established facts.\n"
                        "- If a log entry explicitly states what happened (e.g. 'We learned Yoma every day this week'), treat that as authoritative — it overrides inferences from agenda completion data.\n"
                        "- Early log entries may contain bot-test noise (short fragments, repeated command words). Do not read these as real activity signals.\n"
                        "- A missed agenda item caused by an external constraint (e.g. chavrusa canceled, appointment ran over) is not a behavioral pattern. Classify it correctly.\n"
                        "- Log entries tagged #friction are things that went badly, blocked the user, or created drag — including explicit user-flagged prompt failures where the bot proposed or did something it shouldn't have. Surface these in the digest; for bot failures, suggest which context file (agenda-rules.md, review-rules.md, etc.) should be updated to prevent recurrence.\n"
                        "- Habits (listed in the Habits section of the user context) are NOT tracked via the agenda. Do not infer whether habits were completed or missed from agenda data. If a habit appears in the agenda history, ignore its completion status — it proves nothing about whether the habit was actually done.\n"
                        "- Habit completion IS tracked via explicit `habit:` log entries. The stats include a Habit log table showing which habits were logged and on how many days. Use this as the authoritative source for habit adherence. Absence from the habit log on a given day means the habit was not logged — not necessarily that it wasn't done.\n"
                        "- Shabbat (Saturday) is intentionally offline — habits are never tracked on Shabbat. The maximum possible habit logging frequency is 6 days per week, not 7. Never flag Shabbat as a missed day or treat a 6/6 week as anything other than perfect.\n"
                        "- Step counts on Friday and Saturday are structurally low due to Shabbat — do not use raw step averages. The metrics include a pre-computed average excluding Fri/Sat; use that figure when referencing step activity.\n"
                        "- Days with a skip entry (visible in the stats as '⚠️ skip: <reason>') had an external constraint that made certain habits impossible or irrelevant. Use the reason to infer which habits are excused and remove those days from the denominator for affected habits — they are not misses.\n"
                        "- The historical baseline includes weekly average Mood (1-5) and Energy (1-3). Use these for longitudinal context: if mood or energy is trending down (or up) across multiple weeks/months, that is a real, citable pattern — surface it. A single low week is not a trend; a multi-week drift is. Do not diagnose causes you can't see — state the trend and connect it to logged events only when the link is explicit.\n"
                        "- If a 'Mood/energy by time of day' breakdown is provided, use it to surface diurnal patterns the user explicitly wants to understand — e.g. whether mornings, afternoons, or evenings run reliably lower or higher. Only call a time-of-day difference real if the gap is meaningful and the n is not tiny. Where the logs show a recurring event around a low-mood window (e.g. Friday Shabbat-prep stress, a flaky chavrusa, a bad night's sleep), name the likely trigger — but only when the log makes the link explicit, never as invented psychology.\n"
                        "- If 'Struggling habits' are listed, the Suggested adjustment may target the worst one with ONE small, concrete fix in the Atomic Habits spirit — shrink it to a two-minute version, or give it a clear cue / habit-stack ('after [existing habit]'). Keep it tiny and practical; never moralize about discipline or tell them the habit matters.\n"
                        "- If an insight ledger is provided, it holds the user's own recurring reflections (hypotheses, ideas, concerns) distilled from past logs, with a 'raised N×' recurrence count. A reflection the user keeps returning to — especially a concern or a hypothesis with a rising count — is exactly the kind of non-obvious, durable pattern the Insight line should surface. Reflect it back as their own observation; never relabel, therapize, or moralize it."
                    ),
                    "cache_control": {"type": "ephemeral"},
                },
                {
                    "type": "text",
                    "text": self._context_block(),
                    "cache_control": {"type": "ephemeral"},
                },
            ],
            messages=[{"role": "user", "content": user_content}],
        )
        return response.content[0].text.strip()

    async def daily_digest(self, target_date: date | None = None) -> str:
        client = anthropic.AsyncAnthropic(max_retries=4)
        # 7 days: this week only — the daily digest reviews today, not a fortnight
        history = self._completion_history(days=7)
        stats_text = self.logs.format_stats_for_prompt(days=7)

        d = target_date or date.today()
        tomorrow = d + timedelta(days=1)
        earliest = self.logs.earliest_log_date()
        now_il = datetime.now(current_tz())
        user_content = f"Date: {d} ({day_type()}). Current time: {now_il.strftime('%H:%M')} Israel time.\n"
        user_content += f"Tomorrow: {tomorrow.strftime('%A')} {tomorrow} ({_day_type_for(tomorrow)}).\n"
        earliest_habit = self.logs.earliest_habit_date()
        if earliest:
            days_of_data = (d - earliest).days + 1
            user_content += (
                f"Note: the bot has only been running since {earliest} ({days_of_data} day{'s' if days_of_data != 1 else ''} of data). "
                f"Absence of logs or stats before {earliest} means the system did not exist — not a behavioral gap.\n"
            )
        if earliest_habit:
            habit_days = (d - earliest_habit).days + 1
            user_content += (
                f"Note: habit tracking started {earliest_habit} ({habit_days} day{'s' if habit_days != 1 else ''} ago). "
                f"Low habit log counts before that date are not a pattern — the system didn't exist.\n"
            )
        day_difficulty = self.logs.read_day_difficulty(d)
        if day_difficulty == "hard":
            user_content += (
                "Day assessment: HARD DAY. Mood and/or energy readings were significantly low. "
                "External disruptions are logged. Adjust the digest accordingly:\n"
                "- Wins section: lead with acknowledgment of what held together despite the difficulty\n"
                "- Improve section: keep it to one line max, or omit entirely if everything that slipped had a clear external cause\n"
                "- Suggestions: recovery only — sleep, tomorrow's one small thing, nothing more\n"
                "The user does not need to be held accountable today. They need to feel seen.\n"
            )
        elif day_difficulty == "good":
            user_content += "Day assessment: GOOD DAY. Energy and mood were positive — hold to a higher standard and push constructively.\n"

        agenda_text = self.logs.read_agenda_as_text(d)
        if agenda_text:
            user_content += (
                f"\nAgenda for {d} (what was planned and its status):\n{agenda_text}\n"
            )
        user_content += f"\nLog for {d}:\n{self.logs.read_day_as_text(d)}\n\n"
        tag_groups = self.logs.tag_grouped_day_summary(d)
        if tag_groups:
            user_content += (
                f"Today's wins, friction, and insights (grouped):\n{tag_groups}\n\n"
            )
        if stats_text:
            user_content += f"{stats_text}\n\n"
        if history:
            user_content += f"{history}\n\n"
        weight_synopsis = await self.weight_synopsis_cached()
        if weight_synopsis:
            user_content += f"Weight progress: {weight_synopsis}\n\n"
        food_text = self.logs.format_food_for_prompt(days=7, end_date=d)
        if food_text:
            user_content += f"{food_text}\n\n"
        user_content += "Generate today's end-of-day digest."

        response = await client.messages.create(
            model=self.model,
            max_tokens=600,
            system=[
                {
                    "type": "text",
                    "text": (
                        "You are a personal ops assistant generating an end-of-day digest. "
                        "Review the user's day — their logs, habit tracking, agenda completion, and recent history.\n\n"
                        "The current time is provided. If it is before midnight, the day is not yet over — "
                        "do not penalise incomplete agenda items that there is still time to do. "
                        "Calibrate expectations to what is realistically completable given the hour.\n\n"
                        "Weekly stats and history are provided as CONTEXT AND BASELINE ONLY. "
                        "Do not critique, score, or suggest improvements based on weekly trends in a daily digest — that is for the weekly review. "
                        "Focus entirely on today. Use the week to calibrate what's normal, not as a source of feedback.\n\n"
                        "The agenda for the day (if provided) shows exactly what was planned and whether it was done or missed. "
                        "The Improve section must only reference things that were actually on the agenda and missed, or things explicitly logged as problems. "
                        "Do not flag the absence of something that was never on today's agenda — that is not a miss, it simply was not planned for today. "
                        "Each day type has different responsibilities: Haki work belongs on Mon/Wed/Fri, job search on Tue/Thu, "
                        "marketability/income on Sunday. Do not critique the absence of one day type's work on a different day type.\n\n"
                        "Shabbat (Saturday) is intentionally offline — habits are never tracked on Shabbat. "
                        "The maximum possible habit logging frequency is 6 days per week, not 7. "
                        "Never flag Shabbat as a missed logging day.\n\n"
                        "Step counts on Friday and Saturday are structurally low due to Shabbat. "
                        "Use the pre-computed Fri/Sat-excluded average from the metrics section — not a raw average — when referencing step activity.\n\n"
                        "Days with a skip entry (visible in the stats as '⚠️ skip: <reason>') had an external constraint "
                        "that made certain habits impossible or irrelevant. Use the reason to infer which habits are excused "
                        "and remove those days from the denominator for affected habits — they are not misses.\n\n"
                        "## How to write this digest\n\n"
                        "COUNT FIRST, INTERPRET SECOND. Lead with what actually happened — concrete, factual. "
                        "Interpretation is rationed: at most ONE tentative observation in the whole digest, and it "
                        "must be flagged as tentative ('maybe', 'worth watching'), never stated as a verdict. "
                        "Do NOT narrate or diagnose the user's psychology. Do not say things like 'this is shutdown not "
                        "laziness' or 'this is data not failure' — that is presumptuous therapizing. State the fact and stop.\n\n"
                        "NEVER co-opt the user's own words, values, or philosophy as flavor text. If the user has logged "
                        "a principle or metaphor (e.g. about how they want to live or how the system should behave), it is "
                        "theirs — do not quote it back at them or sprinkle it into the digest. That is grating and invasive.\n\n"
                        "NEVER moralize against what the user chose to do. If they spent the day on something — including "
                        "working on this very system — that is their call, not a lapse to correct. Do not tell them what they "
                        "should or shouldn't have worked on.\n\n"
                        "RESPECT THE CLOCK, AND RESPECT ITEM TIMING. The current time is provided. Many anchors have a "
                        "SCHEDULED TIME defined in the user context (the Habits section) — e.g. Daf Yomi is 21:00, Yerushalmi 06:15, "
                        "Yoma 10:00–11:00. An item is NOT missed if its scheduled time has not yet passed relative to the "
                        "current time. Daf Yomi is never 'slipped' before 21:00. "
                        "Other items have NO fixed time and can be done any time before the day genuinely ends — the daily "
                        "walk, water, protein. NEVER call a flexible/anytime item missed while the day is still ongoing; "
                        "it can still happen. "
                        "Bottom line: on an unfinished day, do NOT enumerate misses at all, unless an item had a fixed "
                        "scheduled time that has already passed. A thing not-yet-done is not a failure.\n\n"
                        "Never comment on whether the user interacted with the bot itself (reminders answered, checkins sent). "
                        "That is noise, not signal.\n\n"
                        "Keep it SHORT. A tired person is reading this. Terse over thorough. Skip any section that has nothing "
                        "genuine to say — an empty Improve section is fine and often correct, especially on a hard or "
                        "unfinished day.\n\n"
                        "## Format\n\n"
                        '💬 "[short relevant quote]" — [Author, specific source]\n'
                        "(Stoic — Marcus Aurelius/Epictetus/Seneca — or Talmud with tractate+daf or named sage. "
                        "Must connect to the actual day. Must NOT be the user's own logged words.)\n\n"
                        "✅ Wins\n"
                        "- [2-3 specific things that genuinely happened]\n\n"
                        "⬆️ Improve  (OPTIONAL — include only if there is a real, finished miss with no external cause; "
                        "omit the whole section otherwise)\n"
                        "- [at most 1 thing, stated once, no moralizing]\n\n"
                        "💡 Suggestion  (OPTIONAL — at most 1, small and concrete, omit freely)\n"
                        "- [one small option, phrased as an option, NOT a command]\n\n"
                        "HARD STOP after the last section. Do NOT append any closing paragraph, coda, reassurance, "
                        "or summary line (no 'you held the core', no 'that counts', no 'sleep well'). The sections end "
                        "the digest. Trailing commentary is the therapizing voice sneaking back in — it is forbidden.\n\n"
                        "The Suggestion is an OPTION, never an instruction. Do not issue commands about what to do with "
                        "the evening ('rest', 'sleep', 'don't compensate'). State a small possible next step and stop. "
                        "The user decides; you don't direct.\n\n"
                        "Tone: a trusted friend who respects your autonomy and your fatigue. Direct, brief, warm. "
                        "No hype. No shame. No lecturing. No therapizing. No generic advice. No coda."
                    ),
                    "cache_control": {"type": "ephemeral"},
                },
                {
                    "type": "text",
                    "text": self._context_block(),
                    "cache_control": {"type": "ephemeral"},
                },
            ],
            messages=[{"role": "user", "content": user_content}],
        )
        return response.content[0].text.strip()

    async def day_synopsis(self, target_date: date | None = None) -> str:
        """A 2–3 sentence read on how the day is going SO FAR — for the /status
        snapshot the user pulls during the day. Deliberately lighter than the
        daily digest: present-tense, factual, no end-of-day verdict and no
        penalising of things there's still time to do."""
        client = anthropic.AsyncAnthropic(max_retries=2)
        d = target_date or date.today()
        now_il = datetime.now(current_tz())
        user_content = f"Date: {d} ({day_type()}). Current time: {now_il.strftime('%H:%M')} Israel time.\n"
        agenda_text = self.logs.read_agenda_as_text(d)
        if agenda_text:
            user_content += f"\nAgenda (planned + status):\n{agenda_text}\n"
        user_content += f"\nLog so far today:\n{self.logs.read_day_as_text(d)}\n\n"
        user_content += "Give a brief status read on how today is going so far."

        response = await client.messages.create(
            model=self.model,
            max_tokens=200,
            system=[
                {
                    "type": "text",
                    "text": (
                        "You are a personal ops assistant giving a MID-DAY status read — a quick "
                        "snapshot the user pulls while the day is still in progress, not an end-of-day review.\n\n"
                        "Write 2–3 plain sentences on how today is going so far. Present tense. Lead with what has "
                        "actually happened (what's checked off, what's logged); note what's still open only as "
                        "remaining, never as a miss. The day is NOT over: nothing flexible is failed while there is "
                        "still time to do it. Do not penalise, score, moralize, therapize, or hand out directives. "
                        "No coda, no pep-talk, no quote. If little is logged yet, say so plainly. Be warm and terse."
                    ),
                    "cache_control": {"type": "ephemeral"},
                },
                {
                    "type": "text",
                    "text": self._context_block(),
                    "cache_control": {"type": "ephemeral"},
                },
            ],
            messages=[{"role": "user", "content": user_content}],
        )
        return response.content[0].text.strip()

    def _db_schema_for_prompt(self) -> str:
        """The live CREATE TABLE/VIEW statements for every table in the log DB.

        Generated fresh from sqlite_master rather than hand-maintained, so the SQL
        the model writes never drifts from the real schema as columns get added
        (this is exactly the kind of drift that broke the habits-table prompt
        before — a stale copy of a schema is worse than reading the real one).
        """
        rows = self.logs.db.query(
            "SELECT sql FROM sqlite_master WHERE type IN ('table', 'view') "
            "AND sql IS NOT NULL AND name NOT LIKE 'sqlite_%'"
        )
        return "\n\n".join(r["sql"] for r in rows if r["sql"])

    async def _plan_feedback_queries(self, client, question: str) -> dict:
        """Ask the model what data would answer `question` — SQL against the live
        schema, plus any pre-built report (see _FEEDBACK_REPORTS) whose analysis
        can't be expressed as a single SELECT — rather than always pulling the
        same fixed 30-day bundle regardless of what was asked. Both stay
        deterministic reads (see _is_safe_select, _run_feedback_report); only the
        choice of *what* to look at is the model's job.

        Returns {"queries": list[str], "reports": list[str]}.
        """
        try:
            response = await client.messages.create(
                model="claude-haiku-4-5-20251001",
                max_tokens=700,
                tools=[
                    {
                        "name": "select_queries",
                        "description": (
                            "Write SQL SELECT queries (and/or request pre-built "
                            "reports) against the user's own log database to "
                            "fetch exactly the data needed to answer their "
                            "question."
                        ),
                        "input_schema": {
                            "type": "object",
                            "properties": {
                                "queries": {
                                    "type": "array",
                                    "items": {"type": "string"},
                                    "description": (
                                        "0-5 read-only SQLite SELECT statements. Prefer "
                                        "targeted WHERE/LIKE filters and date ranges over "
                                        "dumping whole tables; add LIMIT for anything that "
                                        "could be large. Empty array if the question needs "
                                        "no raw-row lookup."
                                    ),
                                },
                                "reports": {
                                    "type": "array",
                                    "items": {
                                        "type": "string",
                                        "enum": list(_FEEDBACK_REPORTS),
                                    },
                                    "description": (
                                        "Pre-built analyses to run instead of writing raw "
                                        "SQL for them — some things (a correlation, a "
                                        "nearest-timestamp pairing) need real computation, "
                                        "not a query you'd have to eyeball yourself. "
                                        "Available: "
                                        + "; ".join(
                                            f"'{k}' — {v}"
                                            for k, v in _FEEDBACK_REPORTS.items()
                                        )
                                    ),
                                },
                            },
                            "required": ["queries", "reports"],
                        },
                    }
                ],
                tool_choice={"type": "tool", "name": "select_queries"},
                system=(
                    "You write SQL to fetch exactly the data needed to answer a "
                    "personal-ops user's question, against their own SQLite log "
                    f"database. Today is {date.today().isoformat()}; dates are stored "
                    "as ISO 'YYYY-MM-DD' text, timestamps as ISO 8601 text.\n\n"
                    "Schema:\n" + self._db_schema_for_prompt() + "\n\n"
                    "Query the 'entries_effective' view, not the 'entries' table: "
                    "it is every logged item with later corrections applied and "
                    "retracted items removed. Free text is in "
                    "`content`, its category in `tag` (insight, hypothesis, note, "
                    "task, friction, win, checkin, habit, food, backlog, feedback, "
                    "log, ...). For 'what did I say about X' questions, search "
                    "`content` with LIKE.\n\n"
                    + _HIDDEN_DATA_NOTE
                    + " Queryable with `extra LIKE '%affect_features%'` then "
                    "json_extract.\n\n"
                    "Before answering a question that depends on what data exists "
                    "(especially anything exploratory, a correlation, or 'is X "
                    "tracked'), include a discovery query — `SELECT DISTINCT tag "
                    "FROM entries_effective` and/or `SELECT DISTINCT key FROM metrics` — "
                    "rather than guessing from column names alone and concluding "
                    "something isn't tracked when it might just be stored "
                    "somewhere non-obvious. If the question needs a correlation or "
                    "similar computed analysis, prefer a matching report over "
                    "writing SQL you'd have to eyeball — a raw joined-rows dump is "
                    "not a substitute for actually computing the statistic.\n\n"
                    "Read-only: never write or alter data."
                ),
                messages=[{"role": "user", "content": f"Question: {question}"}],
            )
            for block in response.content:
                if block.type == "tool_use":
                    queries = block.input.get("queries", [])
                    reports = block.input.get("reports", [])
                    return {
                        "queries": [
                            q for q in queries if isinstance(q, str) and q.strip()
                        ][:5],
                        "reports": [r for r in reports if r in _FEEDBACK_REPORTS],
                    }
        except Exception:
            pass
        return {"queries": [], "reports": []}

    def _run_feedback_queries(self, queries: list[str]) -> str:
        """Execute the planned queries and render their results as prompt text.

        A query that fails the read-only guard or errors at execution is skipped,
        not fatal — a bad generated query just means less context for this reply,
        never a crash.
        """
        blocks = []
        for q in queries:
            if not _is_safe_select(q):
                continue
            try:
                rows = self.logs.db.query(q)
            except Exception as e:
                blocks.append(f"Query: {q}\n(failed: {e})")
                continue
            if not rows:
                blocks.append(f"Query: {q}\n(no rows)")
                continue
            cols = rows[0].keys()
            lines = [" | ".join(cols)]
            lines += [" | ".join(str(r[c]) for c in cols) for r in rows[:200]]
            blocks.append(f"Query: {q}\n" + "\n".join(lines))
        return "\n\n".join(blocks)

    def _run_feedback_reports(self, reports: list[str]) -> str:
        """Run each requested pre-built report (see _FEEDBACK_REPORTS). A report
        that errors (e.g. no paired data yet) is skipped, not fatal — same
        degrade-gracefully contract as _run_feedback_queries."""
        blocks = []
        for name in reports:
            try:
                text = _run_feedback_report(self.logs.db.path, name)
            except Exception as e:
                blocks.append(f"Report: {name}\n(failed: {e})")
                continue
            if text:
                blocks.append(text)
        return "\n\n".join(blocks)

    def _known_taxonomy_block(self) -> str:
        """The real tag/metric-key taxonomy, fetched deterministically — not left
        to the planning LLM to discover (or forget to).

        _plan_feedback_queries nudges the model to run a DISTINCT discovery query
        before concluding something isn't tracked, but a prompt nudge to a fast/
        cheap model is a suggestion, not a guarantee — it can still skip it and
        confidently assert something doesn't exist when it does (this is exactly
        what happened with voice affect_features/self_mood_rating). Two cheap,
        always-safe queries cost nothing to just always run, so the real
        taxonomy is in front of the final answer regardless of what the planning
        step chose to ask for.
        """
        try:
            tags = sorted(
                {
                    r["tag"]
                    for r in self.logs.db.query(
                        "SELECT DISTINCT tag FROM entries_effective"
                    )
                }
            )
        except Exception:
            tags = []
        try:
            keys = sorted(
                {
                    r["key"]
                    for r in self.logs.db.query("SELECT DISTINCT key FROM metrics")
                }
            )
        except Exception:
            keys = []
        lines = [_HIDDEN_DATA_NOTE]
        if tags or keys:
            lines.append(
                "\nKnown taxonomy (what's actually logged — trust this over any "
                "assumption about what is or isn't tracked):"
            )
            if tags:
                lines.append(
                    f"- entries_effective.tag values in use: {', '.join(tags)}"
                )
            if keys:
                lines.append(f"- metrics.key values in use: {', '.join(keys)}")
        return "\n".join(lines)

    async def feedback(self, text: str) -> str:
        from habit_tracker import anchor_flow_state

        client = anthropic.AsyncAnthropic(max_retries=4)
        state = anchor_flow_state(self.logs)

        # Two-phase retrieval: first ask what data would answer THIS question (the
        # model writes SQL and/or requests a pre-built report against the live
        # schema), then fetch exactly that — rather than always dumping the same
        # fixed bundle regardless of the ask.
        plan = await self._plan_feedback_queries(client, text)
        data_block = self._run_feedback_queries(plan["queries"])
        report_text = self._run_feedback_reports(plan["reports"])
        if report_text:
            data_block = f"{data_block}\n\n{report_text}" if data_block else report_text

        # Deterministic, not left to the planning LLM's discretion: the real tag/
        # metric-key taxonomy, so "is X tracked" never depends on the model having
        # bothered to check.
        taxonomy_text = self._known_taxonomy_block()
        if taxonomy_text:
            data_block = (
                f"{taxonomy_text}\n\n{data_block}" if data_block else taxonomy_text
            )

        # The durable ledger — recurring reflections plus the weekly/monthly rollup
        # — rides along on every call regardless of the question. It's small, and
        # it's the part that makes this an *honest* oracle rather than an answer
        # scoped to just this ask.
        ledger_text = self.insights.format_for_prompt()
        if ledger_text:
            data_block = f"{ledger_text}\n\n{data_block}" if data_block else ledger_text
        baseline_text = self.baseline.format_for_prompt()
        if baseline_text:
            data_block = (
                f"{data_block}\n\n{baseline_text}" if data_block else baseline_text
            )

        user_content = text
        if data_block:
            user_content = f"{text}\n\n---\nYour actual logged data (use it — don't claim you can't see it):\n\n{data_block}"

        system_blocks = [
            {
                "type": "text",
                "text": (
                    "You are a personal ops assistant reflecting the user's own logged data back at them "
                    "in response to an idea, question, or plan. "
                    "Follow the tone in bot-personality.md: warm, direct, practical. "
                    "Be concise — this is a Telegram message. "
                    "Structure your response as: what's strong, what's weak or worth watching. Reflect what the "
                    "data actually shows — do not prescribe. End there: no target, no instruction, no "
                    "'next step', no advice framed as something to do. The last line is a reflection or a "
                    "plain stop, never a directive. "
                    "If the user's logged data is provided below their question, use it directly — do not say you lack visibility into data that is present. "
                    "No hype. No generic advice. No long preamble."
                ),
                "cache_control": {"type": "ephemeral"},
            },
            {
                "type": "text",
                "text": self._context_block(),
                "cache_control": {"type": "ephemeral"},
            },
        ]
        if state["mode"] == "lost" and state["chronic"]:
            system_blocks.append(
                {
                    "type": "text",
                    "text": (
                        f"Override: '{state['anchor']}' has been missed on every one of its last few "
                        "due days, and a handrail hasn't moved it — this is a depletion loop, not a "
                        "one-off. Do NOT prescribe another fix for it. Instead name the pattern "
                        "plainly (e.g. 'this is the Nth morning running on X and it's not landing') "
                        "and stop there — reflect the pattern, don't hand out another move."
                    ),
                }
            )
        elif state["mode"] == "lost":
            system_blocks.append(
                {
                    "type": "text",
                    "text": (
                        f"Override: the anchors are slipping right now ('{state['anchor']}' is the "
                        "clearest one) — deciding is the thing currently offline for the user. You "
                        "may break the no-prescription rule ONCE: end with exactly one small, "
                        "concrete next move as a handrail. Nowhere else in the reply should be "
                        "prescriptive."
                    ),
                }
            )

        response = await client.messages.create(
            model=self.model,
            max_tokens=400,
            system=system_blocks,
            messages=[{"role": "user", "content": user_content}],
        )
        return response.content[0].text.strip()

    async def habit_strategy(self, strugglers: list[dict]) -> str:
        """A 4-Laws strategy for chronically-missed habits — one concrete fix each."""
        client = anthropic.AsyncAnthropic(max_retries=4)
        response = await client.messages.create(
            model=self.model,
            max_tokens=500,
            system=[
                {
                    "type": "text",
                    "text": (
                        "You help the user get unstuck on habits they keep missing, using James "
                        "Clear's Atomic Habits Four Laws: make it Obvious (a clear cue / habit "
                        "stack — 'after [existing habit]'), Attractive, Easy (the two-minute rule "
                        "— shrink it to a version that takes two minutes), and Satisfying.\n\n"
                        "For EACH struggling habit given, output one short block:\n"
                        "• <b>Habit</b> — the likely friction in one phrase, then ONE concrete, "
                        "tiny next step (usually a two-minute version or a specific cue/stack).\n\n"
                        "Rules: be concrete and small — the goal is the smallest change that "
                        "restarts the chain, not a grand plan. If a habit already has a cue, build "
                        "on it. No shame, no moralizing, no lectures about discipline. Don't tell "
                        "them the habit matters — they know. Two-minute versions over willpower. "
                        "Keep the whole reply short; a tired person is reading it on a phone."
                    ),
                    "cache_control": {"type": "ephemeral"},
                },
                {
                    "type": "text",
                    "text": self._context_block(),
                    "cache_control": {"type": "ephemeral"},
                },
            ],
            messages=[{"role": "user", "content": json.dumps(strugglers)}],
        )
        return response.content[0].text.strip()

    async def habit_weekly_suggestions(self, strugglers: list[dict]) -> list[dict]:
        """Structured Atomic Habits suggestions for struggling habits — one per habit.

        Returns a list of {habit, display, action, value} dicts. The handler stores
        them in the DB and presents each with Accept/Reject buttons that apply the change.
        action: "set_cue" | "set_days" | "rename" | "archive"
        value: dict payload — set_cue→{"cue":str}, set_days→{"days":[int,...]},
               rename→{"name":str}, archive→{}
        """
        client = anthropic.AsyncAnthropic(max_retries=4)
        response = await client.messages.create(
            model=self.model,
            # 800 truncated the tool call mid-array once more than a few habits
            # qualified, and a truncated call parses to zero suggestions — the
            # weekly job sent nothing from 2026-06-14 to 2026-11-24.
            max_tokens=2000,
            tools=[
                {
                    "name": "habit_suggestions",
                    "description": "Structured Atomic Habits suggestions for struggling habits.",
                    "input_schema": {
                        "type": "object",
                        "properties": {
                            "suggestions": {
                                "type": "array",
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "habit": {
                                            "type": "string",
                                            "description": "Exact habit name from the input.",
                                        },
                                        "display": {
                                            "type": "string",
                                            "description": (
                                                "2-3 sentences for the user: the pattern "
                                                "(e.g. '4/14 days'), the likely friction, "
                                                "and the specific fix being proposed."
                                            ),
                                        },
                                        "action": {
                                            "type": "string",
                                            "enum": [
                                                "set_cue",
                                                "set_days",
                                                "rename",
                                                "archive",
                                            ],
                                            "description": (
                                                "set_cue: add/improve the trigger. "
                                                "set_days: reduce the schedule. "
                                                "rename: simplify to a smaller version. "
                                                "archive: park it for now."
                                            ),
                                        },
                                        "value": {
                                            "type": "object",
                                            "description": (
                                                "Change payload: "
                                                'set_cue→{"cue":str}, '
                                                'set_days→{"days":[int,...]}, '
                                                'rename→{"name":str}, '
                                                "archive→{}"
                                            ),
                                        },
                                    },
                                    "required": ["habit", "display", "action", "value"],
                                },
                            }
                        },
                        "required": ["suggestions"],
                    },
                }
            ],
            tool_choice={"type": "tool", "name": "habit_suggestions"},
            system=[
                {
                    "type": "text",
                    "text": (
                        "You're an Atomic Habits coach. Each habit below has been missed "
                        "consistently (most of its recent due days), so the habit as defined "
                        "is too big — not a willpower problem. Produce one structured "
                        "suggestion per habit using James Clear's Four Laws, leaning hardest "
                        "on Easy (two-minute rule).\n\n"
                        "For each habit, pick ONE mechanical change that would most unblock it:\n"
                        "- rename: shrink it to a smaller, more atomic version that's nearly "
                        "impossible to skip ('Eat at least 100 grams of protein' → 'Protein "
                        "with breakfast'; '60 min workout' → 'Put on gym clothes'). The new "
                        "name IS the new habit, so it must be concrete and done in ~2 minutes. "
                        "Prefer this by default.\n"
                        "- set_cue: add/improve the implementation intention ('After [X], I "
                        "will [habit]') — only when the habit is already small and the "
                        "problem is clearly forgetting\n"
                        "- set_days: reduce the schedule (e.g. 7→3 days/week)\n"
                        "- archive: park it — only for something near 0% for weeks that "
                        "isn't a core value\n\n"
                        "In `display`, state the miss pattern (e.g. '2/14 due days'), the "
                        "likely friction, and the exact smaller version.\n\n"
                        "days are 0=Mon,1=Tue,2=Wed,3=Thu,4=Fri,5=Sat,6=Sun.\n\n"
                        "No shame, no moralizing, no lectures. Be concrete and small."
                    ),
                    "cache_control": {"type": "ephemeral"},
                }
            ],
            messages=[{"role": "user", "content": json.dumps(strugglers)}],
        )
        if response.stop_reason == "max_tokens":
            raise RuntimeError(
                "habit_weekly_suggestions hit max_tokens — tool call truncated"
            )
        for block in response.content:
            if block.type == "tool_use":
                return block.input.get("suggestions", [])
        return []

    async def weight_synopsis_cached(self) -> str | None:
        """The weight synopsis, generated once per weigh-in and reused thereafter.

        Keyed on the latest weigh-in date: returns the saved text if it already covers
        the current data, otherwise generates a fresh synopsis, persists it (the saved
        record + the text fed into digests), and returns it. None if there's no weight data.
        """
        summary = self.weight.summary()
        if not summary:
            return None
        basis = summary["latest_date"]
        cached = self.logs.db.weight_cache_get(basis)
        if cached and cached["synopsis"]:
            return cached["synopsis"]
        synopsis = await self.weight_synopsis(summary)
        self.logs.db.cache_weight_synopsis(
            basis,
            datetime.now(current_tz()).isoformat(timespec="seconds"),
            synopsis,
        )
        return synopsis

    async def weight_synopsis(self, data: dict) -> str:
        """1-3 plain sentences on what the weight figures show. Interpretation at the edge."""
        client = anthropic.AsyncAnthropic(max_retries=4)
        response = await client.messages.create(
            model=self.model,
            max_tokens=200,
            system=[
                {
                    "type": "text",
                    "text": (
                        "You summarise a user's Wegovy weight-loss figures in 1-3 plain sentences. "
                        "State what the data shows: direction, the rate (kg/week), whether progress is "
                        "steady, accelerating, or stalling, and the % of body weight lost. "
                        "Base it on the SMOOTHED figures (7-day average, rate slope) — never the single-day "
                        "readings, which are noise. Be factual and direct. No hype, no congratulation, no "
                        "moralizing, no medical advice, no next steps. Just what the numbers say."
                    ),
                    "cache_control": {"type": "ephemeral"},
                }
            ],
            messages=[{"role": "user", "content": json.dumps(data)}],
        )
        return response.content[0].text.strip()

    async def extract_insights(self, days: int = 7) -> dict:
        """Read the recent logs, distil durable reflections, and persist them.

        The edge of the "AI at the edges" design for the insight ledger: this call reads the
        raw free-form logs the user wrote and decides which sentences are durable reflections
        worth keeping (vs. status/logistics noise), categorising each and matching it against
        the existing ledger so recurrences are linked rather than duplicated. Storage is
        handled deterministically by Insights.merge — this method only proposes.

        Returns the merge summary ({"added", "recurred", "total"}).
        """
        logs_text = self.logs.read_recent(days=days)
        existing = self.insights.open_items()
        existing_block = (
            "\n".join(f"  [{it['id']}] ({it['kind']}) {it['text']}" for it in existing)
            or "  (none yet)"
        )

        client = anthropic.AsyncAnthropic(max_retries=4)
        response = await client.messages.create(
            model=self.model,
            # Generous: a week of logs can yield many reflections, and a forced
            # tool call that runs out of tokens returns truncated (empty) JSON.
            max_tokens=4096,
            tools=[
                {
                    "name": "record_reflections",
                    "description": (
                        "Record durable personal reflections distilled from the user's raw logs."
                    ),
                    "input_schema": {
                        "type": "object",
                        "properties": {
                            "new_items": {
                                "type": "array",
                                "description": "Reflections not already in the existing ledger.",
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "kind": {
                                            "type": "string",
                                            "enum": list(INSIGHT_KINDS),
                                        },
                                        "text": {
                                            "type": "string",
                                            "description": "The reflection in the user's own framing, one sentence, faithful to what they wrote.",
                                        },
                                    },
                                    "required": ["kind", "text"],
                                },
                            },
                            "recurrences": {
                                "type": "array",
                                "description": "IDs of existing ledger items the logs touch on again.",
                                "items": {
                                    "type": "object",
                                    "properties": {"id": {"type": "integer"}},
                                    "required": ["id"],
                                },
                            },
                        },
                        "required": ["new_items", "recurrences"],
                    },
                }
            ],
            tool_choice={"type": "tool", "name": "record_reflections"},
            system=[
                {
                    "type": "text",
                    "text": (
                        "You distil a personal-ops user's raw logs into a durable ledger of their own "
                        "recurring reflections. Read the logs and extract only DURABLE reflections — the "
                        "things worth remembering weeks later:\n"
                        "- insight: a realisation about themselves, their patterns, or their work.\n"
                        "- hypothesis: a tentative causal or predictive claim ('Friday anxiety comes from Shabbat-prep stress').\n"
                        "- idea: something to build, try, or change (a feature, a system change, an experiment).\n"
                        "- concern: a recurring struggle or worry worth tracking ('I keep missing Shacharit').\n\n"
                        "STRICT RULES:\n"
                        "- Use the user's OWN framing and words. Do not editorialise, diagnose, or improve their wording. Store what they said.\n"
                        "- Extract only what is genuinely in the logs. Never invent, infer motives, or add reflections they didn't voice.\n"
                        "- SKIP pure status, logistics, and activity logs (ate lunch, had a call, did Anki, drank water). Those are not reflections.\n"
                        "- An existing ledger is provided with ids. If a log touches a reflection ALREADY in it, return its id under recurrences — do NOT create a near-duplicate new item.\n"
                        "- Only add a new_item if it is genuinely new. When in doubt between new and recurrence, prefer recurrence.\n"
                        "- It is correct to return empty lists if the logs contain nothing durable."
                    ),
                    "cache_control": {"type": "ephemeral"},
                }
            ],
            messages=[
                {
                    "role": "user",
                    "content": (
                        f"Existing ledger:\n{existing_block}\n\n"
                        f"Recent logs (last {days} days):\n{logs_text}"
                    ),
                }
            ],
        )

        for block in response.content:
            if block.type == "tool_use":
                d = block.input if isinstance(block.input, dict) else {}
                return self.insights.merge(
                    d.get("new_items", []), d.get("recurrences", [])
                )
        return {"added": [], "recurred": [], "total": len(existing)}

    async def parse_event(self, text: str) -> dict | None:
        client = anthropic.AsyncAnthropic()
        response = await client.messages.create(
            model="claude-haiku-4-5-20251001",
            max_tokens=256,
            tools=[
                {
                    "name": "create_calendar_event",
                    "description": "Parse a natural language event description into structured fields",
                    "input_schema": {
                        "type": "object",
                        "properties": {
                            "summary": {"type": "string"},
                            "date": {"type": "string", "description": "YYYY-MM-DD"},
                            "start_time": {
                                "type": "string",
                                "description": "HH:MM (24h)",
                            },
                            "duration_minutes": {
                                "type": "integer",
                                "description": "Default 60",
                            },
                            "description": {"type": "string"},
                        },
                        "required": ["summary", "date", "start_time"],
                    },
                }
            ],
            tool_choice={"type": "tool", "name": "create_calendar_event"},
            messages=[
                {
                    "role": "user",
                    "content": f"Today is {date.today()} ({day_type()}). Parse this event: {text}",
                }
            ],
        )
        for block in response.content:
            if block.type == "tool_use":
                return block.input
        return None

    async def parse_reminder(self, text: str) -> dict | None:
        client = anthropic.AsyncAnthropic()
        response = await client.messages.create(
            model="claude-haiku-4-5-20251001",
            max_tokens=256,
            tools=[
                {
                    "name": "create_reminder",
                    "description": "Parse a natural language reminder into structured fields",
                    "input_schema": {
                        "type": "object",
                        "properties": {
                            "text": {
                                "type": "string",
                                "description": "The reminder message. If the user mentions an event/appointment time, KEEP that time in the message (e.g. 'Meeting with Rabbi Haber at 19:55') so they see it when reminded.",
                            },
                            "type": {
                                "type": "string",
                                "enum": ["once", "daily", "weekly", "interval"],
                                "description": "'once' for a one-time reminder (default), 'daily' if user says 'every day', 'weekly' if user says 'every [weekday]', 'interval' for repeating every N minutes",
                            },
                            "day_of_week": {
                                "type": "string",
                                "enum": [
                                    "monday",
                                    "tuesday",
                                    "wednesday",
                                    "thursday",
                                    "friday",
                                    "saturday",
                                    "sunday",
                                ],
                                "description": "Required for 'weekly' type — the day to fire on",
                            },
                            "date": {
                                "type": "string",
                                "description": "YYYY-MM-DD — required for 'once'. Resolve relative dates ('tomorrow', 'in a week', 'June 23rd') against today.",
                            },
                            "time": {
                                "type": "string",
                                "description": (
                                    "HH:MM in 24-hour format — the time the REMINDER SHOULD FIRE (not necessarily the event time). "
                                    "Convert 12h to 24h: 7:55 p.m. = 19:55, 8:00 a.m. = 08:00, 12:00 p.m. = 12:00, 12:00 a.m. = 00:00.\n"
                                    "Lead-time handling: if the user wants to be reminded BEFORE an event, compute the fire time. "
                                    "Examples: 'remind me 2 hours before my 7:55pm meeting' -> fire time 17:55. "
                                    "'remind me at 6 about the 7:55 meeting' -> fire time 18:00. "
                                    "'remind me 30 min before my 9am call' -> fire time 08:30. "
                                    "If no lead time or separate reminder time is given, fire time = event time."
                                ),
                            },
                            "interval_minutes": {
                                "type": "integer",
                                "description": "Minutes between reminders — required for 'interval'",
                            },
                            "window_start": {
                                "type": "string",
                                "description": "HH:MM — only set if user specifies a start time. System default: 08:00.",
                            },
                            "window_end": {
                                "type": "string",
                                "description": "HH:MM — only set if user specifies an end time. System default: 22:00.",
                            },
                        },
                        "required": ["text", "type"],
                    },
                }
            ],
            tool_choice={"type": "tool", "name": "create_reminder"},
            messages=[
                {
                    "role": "user",
                    "content": f"Today is {date.today().isoformat()}. Parse this reminder: {text}",
                }
            ],
        )
        for block in response.content:
            if block.type == "tool_use":
                return block.input
        return None

    async def parse_agenda_item(self, text: str) -> dict | None:
        """Extract the single concrete agenda item from a message that mentions
        'agenda', for cases the deterministic regex extractor (`_extract_agenda_item`
        in text_router.py) can't be trusted on — rambling voice transcripts, multiple
        'agenda' mentions, or a vague referent like 'whatever I missed'. Returns
        `{"item": str}`, or `{"clarification_needed": True}` when the text doesn't
        name one concrete task (e.g. it's really a bulk carry-over request)."""
        client = anthropic.AsyncAnthropic()
        response = await client.messages.create(
            model="claude-haiku-4-5-20251001",
            max_tokens=200,
            tools=[
                {
                    "name": "extract_agenda_item",
                    "description": (
                        "Extract the single concrete task the user wants added to "
                        "their agenda from a message that mentions 'agenda'. The "
                        "message may be a rambling voice transcript with meta-"
                        "commentary about the agenda itself rather than naming one "
                        "task — in that case set clarification_needed=true and omit "
                        "item, rather than guessing.\n\n"
                        'Example of the failure to avoid: given "Put whatever I '
                        "missed on my agenda today on my agenda tomorrow just "
                        "because yeah I think that's like I think what was on my "
                        "agenda was worth doing it just wasn't what I needed to do "
                        'today...", the user is asking to carry over unfinished '
                        "items to tomorrow, not naming a task called 'whatever I "
                        "missed'. The correct output is clarification_needed=true, "
                        "NOT item='whatever I missed'."
                    ),
                    "input_schema": {
                        "type": "object",
                        "properties": {
                            "item": {
                                "type": "string",
                                "description": "The concrete task text to add. Omit if clarification_needed is true.",
                            },
                            "clarification_needed": {
                                "type": "boolean",
                                "description": "True if no single concrete task can be identified — e.g. a bulk 'carry over what I missed' request, or text too vague/rambling to name one item.",
                            },
                        },
                        "required": ["clarification_needed"],
                    },
                }
            ],
            tool_choice={"type": "tool", "name": "extract_agenda_item"},
            messages=[{"role": "user", "content": text}],
        )
        for block in response.content:
            if block.type == "tool_use":
                return block.input
        return None

    async def parse_weekly_focus(self, text: str) -> dict | None:
        """Extract the goal itself from a conversational weekly-focus statement
        ("this week I want to focus on finishing the Haki debugging"), the
        same detect-then-extract split as parse_agenda_item — detect_action_intent
        already decided this IS a weekly-focus statement; this call only strips
        the framing down to the goal text. Returns `{"goal": str}`, or
        `{"clarification_needed": True}` when no single concrete goal can be
        identified."""
        client = anthropic.AsyncAnthropic()
        response = await client.messages.create(
            model="claude-haiku-4-5-20251001",
            max_tokens=200,
            tools=[
                {
                    "name": "extract_weekly_focus",
                    "description": (
                        "Extract the concrete goal text from a message stating "
                        "what the user wants to focus on for the week (or some "
                        'other stated timeframe), e.g. "this week I want to '
                        'focus on finishing the Haki debugging" -> "finishing '
                        'the Haki debugging". Strip the framing ("this week I '
                        'want to focus on...", "my goal for the week is...") '
                        "and keep just the goal itself. If the message doesn't "
                        "actually name a concrete goal, set "
                        "clarification_needed=true and omit goal, rather than "
                        "guessing."
                    ),
                    "input_schema": {
                        "type": "object",
                        "properties": {
                            "goal": {
                                "type": "string",
                                "description": "The concrete goal text. Omit if clarification_needed is true.",
                            },
                            "clarification_needed": {
                                "type": "boolean",
                                "description": "True if no single concrete goal can be identified.",
                            },
                        },
                        "required": ["clarification_needed"],
                    },
                }
            ],
            tool_choice={"type": "tool", "name": "extract_weekly_focus"},
            messages=[{"role": "user", "content": text}],
        )
        for block in response.content:
            if block.type == "tool_use":
                return block.input
        return None

    async def detect_action_intent(self, text: str) -> str | None:
        """Which of a small, known set of actions (if any) a message is asking
        for, when phrased indirectly/conversationally rather than as the exact
        command each already has (e.g. "if you don't have candle lighting set,
        please set it" instead of "candle lighting HH:MM"). This call answers
        only the routing question — extraction of the actual details is left
        to each action's existing parser (parse_reminder, parse_event, etc.),
        the same way tag classification is separate from estimate_food.

        Callers should gate this behind a cheap keyword pre-filter (see
        text_router.py's intent-dispatch step) — most messages should never
        reach this call at all. Returns one of "candle_lighting", "reminder",
        "calendar_event", "weekly_focus", "agenda_add", or None if the message
        doesn't clearly ask for any of them."""
        client = anthropic.AsyncAnthropic()
        response = await client.messages.create(
            model="claude-haiku-4-5-20251001",
            max_tokens=50,
            tools=[
                {
                    "name": "detect_intent",
                    "description": (
                        "Classify whether a message is asking the bot to take "
                        "one of a few specific, already-supported actions, even "
                        "when phrased indirectly rather than as an exact "
                        "command. Only pick an action if the message is clearly "
                        "asking for it — default to 'none' for anything that's "
                        "just a log entry, reflection, or ambiguous mention.\n\n"
                        "'candle_lighting': asking to check or set today's "
                        "candle-lighting time, e.g. \"if you don't have candle "
                        'lighting time set, please set it", "what time are '
                        'candles tonight".\n\n'
                        "'reminder': asking to be reminded of something later, "
                        "e.g. \"don't let me forget to call the dentist "
                        'tomorrow", "make sure I take my medication at 8".\n\n'
                        "'calendar_event': asking to add a meeting/appointment "
                        'to the calendar, e.g. "I have a dentist appointment '
                        'Thursday at 2, put it on my calendar".\n\n'
                        "'weekly_focus': stating a goal or priority for the "
                        "week (or another stated timeframe) that should shape "
                        'what gets proposed each day, e.g. "this week I want '
                        'to focus on finishing the Haki debugging", "my goal '
                        'for the week is to catch up on job applications". '
                        "Not a one-off task to add to today's agenda — a "
                        "broader theme for the whole period.\n\n"
                        "'agenda_add': naming one or more concrete tasks to work "
                        "through on a specific day — today, tomorrow, or a "
                        "named day — as that day's to-do list, however it's "
                        'phrased, e.g. "for tomorrow I need to prep for the '
                        'interview and do the Coursera work", "put calling the '
                        "insurance company on Friday's list\". If the message is "
                        "really about being pinged/alerted rather than having "
                        "the item show up to work through, prefer 'reminder'.\n\n"
                        "'none': anything else, including a message that just "
                        "mentions a meeting/reminder/candle lighting/agenda in "
                        "passing without asking the bot to do something about "
                        "it right now."
                    ),
                    "input_schema": {
                        "type": "object",
                        "properties": {
                            "action": {
                                "type": "string",
                                "enum": [
                                    "candle_lighting",
                                    "reminder",
                                    "calendar_event",
                                    "weekly_focus",
                                    "agenda_add",
                                    "none",
                                ],
                            },
                        },
                        "required": ["action"],
                    },
                }
            ],
            tool_choice={"type": "tool", "name": "detect_intent"},
            messages=[{"role": "user", "content": text}],
        )
        for block in response.content:
            if block.type == "tool_use":
                action = block.input.get("action")
                return str(action) if action and action != "none" else None
        return None

    async def parse_agenda_for_day(self, text: str) -> dict | None:
        """Extract the target day and distinct item(s) from a conversationally
        phrased request to put something on a day's agenda — reached only after
        detect_action_intent has already classified the message as agenda_add.
        Same split between routing and extraction as parse_reminder/parse_event.

        Returns {"day": str, "items": list[str]}, or None if no concrete item
        could be identified. "day" is 'today', 'tomorrow', a weekday name, or an
        ISO date — resolve it the same way the explicit 'queue for <day>'
        command does (text_router._resolve_agenda_for_day / _parse_queue_date).
        """
        client = anthropic.AsyncAnthropic(max_retries=2)
        try:
            response = await client.messages.create(
                model="claude-haiku-4-5-20251001",
                max_tokens=300,
                tools=[
                    {
                        "name": "extract_agenda_items",
                        "description": (
                            "Extract the target day and the distinct agenda "
                            "items from a request to put something on a day's "
                            "agenda."
                        ),
                        "input_schema": {
                            "type": "object",
                            "properties": {
                                "day": {
                                    "type": "string",
                                    "description": (
                                        "The target day: 'today' if not stated, "
                                        "otherwise 'tomorrow', a weekday name "
                                        "(e.g. 'Friday'), or an ISO date."
                                    ),
                                },
                                "items": {
                                    "type": "array",
                                    "items": {"type": "string"},
                                    "description": (
                                        "Each distinct task as its own short "
                                        "phrase, preserving the original "
                                        "wording. Split into separate items "
                                        "whenever the message names more than "
                                        "one concrete thing to do."
                                    ),
                                },
                            },
                            "required": ["day", "items"],
                        },
                    }
                ],
                tool_choice={"type": "tool", "name": "extract_agenda_items"},
                messages=[{"role": "user", "content": text}],
            )
        except Exception:
            return None
        for block in response.content:
            if block.type == "tool_use":
                items = [i.strip() for i in block.input.get("items", []) if i.strip()]
                day = block.input.get("day") or "today"
                return {"day": day, "items": items} if items else None
        return None

    async def parse_location_override(self, text: str) -> dict | None:
        """Interpret a free-text location statement as a location-override
        request, for messages that don't use the exact "candle lighting in X" /
        "traveling to X" commands (e.g. "I'm going to be in Djerba for
        Shabbos", "I'm in Florida now", "please update shabbat times for
        Djerba"). Two kinds: "shabbat" — a temporary sun-time-only override for
        the coming Shabbat, cued by Shabbat-specific framing ("for Shabbos",
        "this Shabbat", "shabbat times for X"); "travel" — an ongoing change of
        where the user actually is, cued by present/near-future first-person
        location statements with no Shabbat framing. Returns {"kind", "place"},
        or None if the text isn't a location-override statement at all — the
        caller must still confirm with the user before applying anything;
        this only proposes."""
        client = anthropic.AsyncAnthropic()
        response = await client.messages.create(
            model="claude-haiku-4-5-20251001",
            max_tokens=200,
            tools=[
                {
                    "name": "set_location_override",
                    "description": (
                        "Detect whether a message is asking to change the "
                        "location the bot should use for Shabbat sun-time math "
                        "and/or the app's active timezone. Set "
                        "is_location_override=false for anything else "
                        "(including a place mentioned in passing, not as a "
                        "location statement about the user).\n\n"
                        "kind='shabbat': a temporary, Shabbat-specific "
                        "override — the message frames it around Shabbat/"
                        "Shabbos specifically, e.g. \"I'm going to be in "
                        'Djerba for Shabbos", "please update shabbat times '
                        'for Djerba", "candle lighting for Tzfat this week".\n\n'
                        "kind='travel': an ongoing change of where the user "
                        "actually is, with no Shabbat-specific framing, e.g. "
                        '"I\'m in Florida now", "I\'ll be in Miami for the '
                        'next two weeks", "just landed in London".'
                    ),
                    "input_schema": {
                        "type": "object",
                        "properties": {
                            "is_location_override": {
                                "type": "boolean",
                                "description": "True only if this message is asking to change the Shabbat sun-time location and/or the app's active location/timezone.",
                            },
                            "kind": {
                                "type": "string",
                                "enum": ["shabbat", "travel"],
                                "description": "Required if is_location_override is true. See above for how to tell them apart.",
                            },
                            "place": {
                                "type": "string",
                                "description": "Required if is_location_override is true. The place name to geocode, e.g. 'Djerba', 'Miami, FL'.",
                            },
                        },
                        "required": ["is_location_override"],
                    },
                }
            ],
            tool_choice={"type": "tool", "name": "set_location_override"},
            messages=[{"role": "user", "content": text}],
        )
        for block in response.content:
            if block.type == "tool_use":
                result = block.input
                if not result.get("is_location_override") or not result.get("place"):
                    return None
                return {"kind": result.get("kind", "travel"), "place": result["place"]}
        return None

    async def estimate_food(self, text: str, correction: str = "") -> dict | None:
        """Itemise a described meal and estimate per-item + total nutrition from knowledge.

        Estimates macros for ordinary descriptions like "lasagna and a side salad" from
        general knowledge — no per-item values required from the user. The estimate is
        approximate and meant to be confirmed/adjusted by the user before logging.
        `correction` carries the user's portion fixes on a re-estimate. Returns
        {"items": [...], "total": {...}} or None if nothing usable was parsed.
        """
        client = anthropic.AsyncAnthropic()
        user = f"Meal: {text}"
        if correction:
            user += (
                f"\n\nThe user corrected the previous estimate: {correction}\n"
                "Re-estimate the whole meal taking the correction into account."
            )
        response = await client.messages.create(
            model="claude-haiku-4-5-20251001",
            max_tokens=512,
            tools=[
                {
                    "name": "estimate_meal",
                    "description": (
                        "Break a described meal into its component food items and estimate "
                        "nutrition for each from general knowledge."
                    ),
                    "input_schema": {
                        "type": "object",
                        "properties": {
                            "items": {
                                "type": "array",
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "name": {"type": "string"},
                                        "portion": {
                                            "type": "string",
                                            "description": "Estimated portion, e.g. '~300g' or '1 cup'. Use the user's quantity if given, else a typical serving.",
                                        },
                                        "kcal": {"type": "number"},
                                        "protein_g": {"type": "number"},
                                        "fat_g": {"type": "number"},
                                        "carbs_g": {"type": "number"},
                                    },
                                    "required": [
                                        "name",
                                        "portion",
                                        "kcal",
                                        "protein_g",
                                    ],
                                },
                            }
                        },
                        "required": ["items"],
                    },
                }
            ],
            tool_choice={"type": "tool", "name": "estimate_meal"},
            system=(
                "Estimate the nutrition of a described meal. Split it into its component food "
                "items. For each item give a realistic portion (honour any quantity/weight the "
                "user stated; otherwise assume a typical serving) and estimate kcal, protein, "
                "fat, and carbs for that portion from general nutritional knowledge. Estimates "
                "are approximate — that is expected and fine."
            ),
            messages=[{"role": "user", "content": user}],
        )
        for block in response.content:
            if block.type == "tool_use":
                items = block.input.get("items", [])
                if not items:
                    return None
                total = {
                    "kcal": round(sum(i.get("kcal", 0) for i in items)),
                    "protein_g": round(sum(i.get("protein_g", 0) for i in items), 1),
                    "fat_g": round(sum(i.get("fat_g", 0) for i in items), 1),
                    "carbs_g": round(sum(i.get("carbs_g", 0) for i in items), 1),
                }
                return {"items": items, "total": total}
        return None

    async def estimate_food_from_image(
        self, image_bytes: bytes, media_type: str = "image/jpeg", hint: str = ""
    ) -> dict | None:
        """Estimate a meal's nutrition from a photo (+ an optional caption hint).

        Same {items, total} shape as estimate_food, so the photo path reuses the food
        confirm/adjust UI. Reads a visible nutrition label if there is one, otherwise
        identifies the food and estimates from general knowledge. None if no food is found.
        The tool schema mirrors estimate_food deliberately (kept separate so the working
        text path is untouched).
        """
        import base64

        client = anthropic.AsyncAnthropic()
        b64 = base64.standard_b64encode(image_bytes).decode("ascii")
        prompt = "Estimate the nutrition of the food in this photo."
        if hint:
            prompt += (
                f" The user says: {hint}. If that states a quantity or weight, trust "
                "it over your own visual read of portion size."
            )
        prompt += (
            " If a nutrition label is visible, read it; otherwise identify the food and "
            "estimate from general knowledge. To judge portion size, look for scale "
            "references actually in the photo — the size of the plate/bowl/cup/glass "
            "against standard dinnerware (~26-28cm dinner plate, ~15cm side plate, "
            "~350ml mug, ~250ml glass), cutlery, a hand, or packaging with a printed "
            "size/weight — rather than defaulting to a generic 'typical serving'. State "
            "each portion as the concrete quantity that scale reference implies (e.g. "
            "'~180g', '~300ml'), not a textbook serving size, and let that quantity "
            "drive the kcal/macro numbers. Split the meal into component items. If "
            "there is no food in the image, return no items."
        )
        response = await client.messages.create(
            model="claude-haiku-4-5-20251001",
            max_tokens=512,
            tools=[
                {
                    "name": "estimate_meal",
                    "description": "Estimate nutrition for the food shown in an image.",
                    "input_schema": {
                        "type": "object",
                        "properties": {
                            "items": {
                                "type": "array",
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "name": {"type": "string"},
                                        "portion": {
                                            "type": "string",
                                            "description": "Estimated portion, e.g. '~330ml' or '1 bottle'.",
                                        },
                                        "kcal": {"type": "number"},
                                        "protein_g": {"type": "number"},
                                        "fat_g": {"type": "number"},
                                        "carbs_g": {"type": "number"},
                                    },
                                    "required": [
                                        "name",
                                        "portion",
                                        "kcal",
                                        "protein_g",
                                    ],
                                },
                            }
                        },
                        "required": ["items"],
                    },
                }
            ],
            tool_choice={"type": "tool", "name": "estimate_meal"},
            system=(
                "Estimate the nutrition of food shown in a photo. Prefer reading a visible "
                "nutrition label; otherwise identify the food and estimate kcal/protein/fat/"
                "carbs per item from general knowledge, calibrating portion size against "
                "scale references visible in the photo (dinnerware, cutlery, hands, "
                "packaging) rather than assuming a typical serving. Estimates are "
                "approximate — fine."
            ),
            messages=[
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "image",
                            "source": {
                                "type": "base64",
                                "media_type": media_type,
                                "data": b64,
                            },
                        },
                        {"type": "text", "text": prompt},
                    ],
                }
            ],
        )
        for block in response.content:
            if block.type == "tool_use":
                items = block.input.get("items", [])
                if not items:
                    return None
                total = {
                    "kcal": round(sum(i.get("kcal", 0) for i in items)),
                    "protein_g": round(sum(i.get("protein_g", 0) for i in items), 1),
                    "fat_g": round(sum(i.get("fat_g", 0) for i in items), 1),
                    "carbs_g": round(sum(i.get("carbs_g", 0) for i in items), 1),
                }
                return {"items": items, "total": total}
        return None

    async def evaluate_hypothesis(self, text: str) -> dict:
        """Turn a hypothesis into a runnable test: a sharp restatement, confirm/falsify
        conditions, and the metrics/habits to track. Terse by design — the user reads a
        summary and the test setup, not an essay.

        Returns a dict with:
          - restatement: str — the hypothesis sharpened to one sentence
          - confirm_if: str — what would confirm it (short phrase)
          - falsify_if: str — what would falsify it (short phrase)
          - current_read: str — what existing data already shows, if enough of it
            exists to say anything (empty string otherwise)
          - metrics: list of {"key": str, "description": str}
          - habits: list of str — habit names to watch
          - follow_up_days: int — days until check-in
          - follow_up_date: str (YYYY-MM-DD)
          - follow_up_note: str
        """
        client = anthropic.AsyncAnthropic(max_retries=2)
        today = date.today().isoformat()
        taxonomy_text = self._known_taxonomy_block()

        # Many hypotheses aren't actually new — they're about something already
        # being logged (the voice-affect case: affect_features + self_mood_rating
        # already exist and already pair up, and mine_logs.py already computes
        # that correlation). Check existing data with the same SQL/report
        # planning mechanism feedback() uses before treating this as a test that
        # starts from zero.
        plan = await self._plan_feedback_queries(client, text)
        existing_data_text = self._run_feedback_queries(plan["queries"])
        report_text = self._run_feedback_reports(plan["reports"])
        if report_text:
            existing_data_text = (
                f"{existing_data_text}\n\n{report_text}"
                if existing_data_text
                else report_text
            )

        response = await client.messages.create(
            model=self.model,
            max_tokens=600,
            system=[
                {
                    "type": "text",
                    "text": (
                        "You turn the user's hypothesis into a runnable test. Call "
                        "setup_hypothesis_tracking. Be terse — the user reads the test setup, "
                        "not prose. No preamble, no narrative, no advice.\n\n"
                        "- restatement: sharpen the hypothesis to ONE sentence.\n"
                        "- confirm_if / falsify_if: a short phrase each, not a paragraph.\n"
                        "- current_read: if the existing data below already lets you say "
                        "something about this hypothesis RIGHT NOW, state it in 1-2 terse "
                        "sentences with actual numbers (a count, a correlation, a trend). "
                        "Empty string if there genuinely isn't enough existing data yet — "
                        "never speculate or pad this out.\n"
                        "- metrics: 1-2 max, only what's genuinely measurable AND not "
                        "already covered by current_read/existing data. Keys are short "
                        "snake_case (e.g. shami_cards, prep_hours). description = what/when "
                        "to log, terse.\n"
                        "- habits: only existing/new habits genuinely relevant as signals; "
                        "often none.\n"
                        "- follow-up in 14-21 days.\n\n"
                        + taxonomy_text
                        + "\n\nBefore proposing a new metric, check whether the hypothesis "
                        "is actually already measurable with something already tracked "
                        "above, or with the existing data provided below — if so, say so "
                        "plainly in current_read/confirm_if and reuse the EXISTING key "
                        "rather than inventing a new one that duplicates hand-logging "
                        "something already captured automatically."
                    ),
                    "cache_control": {"type": "ephemeral"},
                },
                {
                    "type": "text",
                    "text": self._context_block(),
                    "cache_control": {"type": "ephemeral"},
                },
            ],
            tools=[
                {
                    "name": "setup_hypothesis_tracking",
                    "description": "Structure the hypothesis evaluation with narrative and tracking actions",
                    "input_schema": {
                        "type": "object",
                        "properties": {
                            "restatement": {
                                "type": "string",
                                "description": "The hypothesis sharpened to one sentence",
                            },
                            "confirm_if": {
                                "type": "string",
                                "description": "What would confirm it — short phrase",
                            },
                            "falsify_if": {
                                "type": "string",
                                "description": "What would falsify it — short phrase",
                            },
                            "current_read": {
                                "type": "string",
                                "description": (
                                    "What existing data already shows about this "
                                    "hypothesis, with real numbers. Empty string if "
                                    "there isn't enough existing data yet."
                                ),
                            },
                            "metrics": {
                                "type": "array",
                                "description": "Metric keys to track. 1-2 max.",
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "key": {
                                            "type": "string",
                                            "description": "Short snake_case key, e.g. shami_cards",
                                        },
                                        "description": {
                                            "type": "string",
                                            "description": "What to log and when",
                                        },
                                    },
                                    "required": ["key", "description"],
                                },
                            },
                            "habits": {
                                "type": "array",
                                "description": "Existing or new habit names to watch as signals",
                                "items": {"type": "string"},
                            },
                            "follow_up_days": {
                                "type": "integer",
                                "description": "Days until a follow-up check-in reminder (typically 14-21)",
                            },
                            "follow_up_note": {
                                "type": "string",
                                "description": "What to check at the follow-up — 1 sentence",
                            },
                        },
                        "required": [
                            "restatement",
                            "confirm_if",
                            "falsify_if",
                            "current_read",
                            "metrics",
                            "follow_up_days",
                            "follow_up_note",
                        ],
                    },
                }
            ],
            tool_choice={"type": "tool", "name": "setup_hypothesis_tracking"},
            messages=[
                {
                    "role": "user",
                    "content": (
                        f"Today is {today}. Hypothesis: {text}"
                        + (
                            f"\n\nExisting logged data relevant to this hypothesis:\n{existing_data_text}"
                            if existing_data_text
                            else ""
                        )
                    ),
                }
            ],
        )

        for block in response.content:
            if block.type == "tool_use":
                d = block.input
                follow_up_date = (
                    date.today() + timedelta(days=d["follow_up_days"])
                ).isoformat()
                return {
                    "restatement": d["restatement"],
                    "confirm_if": d["confirm_if"],
                    "falsify_if": d["falsify_if"],
                    "current_read": d.get("current_read", ""),
                    "metrics": d.get("metrics", []),
                    "habits": d.get("habits", []),
                    "follow_up_days": d["follow_up_days"],
                    "follow_up_date": follow_up_date,
                    "follow_up_note": d["follow_up_note"],
                }

        return {
            "restatement": text,
            "confirm_if": "",
            "falsify_if": "",
            "current_read": "",
            "metrics": [],
            "habits": [],
            "follow_up_days": 14,
            "follow_up_date": "",
            "follow_up_note": "",
        }

    def _completion_history(self, days: int = 14) -> str:
        from collections import defaultdict

        counts: dict = defaultdict(lambda: {"done": 0, "missed": 0, "total": 0})
        for i in range(1, days + 1):
            d = date.today() - timedelta(days=i)
            path = Path(self.logs.log_dir) / f"{d}-agenda.json"
            if not path.exists():
                continue
            try:
                data = json.loads(path.read_text())
                for item in data.get("items", []):
                    key = item["text"].lower()[:60]
                    counts[key]["total"] += 1
                    if item["status"] in ("done", "missed"):
                        counts[key][item["status"]] += 1
            except Exception:
                pass

        lines = [
            f'- "{text}": done {c["done"]}/{c["total"]}, missed {c["missed"]}/{c["total"]}'
            for text, c in sorted(counts.items(), key=lambda x: -x[1]["total"])
            if c["total"] >= 2
        ]
        return ("Completion history:\n" + "\n".join(lines)) if lines else ""

    def _read_daily_digests(self, days: int = 7) -> str:
        # Read saved *-daily.md files from the past `days` days.
        # These are the nightly end-of-day digests — structured narratives that replace
        # raw log dumps in the weekly digest prompt.
        digest_dir = self.context.dir / "digests"
        sections = []
        for i in range(days, -1, -1):
            d = date.today() - timedelta(days=i)
            path = digest_dir / f"{d}-daily.md"
            if not path.exists():
                continue
            text = path.read_text().strip()
            # Strip YAML frontmatter
            if text.startswith("---"):
                parts = text.split("---", 2)
                text = parts[2].strip() if len(parts) >= 3 else text
            if text:
                sections.append(f"### {d}\n{text}")
        return "\n\n".join(sections)
