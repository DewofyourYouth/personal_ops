"""Append-only write layer behind the MCP write tools (Phase 3).

Every method here adds rows; none updates or deletes one. Corrections and
retractions are events that readers overlay (Database.effective_entries), a
plan is superseded by a later plan, and a task's status is its latest event.
Every write is stamped `source="claude"`, so everything the assistant wrote is
one query away: `WHERE source = 'claude'`.

Validation is deterministic and lives here, not in the model: a bad call raises
WriteError naming the field and what is allowed, which the MCP server returns
to the model as a fixable tool error.

No MCP, Telegram or LLM imports, so it is testable on its own.
"""

from __future__ import annotations

import json
from datetime import date, datetime, time, timedelta
from typing import Any

import guardrails as gr
from agenda import Agenda
from food_format import estimate_total, food_log_content
from food_registry import FoodRegistry
from domains import Domain, DomainConfigError, load_domains
from location import current_tz
from logs import Logs
from ops_queries import QueryError
from tags import TAGS
from task_due import describe_due
from inbox import Inbox
from projects import ProjectWriter
from tasks import TaskDue, TaskError, TaskWriter

SOURCE = "claude"

# Habits are owned by Habitify (a local log would drift from it); everything
# else in the taxonomy can be written.
WRITABLE_TAGS = tuple(t.name for t in TAGS if t.name != "habit")
OVERRIDE_ACTIONS = ("skipped", "deferred", "replaced", "added", "done_differently")

MAX_CONTENT = 4000
MAX_PLAN_ITEMS = 30
MAX_PLAN_AHEAD_DAYS = 60
MAX_BACKDATE_DAYS = 30


class WriteError(QueryError):
    """A write the model can fix by changing its arguments."""


def _text(value: str | None, field: str, max_len: int = MAX_CONTENT) -> str:
    v = (value or "").strip()
    if not v:
        raise WriteError(f"{field} is empty.")
    if len(v) > max_len:
        raise WriteError(f"{field} is {len(v)} characters; the maximum is {max_len}.")
    return v


def _reason(value: str | None) -> str:
    v = (value or "").strip()
    if len(v) < 3:
        raise WriteError(
            "reason is required: say in a few words why (e.g. 'user said it was "
            "a task, not a note')."
        )
    return _text(v, "reason", 500)


def _tag(value: str) -> str:
    t = (value or "").strip().lstrip("#").lower()
    if t == "habit":
        raise WriteError(
            "Habits can't be logged here: Habitify owns them. Ask the user to tick "
            "it in Habitify or send 'habit: <name>' in Telegram."
        )
    if t not in WRITABLE_TAGS:
        raise WriteError(
            f"Unknown tag {value!r}. Use one of: {', '.join(WRITABLE_TAGS)}."
        )
    return t


class OpsWrites:
    def __init__(
        self,
        logs: Logs,
        agenda: Agenda,
        today: date | None = None,
        domains: dict[str, Domain] | None = None,
    ) -> None:
        """`today` pins the date for tests; by default it is today in the active
        location's timezone. `domains` pins the domain definitions for tests;
        by default ops/domains.json is read on each guardrail write."""
        self._domains = domains
        self.logs = logs
        self.db = logs.db
        self.agenda = agenda
        self.task_due = TaskDue(logs)
        self._today = today
        self.tasks = TaskWriter(logs, today)
        self.projects = ProjectWriter(logs, today)
        self.inbox = Inbox(logs, today)

    def today(self) -> date:
        return self._today or datetime.now(current_tz()).date()

    def _date(self, value: str | None, field: str) -> date:
        v = (value or "today").strip().lower()
        match v:
            case "today":
                return self.today()
            case "yesterday":
                return self.today() - timedelta(days=1)
            case "tomorrow":
                return self.today() + timedelta(days=1)
        try:
            return date.fromisoformat(v)
        except ValueError:
            raise WriteError(
                f"{field}={value!r} is not a date. Use YYYY-MM-DD, 'today', "
                "'yesterday' or 'tomorrow'."
            ) from None

    @staticmethod
    def _uid(kind: str, idempotency_key: str | None) -> str | None:
        if idempotency_key is None:
            return None
        key = idempotency_key.strip()
        if not 1 <= len(key) <= 100:
            raise WriteError("idempotency_key must be 1–100 characters.")
        return f"{SOURCE}:{kind}:{key}"

    def _effective_entry(self, entry_id: int) -> dict | None:
        row = self.db.raw_entry_by_id(entry_id)
        if row is None:
            return None
        eff = self.db.effective_entries([row])
        return eff[0] if eff else {**dict(row), "retracted": True}

    @staticmethod
    def _entry_out(e: dict) -> dict[str, Any]:
        out = {k: e[k] for k in ("id", "ts", "date", "tag", "content") if k in e}
        out["source"] = e.get("source", "telegram")
        for flag in ("corrected", "retracted"):
            if e.get(flag):
                out[flag] = True
        return out

    # --- log_entry / add_task ---

    def log_entry(
        self,
        tag: str,
        content: str,
        day: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        tag = _tag(tag)
        if tag == "food":
            raise WriteError(
                "Log food with log_food, passing your macro estimate per item, "
                "so it counts in /foodlog and /macros."
            )
        content = _text(content, "content")
        d = self._date(day, "date")
        today = self.today()
        if d > today:
            raise WriteError(
                f"date {d} is in the future. Entries record what happened; for "
                "something to do later use add_task with a due date."
            )
        if (today - d).days > MAX_BACKDATE_DAYS:
            raise WriteError(f"date {d} is more than {MAX_BACKDATE_DAYS} days ago.")

        uid = self._uid("entry", idempotency_key)
        if uid and (existing := self.db.entry_by_uid(uid)):
            return {"entry": self._entry_out(dict(existing)), "duplicate": True}

        extra: dict[str, Any] = {}
        due = None
        if tag == "task" and d == today:
            due = self.task_due.due_for(content, today)
            if due:
                extra["due"] = due.isoformat()
        # A backdated entry is stamped at noon of that day, like the bot's /backdate.
        when = None if d == today else datetime.combine(d, time(12), current_tz())
        entry_id = self.logs.write(
            tag, content, extra=extra or None, when=when, source=SOURCE, uid=uid
        )
        assert entry_id is not None  # only metrics return None
        out: dict[str, Any] = {
            "entry": self._entry_out(dict(self.db.entry_by_id(entry_id))),
            "duplicate": False,
        }
        if due:
            out["due"] = due.isoformat()
            out["scheduled"] = (
                "on today's agenda"
                if due == today
                else f"queued for {describe_due(due, today)}"
            )
        return out

    def log_food(
        self,
        description: str,
        items: list[dict[str, Any]],
        day: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        description = _text(description, "description", 500)
        if not items:
            raise WriteError("items is empty: give at least one item with an estimate.")
        if len(items) > 30:
            raise WriteError("items has more than 30 entries.")
        d = self._date(day, "date")
        today = self.today()
        if d > today or (today - d).days > MAX_BACKDATE_DAYS:
            raise WriteError(
                f"date {d} must be today or up to {MAX_BACKDATE_DAYS} days back."
            )
        uid = self._uid("entry", idempotency_key)
        if uid and (existing := self.db.entry_by_uid(uid)):
            return {"entry": self._entry_out(dict(existing)), "duplicate": True}

        registry = FoodRegistry(self.db)
        clean: list[dict[str, Any]] = []
        from_registry: list[str] = []
        for n, item in enumerate(items, 1):
            name = _text(str(item.get("name") or ""), f"items[{n}].name", 200)
            try:
                servings = float(item.get("servings") or 1)
            except (TypeError, ValueError):
                raise WriteError(f"items[{n}].servings is not a number.") from None
            hit = registry.lookup(name)
            if hit and hit["exact"]:
                # The user's saved numbers beat a fresh guess (as in Telegram).
                from_registry.append(name)
                clean.append(
                    {
                        "name": hit["alias"],
                        "portion": item.get("portion") or hit.get("serving_note") or "",
                        **{
                            k: hit[k] * servings
                            for k in ("kcal", "protein_g", "fat_g", "carbs_g")
                        },
                    }
                )
                continue
            macros = {}
            for k in ("kcal", "protein_g", "fat_g", "carbs_g"):
                try:
                    v = float(item[k])
                except (KeyError, TypeError, ValueError):
                    raise WriteError(
                        f"items[{n}].{k} is missing or not a number: estimate it."
                    ) from None
                if not 0 <= v <= 5000:
                    raise WriteError(f"items[{n}].{k}={v} is out of range.")
                macros[k] = v * servings
            clean.append(
                {"name": name, "portion": str(item.get("portion") or ""), **macros}
            )

        estimate = {"items": clean, "total": estimate_total(clean)}
        content = food_log_content(description, estimate)
        when = None if d == today else datetime.combine(d, time(12), current_tz())
        entry_id = self.logs.write("food", content, when=when, source=SOURCE, uid=uid)
        assert entry_id is not None  # only metrics return None
        return {
            "entry": self._entry_out(dict(self.db.entry_by_id(entry_id))),
            "total": estimate["total"],
            "duplicate": False,
            "assumptions": {
                "estimate": "macros are the caller's estimate, stored as given; "
                "they're approximate",
                "registry": "items matching the user's saved food defaults "
                "exactly use the saved numbers × servings instead of the estimate",
                "from_registry": from_registry,
                "counted_in": "/foodlog, /macros and the daily food summary",
            },
        }

    def add_task(
        self,
        text: str,
        due: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        text = _text(text, "text", 500)
        today = self.today()
        uid = self._uid("entry", idempotency_key)
        if uid and (existing := self.db.entry_by_uid(uid)):
            return {"task_id": f"entry:{existing['id']}", "duplicate": True}

        if due is None:
            due_date = self.task_due.due_for(text, today)
        else:
            due_date = self._date(due, "due")
            if due_date < today:
                raise WriteError(f"due {due_date} is in the past.")
        extra = {"due": due_date.isoformat()} if due_date else None
        entry_id = self.logs.write("task", text, extra=extra, source=SOURCE, uid=uid)
        out: dict[str, Any] = {
            "task_id": f"entry:{entry_id}",
            "text": text,
            "status": "open",
            "duplicate": False,
        }
        if due_date:
            out["due"] = due_date.isoformat()
            out["scheduled"] = (
                "on today's agenda"
                if due_date == today
                else f"due {describe_due(due_date, today)}; Telegram sends it as 'Due today' that morning"
            )
        return out

    # --- record_correction ---

    def record_correction(
        self,
        entry_id: int,
        reason: str,
        tag: str | None = None,
        content: str | None = None,
        retract: bool = False,
    ) -> dict[str, Any]:
        reason = _reason(reason)
        current = self._effective_entry(entry_id)
        if current is None:
            raise WriteError(f"No entry with id {entry_id}. Get ids from get_entries.")
        fields: dict[str, str] = {}
        if retract:
            if tag is not None or content is not None:
                raise WriteError(
                    "Pass either retract=true or a corrected tag/content, not both."
                )
            if current.get("retracted"):
                raise WriteError(f"Entry {entry_id} is already retracted.")
            op = "retract"
        else:
            if tag is not None:
                fields["tag"] = _tag(tag)
            if content is not None:
                fields["content"] = _text(content, "content")
            if not fields:
                raise WriteError(
                    "Nothing to correct: pass tag and/or content, or retract=true."
                )
            if not current.get("retracted") and all(
                current.get(k) == v for k, v in fields.items()
            ):
                raise WriteError(f"Entry {entry_id} already has those values.")
            op = "correct"

        if op == "retract":
            self.logs.retract_entry(entry_id, reason, source=SOURCE)
        else:
            self.logs.correct_entry(entry_id, fields, reason, source=SOURCE)
        # A tag change is also classifier training data, like a Reclassify tap.
        if "tag" in fields and fields["tag"] != current.get("tag"):
            self.logs.log_label_event(
                entry_id, "reclassify", current["tag"], fields["tag"], source=SOURCE
            )
        after = self._effective_entry(entry_id)
        assert after is not None
        return {"op": op, "entry": self._entry_out(after)}

    # --- plans ---

    def commit_plan(
        self, items: list[str], day: str | None = None, note: str = ""
    ) -> dict[str, Any]:
        d = self._date(day, "date")
        today = self.today()
        if d < today:
            raise WriteError(f"date {d} is in the past; plans are for today or later.")
        if (d - today).days > MAX_PLAN_AHEAD_DAYS:
            raise WriteError(f"date {d} is more than {MAX_PLAN_AHEAD_DAYS} days ahead.")
        if not items:
            raise WriteError("items is empty: a plan needs at least one item.")
        if len(items) > MAX_PLAN_ITEMS:
            raise WriteError(f"{len(items)} items; the maximum is {MAX_PLAN_ITEMS}.")
        clean = [_text(i, f"items[{n}]", 200) for n, i in enumerate(items)]
        note = (note or "").strip()[:1000]

        record = self.logs.append_event(
            "plan",
            {
                "date": d.isoformat(),
                "items": json.dumps(clean, ensure_ascii=False),
                "note": note,
                "source": SOURCE,
            },
        )
        added = self.agenda.add(clean, d, source=SOURCE)
        if d == today:
            if added:
                self.agenda.write_to_markdown(added)
            delivered = "added to today's agenda (visible in Telegram /agenda)"
        else:
            delivered = (
                f"tasks due {d}; Telegram sends them as 'Due today' that morning"
            )
        superseded = self.db.query(
            "SELECT id FROM plans WHERE date = ? AND id < ? ORDER BY id",
            (d.isoformat(), record["id"]),
        )
        return {
            "plan_id": record["id"],
            "date": d.isoformat(),
            "items": clean,
            "agenda": delivered,
            "supersedes_plan_ids": [r["id"] for r in superseded],
        }

    def record_override(
        self,
        item: str,
        action: str,
        reason: str,
        day: str | None = None,
    ) -> dict[str, Any]:
        d = self._date(day, "date")
        if action not in OVERRIDE_ACTIONS:
            raise WriteError(
                f"Unknown action {action!r}. Use one of: {', '.join(OVERRIDE_ACTIONS)}."
            )
        reason = _reason(reason)
        item = _text(item, "item", 200)
        plans = self.db.query(
            "SELECT id, items FROM plans WHERE date = ? ORDER BY id DESC LIMIT 1",
            (d.isoformat(),),
        )
        if not plans:
            raise WriteError(f"No plan committed for {d}. Use commit_plan first.")
        plan = plans[0]
        plan_items = json.loads(plan["items"])
        if action != "added":
            match = [p for p in plan_items if p.strip().lower() == item.lower()]
            if not match:
                raise WriteError(
                    f"{item!r} is not in the plan for {d}. Plan items: "
                    + "; ".join(plan_items)
                    + ". Use action='added' for something that wasn't planned."
                )
            item = match[0]
        record = self.logs.append_event(
            "plan_override",
            {
                "plan_id": plan["id"],
                "item": item,
                "action": action,
                "reason": reason,
                "source": SOURCE,
            },
        )
        return {
            "override_id": record["id"],
            "plan_id": plan["id"],
            "item": item,
            "action": action,
        }

    # --- set_task_status ---

    def _task_id(self, task_id: str) -> str:
        """Validate the id shape; agenda:/backlog: ids get a specific answer."""
        kind, _, rest = (task_id or "").partition(":")
        match kind:
            case "entry" if rest.isdigit():
                return task_id
            case "agenda":
                raise WriteError(
                    "agenda:… ids are past days' agenda files, kept as history "
                    "and read-only. Today's agenda items are tasks: use their "
                    "entry:N id from list_tasks."
                )
            case "backlog":
                raise WriteError(
                    "Backlog items can't be changed from here yet; use /backlog in Telegram."
                )
            case _:
                raise WriteError(
                    f"Bad task_id {task_id!r}; use an id from list_tasks (entry:N)."
                )

    def _task_write(
        self, fn, task_id: str, *args, assumption: str = ""
    ) -> dict[str, Any]:
        try:
            task = fn(self._task_id(task_id), *args, source=SOURCE)
        except TaskError as e:
            raise WriteError(str(e)) from None
        return {
            "task_id": task.id,
            "task": task.as_dict(),
            "assumptions": {
                "append_only": "one task event was added; the task's earlier "
                "state stays in its history",
                **({"this_write": assumption} if assumption else {}),
            },
        }

    def set_task_status(
        self, task_id: str, status: str, note: str = ""
    ) -> dict[str, Any]:
        out = self._task_write(
            self.tasks.set_status, task_id, status, (note or "").strip()
        )
        return {**out, "status": out["task"]["status"]}

    def complete_task(
        self,
        task_id: str,
        outcome: str = "",
        next_step: str = "",
        next_due: str | None = None,
    ) -> dict[str, Any]:
        due = self._date(next_due, "next_due") if next_due else None
        if due and due < self.today():
            raise WriteError(f"next_due {due} is in the past.")
        try:
            done, nxt = self.tasks.complete(
                self._task_id(task_id), outcome, next_step, due, source=SOURCE
            )
        except TaskError as e:
            raise WriteError(str(e)) from None
        return {
            "task_id": done.id,
            "task": done.as_dict(),
            "next_task": nxt.as_dict() if nxt else None,
            "assumptions": {
                "append_only": "one status event (done, with the outcome as its "
                "note) and, with a next step, one new #task entry",
                "next_due": "next_due if given, else a day named in next_step, "
                "else undated",
            },
        }

    def reschedule_task(self, task_id: str, due: str | None) -> dict[str, Any]:
        due_date = None if due in (None, "", "none") else self._date(due, "due")
        if due_date and due_date < self.today():
            raise WriteError(f"due {due_date} is in the past.")
        return self._task_write(
            self.tasks.reschedule,
            task_id,
            due_date,
            assumption="a reschedule is not counted as a deferral; "
            "use defer_task for 'not today'",
        )

    def defer_task(
        self, task_id: str, until: str | None = None, reason: str = ""
    ) -> dict[str, Any]:
        until_date = self._date(until, "until") if until else None
        return self._task_write(
            self.tasks.defer,
            task_id,
            until_date,
            reason or "",
            assumption="until defaults to tomorrow; every defer adds 1 to "
            "the task's deferrals count",
        )

    def drop_task(self, task_id: str, reason: str) -> dict[str, Any]:
        return self._task_write(self.tasks.drop, task_id, reason)

    def add_task_note(self, task_id: str, text: str) -> dict[str, Any]:
        return self._task_write(self.tasks.add_note, task_id, text)

    def block_task(
        self, task_id: str, waiting_on: str, nudge_after: str | None = None
    ) -> dict[str, Any]:
        nudge = self._date(nudge_after, "nudge_after") if nudge_after else None
        return self._task_write(
            self.tasks.block,
            task_id,
            waiting_on,
            nudge,
            assumption="a blocked task is off the agenda; Telegram nudges at "
            "09:00 from nudge_after (default in 3 days) until it's unblocked",
        )

    def set_task_repeat(self, task_id: str, every: str) -> dict[str, Any]:
        return self._task_write(
            self.tasks.set_repeat,
            task_id,
            every,
            assumption="the next instance is created when this one is marked "
            "done or missed (a new task, due by the rule); dropping an instance "
            "ends the series; an undated task was given today (or the named "
            "weekday) as its first due date",
        )

    def set_task_time(self, task_id: str, at: str) -> dict[str, Any]:
        return self._task_write(
            self.tasks.set_at,
            task_id,
            at,
            assumption="Telegram sends the task at that time on each day it's "
            "on the agenda and still open (once a day, within 2 hours; not on "
            "Shabbat). 'bedtime' follows the OPS_BEDTIME setting. An undated "
            "task was made due today",
        )

    def unblock_task(self, task_id: str, note: str = "") -> dict[str, Any]:
        return self._task_write(
            self.tasks.unblock,
            task_id,
            note or "",
            assumption="an unblocked task is due today and listed first on the agenda",
        )

    def link_note(self, task_id: str, note_id: str) -> dict[str, Any]:
        kind, _, rest = (note_id or "").partition(":")
        if kind != "entry" or not rest.isdigit():
            raise WriteError(f"Bad note_id {note_id!r}; expected entry:<number>.")
        return self._task_write(
            self.tasks.link_note,
            task_id,
            int(rest),
            assumption="linking the same note twice is a no-op; the note "
            "shows its current (corrected) text",
        )

    # --- inbox (tasks plan, commit 6) ---

    def capture(self, text: str) -> dict[str, Any]:
        try:
            entry_id = self.inbox.capture(_text(text, "text"), source=SOURCE)
        except TaskError as e:
            raise WriteError(str(e)) from None
        return {
            "entry_id": f"entry:{entry_id}",
            "assumptions": {
                "inbox": "captured as #inbox: not classified, not scheduled; "
                "it waits for triage_inbox or the weekly review"
            },
        }

    def triage_inbox(
        self,
        entry_id: str,
        disposition: str,
        due: str | None = None,
        reason: str = "",
        project: str = "",
    ) -> dict[str, Any]:
        kind, _, rest = (entry_id or "").partition(":")
        if kind != "entry" or not rest.isdigit():
            raise WriteError(f"Bad entry_id {entry_id!r}; expected entry:<number>.")
        due_date = self._date(due, "due") if due else None
        try:
            outcome = self.inbox.triage(
                int(rest),
                disposition,
                due=due_date,
                reason=reason or "",
                project=project or "",
                source=SOURCE,
            )
        except TaskError as e:
            raise WriteError(str(e)) from None
        return {
            "entry_id": entry_id,
            "result": outcome,
            "assumptions": {
                "append_only": "an entry correction (tag change) or, for drop, "
                "a retraction; the original stays in the log",
                "due": "for task/someday/project: `due` if given, else a day "
                "named in the text, else undated",
            },
        }

    # --- projects (tasks plan, commit 5) ---

    def _project_write(self, fn, *args) -> dict[str, Any]:
        try:
            p = fn(*args, source=SOURCE)
        except TaskError as e:
            raise WriteError(str(e)) from None
        return {
            "project": p.as_dict(),
            "assumptions": {
                "append_only": "project events are added, never edited",
                "one_next_action": "setting a next action replaces the "
                "previous one; finishing it with a next step (complete_task) "
                "moves the project on by itself",
            },
        }

    def create_project(
        self, name: str, outcome: str, next_action: str
    ) -> dict[str, Any]:
        return self._project_write(self.projects.create, name, outcome, next_action)

    def set_next_action(self, project: str, next_action: str) -> dict[str, Any]:
        return self._project_write(self.projects.set_next_action, project, next_action)

    def set_project_status(
        self, project: str, status: str, reason: str = ""
    ) -> dict[str, Any]:
        return self._project_write(
            self.projects.set_status, project, status, reason or ""
        )

    def create_content(
        self, title: str, site: str = "", next_action: str = "", outcome: str = ""
    ) -> dict[str, Any]:
        def create(*, source: str):
            return self.projects.create(
                title, outcome, next_action, source=source, kind="content", site=site
            )

        return self._project_write(create)

    def set_content_stage(
        self, content: str, stage: str, url: str = ""
    ) -> dict[str, Any]:
        return self._project_write(self.projects.set_stage, content, stage, url or "")

    def add_project_note(
        self, project: str, text: str = "", note_id: int | None = None
    ) -> dict[str, Any]:
        if bool((text or "").strip()) == (note_id is not None):
            raise WriteError(
                "Pass either text (a new note) or note_id (an existing #note)."
            )
        if note_id is not None:
            return self._project_write(self.projects.link_note, project, note_id)
        return self._project_write(self.projects.add_note, project, text)

    # --- guardrails (Phase 4) ---

    def _domain_defs(self) -> dict[str, Domain]:
        if self._domains is not None:
            return self._domains
        try:
            return load_domains()
        except DomainConfigError as exc:
            raise WriteError(f"ops/domains.json: {exc}") from None

    def _guardrail_state(self) -> dict[str, dict[str, Any]]:
        return gr.fold_events(
            self.db.query("SELECT * FROM guardrail_events ORDER BY id")
        )

    def _rule(self, rule: Any) -> dict[str, Any]:
        try:
            return gr.validate_rule(rule, self._domain_defs())
        except gr.RuleError as exc:
            raise WriteError(str(exc)) from None

    def _guardrail_event(
        self,
        gid: str,
        op: str,
        rule: dict[str, Any] | None,
        statement: str,
        reason: str,
    ) -> None:
        self.logs.append_event(
            "guardrail_event",
            {
                "guardrail_id": gid,
                "op": op,
                "rule": json.dumps(rule) if rule is not None else None,
                "statement": statement,
                "reason": reason,
                "source": SOURCE,
            },
        )

    def _guardrail_out(self, gid: str) -> dict[str, Any]:
        g = self._guardrail_state()[gid]
        return {
            "id": gid,
            "statement": g.get("statement", ""),
            "rule": g["rule"],
            "checks": gr.describe_rule(g["rule"]),
            "active": g["active"],
            "versions": len(g["history"]),
        }

    def add_guardrail(
        self, guardrail_id: str, statement: str, rule: Any
    ) -> dict[str, Any]:
        try:
            gid = gr.guardrail_id(guardrail_id)
        except gr.RuleError as exc:
            raise WriteError(str(exc)) from None
        statement = _text(statement, "statement", 500)
        if gid in self._guardrail_state():
            raise WriteError(
                f"Guardrail {gid!r} already exists. Use amend_guardrail to change "
                "it, or pick another id."
            )
        normalized = self._rule(rule)
        self._guardrail_event(gid, "add", normalized, statement, "added by the user")
        return {"guardrail": self._guardrail_out(gid)}

    def amend_guardrail(
        self,
        guardrail_id: str,
        reason: str,
        rule: Any = None,
        statement: str | None = None,
        retire: bool = False,
    ) -> dict[str, Any]:
        reason = _reason(reason)
        gid = (guardrail_id or "").strip().lower()
        current = self._guardrail_state().get(gid)
        if current is None:
            raise WriteError(
                f"No guardrail {guardrail_id!r}. Get ids from list_guardrails."
            )
        if retire:
            if rule is not None or statement is not None:
                raise WriteError("Pass either retire=true or a new rule/statement.")
            if not current["active"]:
                raise WriteError(f"Guardrail {gid!r} is already retired.")
            self._guardrail_event(gid, "retire", None, "", reason)
            return {"guardrail": self._guardrail_out(gid)}
        if rule is None and statement is None and current["active"]:
            raise WriteError(
                "Nothing to amend: pass a new rule and/or statement, or retire=true."
            )
        normalized = self._rule(rule) if rule is not None else None
        new_statement = _text(statement, "statement", 500) if statement else ""
        if (
            current["active"]
            and (normalized is None or normalized == current["rule"])
            and (not new_statement or new_statement == current.get("statement"))
        ):
            raise WriteError(f"Guardrail {gid!r} already has that rule and statement.")
        # Amending a retired guardrail reinstates it (with its old rule if none given).
        self._guardrail_event(
            gid, "amend", normalized or current["rule"], new_statement, reason
        )
        return {"guardrail": self._guardrail_out(gid)}
