"""tasks.py — one task identity, replayed from events (tasks plan, commit 1a).

A task IS a `#task` entry. Its public id is "entry:<entry id>", the id MCP has
always used. Everything that happens to a task afterwards is a row in the
append-only `task_events` table (JSONL first, replayed by uid), and the task's
current state is those events replayed in order over the entry:

    #task entry (text, created date, due from extra.due)
      + task_events ordered by id  ──fold──►  Task(status, due, …)

Ops (the `op` column; `fields` is JSON). Rows written before ops existed have
op='status' and carry the status in the `status` column.

    status      the `status` column: open | done | missed | dropped | someday
                (dropped needs a reason, kept in `note`). Closing the loop
                (`TaskWriter.complete`): done, the outcome in `note`, and
                fields {"next": "entry:M"} when a next-step task was created
                (that task's entry has extra.follows = "entry:N")
    reschedule  {"due": "YYYY-MM-DD" | null}   set or clear the due date
    defer       {"due": "YYYY-MM-DD", "reason": str}   "not today": a later due
                date that is also counted (Task.deferrals), so a task pushed
                again and again is visible as such
    note        {"text": str}            a note written on the task itself
    link_note   {"entry_id": int}        an existing #note entry attached
    block       {"waiting_on": str, "nudge_after": "YYYY-MM-DD"}   waiting on
                someone/something: off the actionable agenda until unblocked;
                a nudge is sent from nudge_after on. Blocking again updates both
    unblock     {"note": str}            back on today's agenda, at the top
    repeat      {"rule": {n, unit, …} | null}   a recurring task (recurrence.py);
                null stops it. When an instance is done or missed, the next one
                is a new #task entry (extra.repeats_from = "entry:N", with the
                same rule) and the status event carries fields.repeat_next.
                Dropping an instance ends the series.
    at          {"at": "HH:MM" | "bedtime" | null}   a time-of-day nudge
                (time_of_day.py): on a day it's on the agenda and open,
                Telegram sends it at that time. Repeats carry it over.

An op this code doesn't know is skipped, so an old reader never misreads a
newer log. `TaskWriter` validates and writes all of these; MCP and Telegram
both go through it.

Agenda files (`YYYY-MM-DD-agenda.json`) predate this: a #task with a due date
was ALSO written there as a separate item, matched only by text. Until those
files stop being written (commit 1b) and are migrated (1d), `match_agenda`
pairs each agenda item with the task it came from, so a task is listed once.

Writes go through `record` (one task_events row, JSONL first). The daily
agenda is not stored anywhere: it is `on_agenda(task, day)` over the fold
(see ops/agenda.py). No Telegram, MCP or LLM imports.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

from location import current_tz
import time_of_day
from recurrence import Rule, anchored, first_due, next_due, parse_rule
from task_due import parse_due

TASK_STATUSES = ("open", "done", "missed", "dropped", "someday")
KNOWN_OPS = (
    "status",
    "reschedule",
    "defer",
    "note",
    "link_note",
    "block",
    "unblock",
    "repeat",
    "at",
)
DEFAULT_NUDGE_DAYS = 3


@dataclass
class Task:
    entry_id: int
    text: str
    created: str  # the entry's local date, YYYY-MM-DD
    source: str  # who wrote the entry (telegram, mcp, …)
    status: str = "open"
    due: str | None = None
    status_note: str = ""
    status_from: str = "default"  # "event", "agenda tick" or "default"
    status_date: str | None = None  # local date of the latest status event
    deferrals: int = 0  # how many times it was pushed with `defer`
    notes: list[dict[str, Any]] = field(default_factory=list)  # {ts, text[, entry_id]}
    waiting_on: str | None = None  # set while blocked
    blocked_since: str | None = None
    nudge_after: str | None = None
    priority: bool = False  # unblocked: first on the agenda
    follows: str | None = None  # the task this is the next step of
    next_task: str | None = None  # the next step created when this closed
    repeat: dict[str, Any] | None = None  # recurrence.Rule fields
    repeats_from: str | None = None  # the instance this one repeats
    repeat_next: str | None = None  # the instance created when this closed
    at: str | None = None  # "HH:MM" or "bedtime": the time-of-day nudge
    events: list[dict[str, Any]] = field(default_factory=list)

    @property
    def id(self) -> str:
        return f"entry:{self.entry_id}"

    @property
    def title(self) -> str:
        """The text without its due-date phrase ("call Rav Sudri tomorrow" →
        "call Rav Sudri"): what the agenda shows."""
        try:
            return parse_due(self.text, date.fromisoformat(self.created))[1]
        except ValueError:
            return self.text

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "id": self.id,
            "kind": "task_entry",
            "date": self.created,
            "text": self.text,
            "status": self.status,
        }
        if self.due:
            out["due"] = self.due
        if self.status_note:
            out["status_note"] = self.status_note
        if self.status_from == "agenda tick":
            out["status_from"] = "agenda tick"
        if self.deferrals:
            out["deferrals"] = self.deferrals
        if self.notes:
            out["notes"] = self.notes
        if self.waiting_on is not None:
            out["blocked"] = {
                "waiting_on": self.waiting_on,
                "since": self.blocked_since,
                "nudge_after": self.nudge_after,
            }
        if self.priority:
            out["priority"] = True
        if self.follows:
            out["follows"] = self.follows
        if self.next_task:
            out["next_task"] = self.next_task
        if self.rule:
            out["repeat"] = self.rule.describe()
        if self.repeats_from:
            out["repeats_from"] = self.repeats_from
        if self.repeat_next:
            out["repeat_next"] = self.repeat_next
        if self.at:
            out["at"] = self.at
        return out

    @property
    def rule(self) -> Rule | None:
        return Rule.from_fields(self.repeat) if self.repeat else None

    @property
    def blocked(self) -> bool:
        return self.status == "open" and self.waiting_on is not None


def _json(value: str | None) -> dict[str, Any]:
    try:
        out = json.loads(value or "{}")
    except ValueError:
        return {}
    return out if isinstance(out, dict) else {}


def new_task(entry: dict[str, Any]) -> Task:
    """A task as created: the entry's text, date and due date, nothing else."""
    extra = _json(entry.get("extra"))
    due, follows = extra.get("due"), extra.get("follows")
    repeats_from = extra.get("repeats_from")
    return Task(
        entry_id=entry["id"],
        text=entry["content"],
        created=entry["date"],
        source=entry.get("source") or "telegram",
        due=due if isinstance(due, str) else None,
        follows=follows if isinstance(follows, str) else None,
        repeats_from=repeats_from if isinstance(repeats_from, str) else None,
    )


def apply_event(task: Task, ev: dict[str, Any]) -> None:
    """Fold one task_events row into `task`. Unknown ops are ignored."""
    op = ev.get("op") or "status"
    fields = _json(ev.get("fields"))
    match op:
        case "status":
            task.status = ev["status"]
            task.status_note = ev.get("note") or ""
            task.status_from = "event"
            task.status_date = (ev.get("ts") or "")[:10] or None
            task.next_task = fields.get("next") or task.next_task
            task.repeat_next = fields.get("repeat_next") or task.repeat_next
            if task.status != "open":
                task.waiting_on = task.blocked_since = task.nudge_after = None
                task.priority = False
        case "reschedule":
            due = fields.get("due")
            task.due = due if isinstance(due, str) else None
        case "defer":
            due = fields.get("due")
            task.due = due if isinstance(due, str) else task.due
            task.deferrals += 1
            task.priority = False
        case "note":
            task.notes.append({"ts": ev["ts"], "text": fields.get("text", "")})
        case "link_note":
            # text filled in by TaskStore, which can read the linked entry
            task.notes.append(
                {"ts": ev["ts"], "entry_id": fields.get("entry_id"), "text": ""}
            )
        case "block":
            if task.waiting_on is None:
                task.blocked_since = ev["ts"][:10]
            task.waiting_on = fields.get("waiting_on") or ""
            task.nudge_after = fields.get("nudge_after")
        case "unblock":
            task.waiting_on = task.blocked_since = task.nudge_after = None
            task.priority = True
            task.due = ev["ts"][:10]  # back on the agenda the day it's unblocked
        case "repeat":
            rule = fields.get("rule")
            task.repeat = rule if isinstance(rule, dict) else None
        case "at":
            at = fields.get("at")
            task.at = at if isinstance(at, str) else None
        case _:
            return
    task.events.append({"op": op, "ts": ev["ts"], **fields})


def fold(entries: list[dict[str, Any]], events: list[dict[str, Any]]) -> list[Task]:
    """Tasks for these (effective) #task entries, with their events applied in
    order. Events for other refs (agenda:…, or retracted entries) are ignored."""
    tasks = {e["id"]: new_task(e) for e in entries}
    for ev in events:
        kind, _, rest = (ev["task_ref"] or "").partition(":")
        if kind == "entry" and rest.isdigit() and int(rest) in tasks:
            apply_event(tasks[int(rest)], ev)
    return list(tasks.values())


def _key(text: str) -> str:
    return " ".join(text.lower().split())


def match_agenda(
    tasks: list[Task], agenda_items: list[dict[str, Any]]
) -> dict[str, Task]:
    """agenda item id → the task it was copied from, by text.

    A #task due on some day was put on that day's agenda as its text with the
    date phrase removed ("call Rav Sudri tomorrow" → "call Rav Sudri"). An item
    matches a task created on or before the agenda day whose text, or text
    minus its date phrase, is the same (case and spacing ignored). With several
    candidates, the most recently created one wins."""
    by_key: dict[str, list[Task]] = {}
    for t in tasks:
        keys = {_key(t.text)}
        try:
            keys.add(_key(parse_due(t.text, date.fromisoformat(t.created))[1]))
        except ValueError:
            pass
        for k in keys:
            by_key.setdefault(k, []).append(t)
    out: dict[str, Task] = {}
    for item in agenda_items:
        candidates = [
            t for t in by_key.get(_key(item["text"]), []) if t.created <= item["date"]
        ]
        if candidates:
            out[item["id"]] = max(candidates, key=lambda t: (t.created, t.entry_id))
    return out


class TaskStore:
    """Reads tasks from a Database. Works on a read-only DB that predates the
    op/fields columns (every row there is a status change)."""

    def __init__(self, db) -> None:
        self.db = db

    def _events(self) -> list[dict[str, Any]]:
        if not self.db._has_table("task_events"):
            return []
        cols = {r[1] for r in self.db.query("PRAGMA table_info(task_events)")}
        select = "id, ts, task_ref, status, note" + (
            ", op, fields" if "op" in cols else ""
        )
        return [
            dict(r)
            for r in self.db.query(f"SELECT {select} FROM task_events ORDER BY id")
        ]

    def _entries(self) -> list[dict[str, Any]]:
        corrected = (
            " OR id IN (SELECT ref_entry_id FROM entry_events)"
            if self.db._has_table("entry_events")
            else ""
        )
        rows = self.db.query(
            f"SELECT * FROM entries WHERE tag = 'task'{corrected} ORDER BY id"
        )
        return [r for r in self.db.effective_entries(rows) if r["tag"] == "task"]

    def all(self) -> list[Task]:
        tasks = fold(self._entries(), self._events())
        self._fill_linked_notes(tasks)
        return tasks

    def _fill_linked_notes(self, tasks: list[Task]) -> None:
        """Give each linked note the linked entry's current (corrected) text."""
        linked = [n for t in tasks for n in t.notes if n.get("entry_id")]
        if not linked:
            return
        ids = sorted({int(n["entry_id"]) for n in linked})
        rows = [r for i in ids if (r := self.db.raw_entry_by_id(i)) is not None]
        text = {e["id"]: e["content"] for e in self.db.effective_entries(rows)}
        for n in linked:
            n["text"] = text.get(int(n["entry_id"]), "(note retracted)")

    def get(self, task_id: str) -> Task | None:
        return next((t for t in self.all() if t.id == task_id), None)


def on_agenda(task: Task, day: date, today: date | None = None) -> bool:
    """Whether `task` belongs on `day`'s agenda. Due that day; or still open
    and overdue (shown late until it's resolved: nothing silently drops off);
    or overdue and resolved that day. Undated, `someday` and blocked tasks
    never are (blocked ones are listed by /waiting and nudged instead)."""
    if task.due is None or task.status == "someday" or task.blocked:
        return False
    d = day.isoformat()
    if task.due == d:
        return True
    if task.due > d:
        return False
    return (task.status == "open" and day >= (today or date.today())) or (
        task.status_date == d
    )


def record(
    logs,
    entry_id: int,
    op: str,
    *,
    source: str,
    status: str = "",
    note: str = "",
    fields: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Append one task event (JSONL first, then SQLite) and return it."""
    if op == "status" and status not in TASK_STATUSES:
        raise ValueError(f"unknown task status {status!r}")
    return logs.append_event(
        "task_event",
        {
            "task_ref": f"entry:{entry_id}",
            "status": status,
            "note": note,
            "source": source,
            "op": op,
            "fields": json.dumps(fields or {}, ensure_ascii=False),
        },
    )


class TaskError(ValueError):
    """A task write that can't be done as asked; the message says why."""


class TaskWriter:
    """The one place task changes are validated and written (MCP and Telegram
    both call it). Every method appends one task event and returns the task
    as it is afterwards. `today` pins the date for tests."""

    def __init__(self, logs, today: date | None = None) -> None:
        self.logs = logs
        self._today = today

    def today(self) -> date:
        return self._today or datetime.now(current_tz()).date()

    def get(self, task_id: str | int) -> Task:
        tid = f"entry:{task_id}" if isinstance(task_id, int) else task_id
        task = TaskStore(self.logs.db).get(tid)
        if task is None:
            raise TaskError(f"{tid} is not a task. Get ids from list_tasks.")
        return task

    def _open(self, task_id: str | int) -> Task:
        task = self.get(task_id)
        if task.status != "open":
            raise TaskError(f"{task.id} is {task.status}, not open; set it open first.")
        return task

    def _write(self, task: Task, op: str, source: str, **kw) -> Task:
        record(self.logs, task.entry_id, op, source=source, **kw)
        return self.get(task.entry_id)

    def set_status(
        self, task_id: str | int, status: str, note: str = "", *, source: str
    ) -> Task:
        if status not in TASK_STATUSES:
            raise TaskError(
                f"Unknown status {status!r}. Use one of: {', '.join(TASK_STATUSES)}."
            )
        if status == "dropped":
            return self.drop(task_id, note, source=source)
        task = self.get(task_id)
        fields = self._repeat_next(task, status, source)
        return self._write(
            task, "status", source, status=status, note=note[:500], fields=fields
        )

    def _repeat_next(self, task: Task, status: str, source: str) -> dict[str, Any]:
        """Closing an open repeating instance (done or missed) creates the
        next one. Returns the status event's extra fields: {"repeat_next":
        "entry:M"}, or {} when nothing repeats. Once per instance."""
        rule = task.rule
        if (
            rule is None
            or status not in ("done", "missed")
            or task.status != "open"
            or task.repeat_next
        ):
            return {}
        today = self.today()
        due = date.fromisoformat(task.due) if task.due else None
        nxt = next_due(rule, due, today, today)
        entry_id = self.logs.write(
            "task",
            task.title[:500],
            extra={"due": nxt.isoformat(), "repeats_from": task.id},
            source=source,
        )
        record(
            self.logs, entry_id, "repeat", source=source, fields={"rule": task.repeat}
        )
        if task.at:
            record(self.logs, entry_id, "at", source=source, fields={"at": task.at})
        return {"repeat_next": f"entry:{entry_id}"}

    def set_at(self, task_id: str | int, at: str | None, *, source: str) -> Task:
        """A time-of-day nudge: "21:30", "9pm" or "bedtime" (see
        time_of_day.parse_at), or None/"off" to remove it. An undated task is
        made due today, since the nudge only goes out on days it's due."""
        task = self._open(task_id)
        raw = (at or "").strip()
        if raw.lower() in ("", "off", "none", "never", "stop"):
            if task.at is None:
                return task
            return self._write(task, "at", source, fields={"at": None})
        try:
            value = time_of_day.parse_at(raw)
        except ValueError as e:
            raise TaskError(str(e)) from None
        if task.due is None:
            record(
                self.logs,
                task.entry_id,
                "reschedule",
                source=source,
                fields={"due": self.today().isoformat()},
            )
        return self._write(task, "at", source, fields={"at": value})

    def set_repeat(self, task_id: str | int, every: str | None, *, source: str) -> Task:
        """Make an open task recur ("every 3 months", "weekly after done";
        see recurrence.parse_rule), or stop it (None, "", "off", "never").
        An undated task gets its first due date: today, or the next matching
        weekday."""
        task = self._open(task_id)
        every = (every or "").strip()
        if every.lower() in ("", "off", "never", "stop", "none"):
            if task.repeat is None:
                return task
            return self._write(task, "repeat", source, fields={"rule": None})
        try:
            rule = parse_rule(every)
        except ValueError as e:
            raise TaskError(str(e)) from None
        due = date.fromisoformat(task.due) if task.due else None
        if due is None or rule.weekday is not None and due.weekday() != rule.weekday:
            due = first_due(rule, self.today())
            record(
                self.logs,
                task.entry_id,
                "reschedule",
                source=source,
                fields={"due": due.isoformat()},
            )
        rule = anchored(rule, due)
        return self._write(task, "repeat", source, fields={"rule": rule.as_fields()})

    def complete(
        self,
        task_id: str | int,
        outcome: str = "",
        next_step: str = "",
        next_due: date | None = None,
        *,
        source: str,
    ) -> tuple[Task, Task | None]:
        """Close the loop: mark it done with what came of it, and turn the
        next step (if any) into a new task linked both ways. The next step's
        due date is `next_due`, else a date named in its text, else none.
        Returns (the done task, the next task or None)."""
        task = self.get(task_id)
        if task.status == "done":
            raise TaskError(f"{task.id} is already done.")
        nxt = None
        fields: dict[str, Any] = self._repeat_next(task, "done", source)
        next_step = (next_step or "").strip()
        if next_step:
            due = next_due or parse_due(next_step, self.today())[0]
            extra: dict[str, Any] = {"follows": task.id}
            if due:
                extra["due"] = due.isoformat()
            next_id = self.logs.write(
                "task", next_step[:500], extra=extra, source=source
            )
            fields["next"] = f"entry:{next_id}"
        done = self._write(
            task,
            "status",
            source,
            status="done",
            note=(outcome or "").strip()[:500],
            fields=fields,
        )
        if "next" in fields:
            nxt = self.get(fields["next"])
        return done, nxt

    def reschedule(self, task_id: str | int, due: date | None, *, source: str) -> Task:
        """Set the due date (None = undated). Not counted as a deferral."""
        task = self._open(task_id)
        return self._write(
            task, "reschedule", source, fields={"due": due and due.isoformat()}
        )

    def defer(
        self,
        task_id: str | int,
        until: date | None = None,
        reason: str = "",
        *,
        source: str,
    ) -> Task:
        """ "Not today": move it to `until` (default tomorrow) and count it."""
        task = self._open(task_id)
        until = until or self.today() + timedelta(days=1)
        if until <= self.today():
            raise TaskError(f"Defer to a later day than today; got {until}.")
        return self._write(
            task,
            "defer",
            source,
            fields={"due": until.isoformat(), "reason": reason.strip()[:500]},
        )

    def drop(self, task_id: str | int, reason: str, *, source: str) -> Task:
        """Decide not to do it. The reason is required: a drop is a decision,
        and the weekly review shows why."""
        reason = (reason or "").strip()
        if len(reason) < 3:
            raise TaskError("Dropping needs a reason (a few words: why not do it?).")
        task = self.get(task_id)
        if task.status == "dropped":
            return task
        return self._write(task, "status", source, status="dropped", note=reason[:500])

    def add_note(self, task_id: str | int, text: str, *, source: str) -> Task:
        text = (text or "").strip()
        if not text:
            raise TaskError("The note is empty.")
        if len(text) > 4000:
            raise TaskError(f"The note is {len(text)} characters; the maximum is 4000.")
        return self._write(self.get(task_id), "note", source, fields={"text": text})

    def link_note(self, task_id: str | int, note_entry_id: int, *, source: str) -> Task:
        """Attach an existing #note entry. Linking the same note twice is a no-op."""
        task = self.get(task_id)
        row = self.logs.db.raw_entry_by_id(note_entry_id)
        eff = self.logs.db.effective_entries([row]) if row is not None else []
        if not eff or eff[0]["tag"] != "note":
            raise TaskError(f"entry:{note_entry_id} is not a #note entry.")
        if any(n.get("entry_id") == note_entry_id for n in task.notes):
            return task
        return self._write(
            task, "link_note", source, fields={"entry_id": note_entry_id}
        )

    def block(
        self,
        task_id: str | int,
        waiting_on: str,
        nudge_after: date | None = None,
        *,
        source: str,
    ) -> Task:
        """Waiting on someone or something. Off the agenda until unblocked; a
        nudge goes out from `nudge_after` (default in 3 days)."""
        waiting_on = (waiting_on or "").strip()
        if not waiting_on:
            raise TaskError("Say what it's waiting on (a person or a thing).")
        task = self._open(task_id)
        nudge_after = nudge_after or self.today() + timedelta(days=DEFAULT_NUDGE_DAYS)
        if nudge_after <= self.today():
            raise TaskError(f"nudge_after must be after today; got {nudge_after}.")
        return self._write(
            task,
            "block",
            source,
            fields={
                "waiting_on": waiting_on[:300],
                "nudge_after": nudge_after.isoformat(),
            },
        )

    def snooze_nudge(
        self, task_id: str | int, days: int = DEFAULT_NUDGE_DAYS, *, source: str
    ) -> Task:
        """Still waiting: ask again in `days` days (re-blocks with the same
        waiting_on)."""
        task = self.get(task_id)
        if not task.blocked:
            raise TaskError(f"{task.id} isn't blocked.")
        return self.block(
            task_id,
            task.waiting_on or "",
            self.today() + timedelta(days=days),
            source=source,
        )

    def unblock(self, task_id: str | int, note: str = "", *, source: str) -> Task:
        """No longer waiting: the task goes to the top of today's agenda."""
        task = self.get(task_id)
        if not task.blocked:
            raise TaskError(f"{task.id} isn't blocked.")
        return self._write(task, "unblock", source, fields={"note": note.strip()[:500]})


def timed_due(tasks: list[Task], now: datetime, bedtime) -> list[Task]:
    """Open, unblocked tasks on today's agenda whose time-of-day nudge is in
    its window now (time_of_day.due_now). The caller remembers which it sent."""
    today = now.date()
    return [
        t
        for t in tasks
        if t.at
        and t.status == "open"
        and on_agenda(t, today, today)
        and time_of_day.due_now(t.at, now, bedtime)
    ]


def nudges_due(tasks: list[Task], today: date) -> list[Task]:
    """Blocked tasks whose nudge date has come, longest-waiting first."""
    d = today.isoformat()
    return sorted(
        (t for t in tasks if t.blocked and (t.nudge_after or d) <= d),
        key=lambda t: (t.blocked_since or "", t.entry_id),
    )


class TaskDue:
    """Due dates for #task entries, parsed by rule (task_due.parse_due).

    New entries carry the due date in `extra.due` (use `due_for` before the
    write). An entry that only becomes a task later (a picker or review
    confirm) gets it as a `reschedule` event via `schedule`."""

    def __init__(self, logs=None) -> None:
        self.logs = logs

    @staticmethod
    def due_for(content: str, today: date | None = None) -> date | None:
        return parse_due(content, today or date.today())[0]

    def schedule(
        self, entry_id: int, content: str, today: date | None = None
    ) -> date | None:
        """Record `content`'s due date on the task. Idempotent: no event when
        the task already has that due date. Returns the due date or None."""
        due = self.due_for(content, today)
        if due is None or self.logs is None:
            return due
        task = TaskStore(self.logs.db).get(f"entry:{entry_id}")
        if task is not None and task.due != due.isoformat():
            record(
                self.logs,
                entry_id,
                "reschedule",
                source="parsed",
                fields={"due": due.isoformat()},
            )
        return due
