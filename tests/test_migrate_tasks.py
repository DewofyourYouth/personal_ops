"""One-time agenda/queue → tasks migration (tasks plan 1d): append-only,
idempotent, and it never touches what it only reports."""

import json
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ops"))

import location  # noqa: E402
from logs import Logs  # noqa: E402
from migrate_tasks import apply, build_plan  # noqa: E402
from tasks import TaskStore  # noqa: E402

TODAY = date.today()


@pytest.fixture
def logs(tmp_path) -> Logs:
    location.init(str(tmp_path))
    return Logs(str(tmp_path))


def _file(logs, day: date, items):
    (Path(logs.log_dir) / f"{day}-agenda.json").write_text(json.dumps({"items": items}))


def test_migration_appends_only_and_is_idempotent(logs):
    d = Path(logs.log_dir)
    yesterday = TODAY - timedelta(days=1)
    two_days_ago = datetime.now(location.current_tz()) - timedelta(days=2)
    ticked = logs.write(
        "task", "email Joy", extra={"due": yesterday.isoformat()}, when=two_days_ago
    )
    undated = logs.write("task", "renew passport")
    _file(
        logs,
        yesterday,
        [
            {"id": 0, "text": "email Joy", "status": "done"},
            {"id": 1, "text": "old planner idea", "status": "open"},
        ],
    )
    _file(logs, TODAY, [{"id": 0, "text": "call the plumber", "status": "open"}])
    (d / "agenda-queue.json").write_text(
        json.dumps(
            [
                {
                    "date": (TODAY + timedelta(days=2)).isoformat(),
                    "text": "Renew passport",
                }
            ]
        )
    )
    (d / "backlog.json").write_text(json.dumps([{"id": "a1", "text": "learn Go"}]))
    files_before = {p.name: p.read_text() for p in d.glob("*.json")}

    plan = build_plan(logs.db, d, TODAY)
    assert [(i, s) for i, _, s, _ in plan.ticks] == [(ticked, "done")]
    assert plan.reschedule == [
        (undated, "renew passport", (TODAY + timedelta(days=2)).isoformat())
    ]
    assert plan.create == [("call the plumber", TODAY.isoformat())]
    assert plan.stale == [(yesterday.isoformat(), "old planner idea")]
    assert plan.backlog == ["learn Go"]

    apply(plan, logs)
    tasks = {t.title: t for t in TaskStore(logs.db).all()}
    assert tasks["email Joy"].status == "done"
    assert tasks["renew passport"].due == (TODAY + timedelta(days=2)).isoformat()
    assert tasks["call the plumber"].due == TODAY.isoformat()
    assert "old planner idea" not in tasks

    again = build_plan(logs.db, d, TODAY)
    assert (again.ticks, again.reschedule, again.create) == ([], [], [])
    assert {p.name: p.read_text() for p in d.glob("*.json")} == files_before
