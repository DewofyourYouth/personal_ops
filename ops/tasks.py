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
    reschedule  {"due": "YYYY-MM-DD" | null}

Later commits add ops here (defer, block, note, …); an op this code doesn't
know is skipped, so an old reader never misreads a newer log.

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
from datetime import date
from typing import Any

from task_due import parse_due

TASK_STATUSES = ("open", "done", "missed", "dropped", "someday")
KNOWN_OPS = ("status", "reschedule")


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
        return out


def _json(value: str | None) -> dict[str, Any]:
    try:
        out = json.loads(value or "{}")
    except ValueError:
        return {}
    return out if isinstance(out, dict) else {}


def new_task(entry: dict[str, Any]) -> Task:
    """A task as created: the entry's text, date and due date, nothing else."""
    due = _json(entry.get("extra")).get("due")
    return Task(
        entry_id=entry["id"],
        text=entry["content"],
        created=entry["date"],
        source=entry.get("source") or "telegram",
        due=due if isinstance(due, str) else None,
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
        case "reschedule":
            due = fields.get("due")
            task.due = due if isinstance(due, str) else None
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
        return fold(self._entries(), self._events())

    def get(self, task_id: str) -> Task | None:
        return next((t for t in self.all() if t.id == task_id), None)


def on_agenda(task: Task, day: date, today: date | None = None) -> bool:
    """Whether `task` belongs on `day`'s agenda. Due that day; or still open
    and overdue (shown late until it's resolved: nothing silently drops off);
    or overdue and resolved that day. Undated and `someday` tasks never are."""
    if task.due is None or task.status == "someday":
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
