"""inbox.py — capture now, decide later (tasks plan, commit 6).

`inbox: <anything>` (or MCP `capture`) writes an #inbox entry and nothing
else: no classifying, no due date, no agenda. Triage decides what it is, as
an append-only entry event, so the item leaves the inbox by itself:

    task     correct the tag to task (due date from `due`, else from the text)
    someday  task, then a `someday` status
    note     correct the tag to note
    project  task, set as the project's next action
    drop     retract the entry, with a reason (it stays in the JSONL)

No Telegram, MCP or LLM imports.
"""

from __future__ import annotations

from datetime import date
from typing import Any

from projects import ProjectStore, ProjectWriter
from tasks import TaskDue, TaskError, TaskWriter, record

DISPOSITIONS = ("task", "someday", "note", "project", "drop")


def inbox_items(db) -> list[dict[str, Any]]:
    """Untriaged #inbox entries, oldest first."""
    return [
        {
            "id": f"entry:{r['id']}",
            "entry_id": r["id"],
            "date": r["date"],
            "text": r["content"],
        }
        for r in db.entries_by_tag("inbox")
    ]


class Inbox:
    def __init__(self, logs, today: date | None = None) -> None:
        self.logs = logs
        self.tasks = TaskWriter(logs, today)
        self.projects = ProjectWriter(logs, today)

    def capture(self, text: str, *, source: str) -> int:
        text = (text or "").strip()
        if not text:
            raise TaskError("Nothing to capture.")
        return self.logs.write("inbox", text[:4000], source=source)

    def triage(
        self,
        entry_id: int,
        disposition: str,
        *,
        due: date | None = None,
        reason: str = "",
        project: str = "",
        source: str,
    ) -> str:
        """Decide what an inbox item is. Returns a short description of what
        was done."""
        if disposition not in DISPOSITIONS:
            raise TaskError(
                f"Unknown disposition {disposition!r}. Use one of: {', '.join(DISPOSITIONS)}."
            )
        item = next(
            (i for i in inbox_items(self.logs.db) if i["entry_id"] == entry_id), None
        )
        if item is None:
            raise TaskError(f"entry:{entry_id} is not in the inbox (already triaged?).")
        why = f"triaged from inbox: {disposition}"
        match disposition:
            case "drop":
                reason = (reason or "").strip()
                if len(reason) < 3:
                    raise TaskError("Dropping needs a reason (a few words).")
                self.logs.retract_entry(
                    entry_id, reason=f"{why}: {reason}", source=source
                )
                return "dropped"
            case "note":
                self.logs.correct_entry(
                    entry_id, {"tag": "note"}, reason=why, source=source
                )
                return "now a note"
            case "project":
                if not project:
                    raise TaskError("Say which project (its id or name).")
                if ProjectStore(self.logs.db).find(project) is None:
                    raise TaskError(f"No project matches {project!r}.")
        self.logs.correct_entry(entry_id, {"tag": "task"}, reason=why, source=source)
        due = due or TaskDue.due_for(item["text"], self.tasks.today())
        if due:
            record(
                self.logs,
                entry_id,
                "reschedule",
                source=source,
                fields={"due": due.isoformat()},
            )
        match disposition:
            case "someday":
                self.tasks.set_status(entry_id, "someday", source=source)
                return "a someday task"
            case "project":
                p = self.projects.set_next_action(
                    project, f"entry:{entry_id}", source=source
                )
                return f"next action of {p.name}"
        return f"a task due {due}" if due else "an undated task"
