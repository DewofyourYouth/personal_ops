"""weekly_review.py — the Sunday review, assembled by rule (tasks plan, 6).

One pass over the task and project folds, the inbox and the legacy backlog,
grouped into what needs a decision. Nothing here writes: each item says which
disposition applies, and the decision is an ordinary task/inbox/project write
(reschedule, defer, someday, drop, triage, set_next_action).

No Telegram, MCP or LLM imports.
"""

from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from inbox import inbox_items
from projects import ProjectStore
from tasks import Task, TaskStore

MAX_LISTED = 15  # per section; the count is always the full number

DISPOSITIONS = {
    "do": "reschedule_task(task_id, due) — give it a day this week",
    "defer": "defer_task(task_id, until) — not this week (counted)",
    "someday": "set_task_status(task_id, 'someday') — keep, off the agenda",
    "drop": "drop_task(task_id, reason) — let it go, with why",
    "triage": "triage_inbox(entry_id, disposition) — task/someday/note/project/drop",
    "next_action": "set_next_action(project, next_action) — for a stalled project",
}


def _brief(t: Task) -> dict[str, Any]:
    out: dict[str, Any] = {"id": t.id, "text": t.title, "created": t.created}
    if t.due:
        out["due"] = t.due
    if t.deferrals:
        out["deferrals"] = t.deferrals
    if t.status_note:
        out["note"] = t.status_note
    if t.waiting_on is not None:
        out["waiting_on"] = t.waiting_on
        out["since"] = t.blocked_since
    return out


def _section(tasks: list[Task]) -> dict[str, Any]:
    return {"count": len(tasks), "items": [_brief(t) for t in tasks[:MAX_LISTED]]}


def build(db, log_dir: str | Path, today: date) -> dict[str, Any]:
    start = today - timedelta(days=7)
    lo, hi = start.isoformat(), today.isoformat()
    tasks = TaskStore(db).all()
    open_ = [t for t in tasks if t.status == "open"]
    in_week = [t for t in tasks if t.status_date and lo <= t.status_date <= hi]

    def by_status(s: str) -> list[Task]:
        return sorted(
            (t for t in in_week if t.status == s), key=lambda t: t.status_date or ""
        )

    overdue = sorted(
        (t for t in open_ if not t.blocked and t.due and t.due < hi),
        key=lambda t: (t.due or "", t.entry_id),
    )
    pushed = sorted((t for t in open_ if t.deferrals >= 2), key=lambda t: -t.deferrals)
    undated = sorted(
        (t for t in open_ if not t.blocked and t.due is None),
        key=lambda t: (t.created, t.entry_id),
    )
    waiting = sorted(
        (t for t in open_ if t.blocked), key=lambda t: t.blocked_since or ""
    )
    projects = ProjectStore(db).all()
    stalled = [p for p in projects if p.stalled]
    active = [p for p in projects if p.status == "active" and not p.stalled]
    inbox = inbox_items(db)
    backlog: list[str] = []
    fp = Path(log_dir) / "backlog.json"
    if fp.exists():
        try:
            backlog = [b["text"] for b in json.loads(fp.read_text())]
        except (ValueError, KeyError, TypeError):
            backlog = []

    return {
        "week": {"start": lo, "end": hi},
        "wins": {
            "done": _section(by_status("done")),
            "closed_with_next_step": sum(1 for t in by_status("done") if t.next_task),
        },
        "let_go": {
            "dropped": _section(by_status("dropped")),
            "missed": _section(by_status("missed")),
        },
        "needs_a_decision": {
            "inbox": {"count": len(inbox), "items": inbox[:MAX_LISTED]},
            "overdue": _section(overdue),
            "pushed_again_and_again": _section(pushed),
            "undated": _section(undated),
            "stalled_projects": [
                {
                    "id": p.id,
                    "name": p.name,
                    "last_action": p.next_action.title if p.next_action else None,
                }
                for p in stalled
            ],
        },
        "waiting": _section(waiting),
        "projects_moving": [
            {"id": p.id, "name": p.name, "next_action": p.next_action.title}
            for p in active
            if p.next_action
        ],
        "someday_count": sum(1 for t in tasks if t.status == "someday"),
        "legacy_backlog": backlog,
        "dispositions": DISPOSITIONS,
        "assumptions": {
            "week": "the 7 days before today, plus today, by status-event date",
            "overdue": "open, not blocked, due before today",
            "pushed_again_and_again": "open with 2+ deferrals",
            "undated": "open, not blocked, no due date: oldest first",
            "listed": f"at most {MAX_LISTED} items per section; count is the full number",
            "legacy_backlog": "backlog.json (/backlog) items, shown, not changed",
            "not_included": "old agenda-file suggestions (history only)",
        },
    }
