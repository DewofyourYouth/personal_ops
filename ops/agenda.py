"""agenda.py — the daily agenda, as a view over tasks (tasks plan, 1b/1c).

There is no agenda file any more. Today's agenda is every task that
`tasks.on_agenda` puts on today: due today, or overdue and still open (shown
late until it's resolved), or resolved today. Adding something to the agenda
creates a #task entry with that due date (or moves an open task with the same
text there); ticking it records a task status event. So a task has one
identity everywhere: the Telegram agenda, list_tasks and the review all read
the same fold.

Item dicts keep the shape the Telegram code always used: `id` (now the task's
entry id), `text` (the title, date phrase removed), `status`, `source`, plus
`due` and `late`.

Days before the switch still have `YYYY-MM-DD-agenda.json` files; they are
read for history only (`day_history`), never written.
"""

from __future__ import annotations

import json
import os
from datetime import date
from pathlib import Path

from tasks import Task, TaskStore, TaskWriter, on_agenda, record


def _key(text: str) -> str:
    return " ".join(text.lower().split())


def _item(task: Task, day: date) -> dict:
    return {
        "id": task.entry_id,
        "text": task.title,
        "status": task.status,
        "source": task.source,
        "due": task.due,
        "late": bool(task.due and task.due < day.isoformat()),
        "priority": task.priority,
        "repeat": task.rule.describe() if task.rule else None,
        "at": task.at,
    }


class Agenda:
    def __init__(self, logs, today: date | None = None) -> None:
        self.logs = logs
        self.log_dir = logs.log_dir
        self._today = today

    def today(self) -> date:
        return self._today or date.today()

    def _tasks(self) -> list[Task]:
        return TaskStore(self.logs.db).all()

    # --- reading ---

    def items_for(self, day: date) -> list[dict]:
        """`day`'s agenda: unblocked (priority) tasks first, then oldest due
        date first."""
        tasks = sorted(
            (t for t in self._tasks() if on_agenda(t, day, self.today())),
            key=lambda t: (not t.priority, t.due or "", t.entry_id),
        )
        return [_item(t, day) for t in tasks]

    def get_status(self) -> list[dict]:
        return self.items_for(self.today())

    def get_open(self) -> list[dict]:
        return [i for i in self.get_status() if i["status"] == "open"]

    def upcoming(self) -> list[dict]:
        """Open tasks due after today, soonest first (what /queue lists)."""
        today = self.today().isoformat()
        tasks = sorted(
            (
                t
                for t in self._tasks()
                if t.status == "open" and t.due and t.due > today
            ),
            key=lambda t: (t.due or "", t.entry_id),
        )
        return [{"date": t.due, "text": t.title, "id": t.entry_id} for t in tasks]

    def legacy_items(self, day: date) -> list[dict]:
        """Items from the day's old agenda file, if it has one (read-only)."""
        path = Path(self.log_dir) / f"{day.isoformat()}-agenda.json"
        if not path.exists():
            return []
        try:
            return list(json.loads(path.read_text()).get("items", []))
        except (ValueError, AttributeError):
            return []

    def day_history(self, day: date) -> list[dict]:
        """What was on `day`'s agenda: the old file's items (days before the
        switch) plus tasks on that day not already in it."""
        legacy = self.legacy_items(day)
        seen = {_key(i.get("text", "")) for i in legacy}
        return legacy + [i for i in self.items_for(day) if _key(i["text"]) not in seen]

    # --- writing ---

    def add(self, texts: list[str], due: date, source: str = "user") -> list[dict]:
        """Put each text on `due`'s agenda. An open task with the same title is
        moved there (if it was undated or due later); otherwise a new #task
        entry is written with that due date. Returns the items added or moved."""
        open_by_title = {_key(t.title): t for t in self._tasks() if t.status == "open"}
        out = []
        for text in texts:
            text = text.strip()
            if not text:
                continue
            existing = open_by_title.get(_key(text))
            if existing is not None:
                if existing.due is None or existing.due > due.isoformat():
                    record(
                        self.logs,
                        existing.entry_id,
                        "reschedule",
                        source=source,
                        fields={"due": due.isoformat()},
                    )
                    existing.due = due.isoformat()
                    out.append(_item(existing, due))
                continue
            entry_id = self.logs.write(
                "task", text, extra={"due": due.isoformat()}, source=source
            )
            task = Task(
                entry_id=entry_id,
                text=text,
                created=self.today().isoformat(),
                source=source,
                due=due.isoformat(),
            )
            open_by_title[_key(text)] = task
            out.append(_item(task, due))
        return out

    def accept_items(self, texts: list[str], source: str = "llm") -> list[dict]:
        return self.add(texts, self.today(), source=source)

    def reconcile(self, accepted: list, rejected: list, source: str = "llm") -> list:
        """A proposal decision for today. Accepted items land on today's agenda.
        A rejected item already on it comes off without disappearing: one the
        planner itself added is dropped (with that reason), anything else goes
        back to undated."""
        new_items = self.add(accepted, self.today(), source=source)
        rejected_keys = {_key(t) for t in rejected}
        today = self.today()
        for t in self._tasks():
            if (
                t.status == "open"
                and on_agenda(t, today, today)
                and _key(t.title) in rejected_keys
            ):
                if t.source == source and t.created == today.isoformat():
                    record(
                        self.logs,
                        t.entry_id,
                        "status",
                        status="dropped",
                        note="unchecked in today's plan",
                        source=source,
                    )
                else:
                    record(
                        self.logs,
                        t.entry_id,
                        "reschedule",
                        fields={"due": None},
                        source=source,
                    )
        return new_items

    def edit_item(self, item_id: int, text: str) -> str | None:
        """Change a task's text (an entry correction). Returns the old title,
        or None if there's no such task."""
        task = TaskStore(self.logs.db).get(f"entry:{item_id}")
        if task is None:
            return None
        self.logs.correct_entry(
            item_id, {"content": text}, reason="edited on the agenda"
        )
        return task.title

    def mark_status(
        self, item_id: int, status: str, note: str = "", source: str = "telegram"
    ) -> bool:
        """Record a status for the task. False if `item_id` isn't a task (e.g.
        a button on a message from before the switch)."""
        if TaskStore(self.logs.db).get(f"entry:{item_id}") is None:
            return False
        # through TaskWriter, so a repeating task gets its next instance
        TaskWriter(self.logs, self._today).set_status(
            item_id, status, note, source=source
        )
        return True

    # --- planner support (unchanged behaviour) ---

    def existing_summary(self) -> str:
        items = self.get_status()
        done = [i["text"] for i in items if i["status"] in ("done", "missed")]
        open_ = [i["text"] for i in items if i["status"] == "open"]
        parts = []
        if done:
            parts.append(
                "Already completed/missed:\n" + "\n".join(f"- {t}" for t in done)
            )
        if open_:
            parts.append("Still open:\n" + "\n".join(f"- {t}" for t in open_))
        return "\n\n".join(parts)

    async def generate(self, planner, calendar_events: str = "") -> list[str]:
        return await planner.propose(calendar_events, self.existing_summary())

    def write_to_markdown(self, items: list):
        log_file = os.path.join(self.log_dir, f"{self.today()}.md")
        lines = ["\n## Agenda\n"] + [f"- [ ] {item['text']}" for item in items] + [""]
        with open(log_file, "a") as f:
            f.write("\n".join(lines))
