"""migrate_tasks.py — one-time move from agenda/queue files to tasks (1d).

Until tasks plan 1b, a dated #task was also copied into the day's
`YYYY-MM-DD-agenda.json` or into `agenda-queue.json`, matched only by text, and
ticking the copy never touched the task. This script only ever APPENDS (new
#task entries and task events); it never edits or deletes a file or a row:

1. Queued items (`agenda-queue.json`) and today's/future agenda-file items
   still open → each becomes its task's due date: an open task with the same
   title gets a `reschedule` event, otherwise a new #task is written with that
   due date (source "migration").
2. A done/missed tick on an agenda copy of a #task that never got a status of
   its own → a `status` event on the task ("from agenda tick on <day>").
3. Reported, not touched: past days' open agenda items that match no task
   (old suggestions nobody ticked), and the backlog (still used by /backlog).

Safe to re-run: it skips anything already reflected in the tasks.

    python ops/migrate_tasks.py            # dry run: print what would happen
    python ops/migrate_tasks.py --apply    # append the events
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

from tasks import TaskStore, match_agenda, record

SOURCE = "migration"


def _key(text: str) -> str:
    return " ".join(text.lower().split())


@dataclass
class Plan:
    reschedule: list[tuple[int, str, str]] = field(
        default_factory=list
    )  # id, title, due
    create: list[tuple[str, str]] = field(default_factory=list)  # text, due
    ticks: list[tuple[int, str, str, str]] = field(
        default_factory=list
    )  # id, title, status, day
    stale: list[tuple[str, str]] = field(default_factory=list)  # day, text
    backlog: list[str] = field(default_factory=list)


def _agenda_files(log_dir: Path) -> dict[str, list[dict]]:
    out = {}
    for fp in sorted(log_dir.glob("*-agenda.json")):
        day = fp.name[: -len("-agenda.json")]
        try:
            items = json.loads(fp.read_text()).get("items", [])
        except (ValueError, AttributeError):
            continue
        out[day] = [
            {**i, "id": f"agenda:{day}:{i.get('id')}", "date": day}
            for i in items
            if isinstance(i, dict) and i.get("text")
        ]
    return out


def build_plan(db, log_dir: Path, today: date) -> Plan:
    plan = Plan()
    tasks = TaskStore(db).all()
    files = _agenda_files(log_dir)
    every_item = [i for items in files.values() for i in items]
    copies = match_agenda(tasks, every_item)

    # 2. agenda ticks → task status (latest tick per task wins)
    ticked: dict[int, tuple[str, str]] = {}
    for item in every_item:
        task = copies.get(item["id"])
        if (
            task
            and task.status_from == "default"
            and item.get("status") in ("done", "missed")
        ):
            prev = ticked.get(task.entry_id)
            if prev is None or item["date"] >= prev[1]:
                ticked[task.entry_id] = (item["status"], item["date"])
    by_id = {t.entry_id: t for t in tasks}
    plan.ticks = [
        (eid, by_id[eid].title, status, day)
        for eid, (status, day) in sorted(ticked.items())
    ]

    # 1. what still has to surface on a day: queue + open items today or later
    wanted: dict[str, tuple[str, str]] = {}  # key → (text, due)
    queue_fp = log_dir / "agenda-queue.json"
    if queue_fp.exists():
        try:
            for q in json.loads(queue_fp.read_text()):
                wanted.setdefault(_key(q["text"]), (q["text"], q["date"]))
        except (ValueError, KeyError, TypeError):
            pass
    for day, items in files.items():
        if day < today.isoformat():
            continue
        for i in items:
            if i.get("status", "open") == "open":
                wanted.setdefault(_key(i["text"]), (i["text"], day))
    open_by_title = {_key(t.title): t for t in tasks if t.status == "open"}
    for key, (text, due) in wanted.items():
        task = open_by_title.get(key)
        if task is None:
            plan.create.append((text, due))
        elif task.due != due:
            plan.reschedule.append((task.entry_id, task.title, due))

    # 3. report only
    for day, items in files.items():
        if day >= today.isoformat():
            continue
        for i in items:
            if i.get("status", "open") == "open" and i["id"] not in copies:
                plan.stale.append((day, i["text"]))
    backlog_fp = log_dir / "backlog.json"
    if backlog_fp.exists():
        try:
            plan.backlog = [b["text"] for b in json.loads(backlog_fp.read_text())]
        except (ValueError, KeyError, TypeError):
            pass
    return plan


def apply(plan: Plan, logs) -> None:
    for entry_id, _title, due in plan.reschedule:
        record(logs, entry_id, "reschedule", source=SOURCE, fields={"due": due})
    for text, due in plan.create:
        logs.write("task", text, extra={"due": due}, source=SOURCE)
    for entry_id, _title, status, day in plan.ticks:
        record(
            logs,
            entry_id,
            "status",
            status=status,
            note=f"from agenda tick on {day}",
            source=SOURCE,
        )


def report(plan: Plan) -> str:
    lines = [f"Due dates to record on existing tasks ({len(plan.reschedule)}):"]
    lines += [f"  entry:{i} {t!r} → due {d}" for i, t, d in plan.reschedule]
    lines.append(
        f"New #task entries for queued/agenda-only items ({len(plan.create)}):"
    )
    lines += [f"  {t!r} due {d}" for t, d in plan.create]
    lines.append(f"Statuses taken from agenda ticks ({len(plan.ticks)}):")
    lines += [f"  entry:{i} {t!r} → {s} (ticked {d})" for i, t, s, d in plan.ticks]
    lines.append(
        f"NOT touched — past agenda items left open, matching no task ({len(plan.stale)}):"
    )
    lines += [f"  {d} {t!r}" for d, t in plan.stale]
    lines.append(f"NOT touched — backlog items ({len(plan.backlog)}):")
    lines += [f"  {t!r}" for t in plan.backlog]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--apply", action="store_true", help="append the events")
    parser.add_argument("--log-dir", default=os.path.join(os.getcwd(), "ops", "log"))
    args = parser.parse_args(argv)

    import location
    from logs import Logs

    location.init(args.log_dir)
    logs = Logs(args.log_dir)
    plan = build_plan(logs.db, Path(args.log_dir), date.today())
    print(report(plan))
    if args.apply:
        apply(plan, logs)
        print("\nApplied.")
    else:
        print("\nDry run: nothing written. Re-run with --apply.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
