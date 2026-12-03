"""migrate_content.py — one-time move of existing writing into content pieces (9).

Before the content area, post ideas were #task entries with #note entries
next to them, linked only by their wording ("Idea for the Rav Tzadok
explainer: …"). This script turns the ones named in the tasks plan into
content pieces (projects with kind "content", stage idea). It only ever
APPENDS project events; the task and note entries are untouched:

- the task becomes the piece's next action (if it's still open);
- the notes are linked to the piece (shown with their current text).

Safe to re-run: an existing piece is not created again, and linking a note
twice is a no-op.

    python ops/migrate_content.py            # dry run: print what would happen
    python ops/migrate_content.py --apply    # append the events
"""

from __future__ import annotations

import argparse
import os
import sys

from projects import ProjectStore, ProjectWriter, slug
from tasks import TaskStore

SOURCE = "migration"

PIECES = [
    {
        "title": "Rav Tzadok explainer",
        "site": "",
        "outcome": "An explainer on Rav Tzadok and Tzidkas HaTzaddik for "
        "non-Jewish readers",
        "task": 4029,
        "notes": [4030, 4031, 4032, 4033, 4034, 4036],
    },
    {
        "title": "Personal Ops post",
        "site": "dewofyouryouth",
        "outcome": "Almost retiring Personal Ops, finding it was an interface "
        "problem, and what changed",
        "task": 4028,
        "notes": [],
    },
]


def plan(db) -> list[str]:
    """What --apply would do, one line each."""
    existing = {p.id for p in ProjectStore(db).all()}
    tasks = {t.entry_id: t for t in TaskStore(db).all()}
    lines = []
    for piece in PIECES:
        pid = f"project:{slug(piece['title'])}"
        task = tasks.get(piece["task"])
        if pid in existing:
            lines.append(f"{pid}: exists; only missing note links are added")
            continue
        action = (
            f"next action entry:{piece['task']}"
            if task and task.status == "open"
            else f"no next action (entry:{piece['task']} is "
            f"{task.status if task else 'not a task'})"
        )
        lines.append(
            f"{pid}: create (idea), {action}, link notes {piece['notes'] or 'none'}"
        )
    return lines


def apply(logs) -> None:
    writer = ProjectWriter(logs)
    tasks = {t.entry_id: t for t in TaskStore(logs.db).all()}
    for piece in PIECES:
        pid = f"project:{slug(piece['title'])}"
        if ProjectStore(logs.db).find(pid) is None:
            task = tasks.get(piece["task"])
            open_task = task is not None and task.status == "open"
            writer.create(
                piece["title"],
                piece["outcome"],
                f"entry:{piece['task']}" if open_task else "",
                source=SOURCE,
                kind="content",
                site=piece["site"],
            )
        for note_id in piece["notes"]:
            writer.link_note(pid, note_id, source=SOURCE)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--apply", action="store_true", help="append the events")
    parser.add_argument("--log-dir", default=os.path.join(os.getcwd(), "ops", "log"))
    args = parser.parse_args(argv)

    import location
    from logs import Logs

    location.init(args.log_dir)
    logs = Logs(args.log_dir)
    print("\n".join(plan(logs.db)))
    if args.apply:
        apply(logs)
        print("\nApplied.")
    else:
        print("\nDry run: nothing written. Re-run with --apply.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
