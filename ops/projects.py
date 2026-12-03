"""projects.py — projects with exactly one next action (tasks plan, commit 5).

A project is an outcome bigger than one task ("Book the Levantine OPI").
It's stored as append-only `project_events` (JSONL first, replayed by uid):

    create       {"name", "outcome", "kind"?, "site"?}   a new project, active
    next_action  {"task": "entry:N"}            this task is the next action
    status       {"status", "reason"}           active | someday | done | dropped
    stage        {"stage", "url"?}              content only (commit 9)
    note         {"text"}                       a note on the project
    link_note    {"entry_id"}                   an existing #note attached

Content (commit 9). A piece of writing is a project with kind "content": the
same one-next-action model, plus a stage, idea → outline → draft →
published, and the notes that belong to it. Publishing marks it done. An
idea can sit without a next action (it's a pool of ideas, not stalled); an
outline or draft without an open next action is stalled like any project.

The current next action is derived, never stored twice. Start from the last
task set with `next_action` and follow its close-the-loop chain
(`Task.next_task`, see TaskWriter.complete) to the end. So finishing a next
action with "done N: … → <next step>" moves the project on by itself, and
setting a new next action replaces the old one: there is only ever one.

An active project whose next action isn't open (done, dropped, missed,
someday, or never set) is *stalled*: it needs a next action. A blocked next
action is not stalled, it is waiting. No Telegram, MCP or LLM imports.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

from location import current_tz
from tasks import Task, TaskError, TaskStore

PROJECT_STATUSES = ("active", "someday", "done", "dropped")
PROJECT_KINDS = ("project", "content")
CONTENT_STAGES = ("idea", "outline", "draft", "published")


def slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:60]


@dataclass
class Project:
    id: str  # "project:<slug>"
    name: str
    outcome: str
    created: str
    status: str = "active"
    status_reason: str = ""
    set_actions: list[str] = field(default_factory=list)  # entry ids, in order
    next_action: Task | None = None  # derived: end of the chain
    tasks: list[str] = field(default_factory=list)  # every task in the chains
    kind: str = "project"  # or "content"
    site: str = ""  # content: where it will be published
    stage: str | None = None  # content: idea | outline | draft | published
    url: str = ""  # content: where it was published
    notes: list[dict[str, Any]] = field(default_factory=list)  # {ts, text[, entry_id]}

    @property
    def stalled(self) -> bool:
        if self.status != "active" or self.stage == "idea":
            return False
        return self.next_action is None or self.next_action.status != "open"

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "id": self.id,
            "name": self.name,
            "outcome": self.outcome,
            "status": self.status,
            "created": self.created,
            "next_action": self.next_action.as_dict() if self.next_action else None,
            "stalled": self.stalled,
            "tasks": self.tasks,
        }
        if self.status_reason:
            out["status_reason"] = self.status_reason
        if self.kind == "content":
            out |= {"kind": "content", "stage": self.stage}
            if self.site:
                out["site"] = self.site
            if self.url:
                out["url"] = self.url
        if self.notes:
            out["notes"] = self.notes
        return out


def _json(value: str | None) -> dict[str, Any]:
    try:
        out = json.loads(value or "{}")
    except ValueError:
        return {}
    return out if isinstance(out, dict) else {}


def _chain(start: str, by_id: dict[str, Task]) -> list[Task]:
    """`start` and every next step after it (stops on a loop or a gap)."""
    out: list[Task] = []
    seen: set[str] = set()
    tid: str | None = start
    while tid and tid in by_id and tid not in seen:
        seen.add(tid)
        out.append(by_id[tid])
        tid = by_id[tid].next_task
    return out


def fold(events: list[dict[str, Any]], tasks: list[Task]) -> list[Project]:
    projects: dict[str, Project] = {}
    for ev in events:
        pid, fields = ev["project_id"], _json(ev.get("fields"))
        match ev["op"]:
            case "create":
                kind = fields.get("kind", "project")
                projects[pid] = Project(
                    id=pid,
                    name=fields.get("name", pid),
                    outcome=fields.get("outcome", ""),
                    created=ev["ts"][:10],
                    kind=kind,
                    site=fields.get("site", ""),
                    stage="idea" if kind == "content" else None,
                )
            case "next_action" if pid in projects:
                projects[pid].set_actions.append(fields.get("task", ""))
            case "status" if pid in projects:
                projects[pid].status = fields.get("status", "active")
                projects[pid].status_reason = fields.get("reason", "")
            case "stage" if pid in projects:
                p = projects[pid]
                p.stage = fields.get("stage", p.stage)
                p.url = fields.get("url") or p.url
                if p.stage == "published":
                    p.status, p.status_reason = "done", "published"
                elif p.status_reason == "published":  # moved back from published
                    p.status, p.status_reason = "active", ""
            case "note" if pid in projects:
                projects[pid].notes.append(
                    {"ts": ev["ts"], "text": fields.get("text", "")}
                )
            case "link_note" if pid in projects:
                projects[pid].notes.append(
                    {"ts": ev["ts"], "entry_id": fields.get("entry_id"), "text": ""}
                )
    by_id = {t.id: t for t in tasks}
    for p in projects.values():
        seen: list[str] = []
        for start in p.set_actions:
            seen += [t.id for t in _chain(start, by_id) if t.id not in seen]
        p.tasks = seen
        chain = _chain(p.set_actions[-1], by_id) if p.set_actions else []
        p.next_action = chain[-1] if chain else None
    return list(projects.values())


class ProjectStore:
    def __init__(self, db) -> None:
        self.db = db

    def all(self) -> list[Project]:
        if not self.db._has_table("project_events"):
            return []
        events = [
            dict(r)
            for r in self.db.query(
                "SELECT id, ts, project_id, op, fields FROM project_events ORDER BY id"
            )
        ]
        projects = fold(events, TaskStore(self.db).all())
        self._fill_linked_notes(projects)
        return projects

    def _fill_linked_notes(self, projects: list[Project]) -> None:
        """Each linked note gets the note's current (corrected) text."""
        linked = [n for p in projects for n in p.notes if n.get("entry_id")]
        if not linked:
            return
        ids = sorted({int(n["entry_id"]) for n in linked})
        rows = [r for i in ids if (r := self.db.raw_entry_by_id(i)) is not None]
        text = {e["id"]: e["content"] for e in self.db.effective_entries(rows)}
        for n in linked:
            n["text"] = text.get(int(n["entry_id"]), "(note retracted)")

    def find(self, ref: str) -> Project | None:
        """By id ("project:<slug>"), exact name, or a unique name substring."""
        ref = (ref or "").strip()
        projects = self.all()
        key = ref.removeprefix("project:")
        for p in projects:
            if p.id == f"project:{key}" or p.name.lower() == ref.lower():
                return p
        hits = [p for p in projects if ref.lower() in p.name.lower()]
        return hits[0] if len(hits) == 1 else None

    def task_projects(self) -> dict[str, str]:
        """task id → the name of the project it belongs to."""
        return {t: p.name for p in self.all() for t in p.tasks}


class ProjectWriter:
    """Validates and writes project events. A next action can be given as
    an existing task id ("entry:N") or as text (a new undated #task)."""

    def __init__(self, logs, today: date | None = None) -> None:
        self.logs = logs
        self._today = today

    def today(self) -> date:
        return self._today or datetime.now(current_tz()).date()

    def _event(self, pid: str, op: str, fields: dict, source: str) -> None:
        self.logs.append_event(
            "project_event",
            {
                "project_id": pid,
                "op": op,
                "fields": json.dumps(fields, ensure_ascii=False),
                "source": source,
            },
        )

    def _get(self, ref: str) -> Project:
        p = ProjectStore(self.logs.db).find(ref)
        if p is None:
            raise TaskError(f"No project matches {ref!r}. See list_projects.")
        return p

    def _content(self, ref: str) -> Project:
        p = self._get(ref)
        if p.kind != "content":
            raise TaskError(f"{p.id} is a project, not a content piece.")
        return p

    def _task_for(self, next_action: str, source: str) -> str:
        """An open task id for `next_action`: the task itself, or a new one."""
        na = (next_action or "").strip()
        if not na:
            raise TaskError(
                "A project needs a next action: the very next physical step."
            )
        if re.fullmatch(r"entry:\d+", na):
            task = TaskStore(self.logs.db).get(na)
            if task is None or task.status != "open":
                raise TaskError(f"{na} is not an open task.")
            return na
        return f"entry:{self.logs.write('task', na[:500], source=source)}"

    def create(
        self,
        name: str,
        outcome: str,
        next_action: str,
        *,
        source: str,
        kind: str = "project",
        site: str = "",
    ) -> Project:
        """A project needs its next action now; a content idea may wait."""
        if kind not in PROJECT_KINDS:
            raise TaskError(f"Unknown kind {kind!r}. Use project or content.")
        name = (name or "").strip()
        if not name:
            raise TaskError("The project needs a name.")
        pid = f"project:{slug(name)}"
        if pid == "project:":
            raise TaskError(f"Can't make an id from {name!r}; use letters or digits.")
        if any(p.id == pid for p in ProjectStore(self.logs.db).all()):
            raise TaskError(f"{pid} already exists.")
        wants_action = kind == "project" or (next_action or "").strip()
        task_id = self._task_for(next_action, source) if wants_action else None
        fields = {"name": name[:200], "outcome": (outcome or "").strip()[:500]}
        if kind == "content":
            fields |= {"kind": "content", "site": (site or "").strip()[:100]}
        self._event(pid, "create", fields, source)
        if task_id:
            self._event(pid, "next_action", {"task": task_id}, source)
        return self._get(pid)

    def set_stage(self, ref: str, stage: str, url: str = "", *, source: str) -> Project:
        """Move a content piece to idea | outline | draft | published.
        Published marks it done (with the URL, if given)."""
        stage = (stage or "").strip().lower()
        if stage not in CONTENT_STAGES:
            raise TaskError(
                f"Unknown stage {stage!r}. Use one of: {', '.join(CONTENT_STAGES)}."
            )
        p = self._content(ref)
        fields = {"stage": stage}
        if (url or "").strip():
            fields["url"] = url.strip()[:500]
        self._event(p.id, "stage", fields, source)
        return self._get(p.id)

    def add_note(self, ref: str, text: str, *, source: str) -> Project:
        text = (text or "").strip()
        if not text:
            raise TaskError("The note is empty.")
        if len(text) > 4000:
            raise TaskError(f"The note is {len(text)} characters; the maximum is 4000.")
        p = self._get(ref)
        self._event(p.id, "note", {"text": text}, source)
        return self._get(p.id)

    def link_note(self, ref: str, note_entry_id: int, *, source: str) -> Project:
        """Attach an existing #note entry. Linking it again is a no-op."""
        p = self._get(ref)
        db = self.logs.db
        row = db.raw_entry_by_id(note_entry_id)
        eff = db.effective_entries([row]) if row is not None else []
        if not eff or eff[0]["tag"] != "note":
            raise TaskError(f"entry:{note_entry_id} is not a #note entry.")
        if any(n.get("entry_id") == note_entry_id for n in p.notes):
            return p
        self._event(p.id, "link_note", {"entry_id": note_entry_id}, source)
        return self._get(p.id)

    def set_next_action(self, ref: str, next_action: str, *, source: str) -> Project:
        p = self._get(ref)
        if p.status != "active":
            raise TaskError(f"{p.id} is {p.status}; reactivate it first.")
        task_id = self._task_for(next_action, source)
        self._event(p.id, "next_action", {"task": task_id}, source)
        return self._get(p.id)

    def set_status(
        self, ref: str, status: str, reason: str = "", *, source: str
    ) -> Project:
        if status not in PROJECT_STATUSES:
            raise TaskError(
                f"Unknown project status {status!r}. Use one of: {', '.join(PROJECT_STATUSES)}."
            )
        reason = (reason or "").strip()
        if status == "dropped" and len(reason) < 3:
            raise TaskError("Dropping a project needs a reason.")
        p = self._get(ref)
        self._event(p.id, "status", {"status": status, "reason": reason[:500]}, source)
        return self._get(p.id)
