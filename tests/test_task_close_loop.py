"""Closing the loop (tasks plan, commit 4): done + outcome + next step.

The next step is a new #task whose entry says which task it follows; the
done task's status event points at it. Both directions survive a replay.
"""

import sys
import types
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ops"))

import location  # noqa: E402
from agenda import Agenda  # noqa: E402
from logs import Logs  # noqa: E402
from ops_writes import OpsWrites, WriteError  # noqa: E402
from tasks import TaskError, TaskStore, TaskWriter  # noqa: E402
from text_router import TextRouter, _split_next_step  # noqa: E402

TODAY = date.today()


@pytest.fixture
def logs(tmp_path) -> Logs:
    location.init(str(tmp_path))
    return Logs(str(tmp_path))


def _task(logs, text="write to MuckRock"):
    return logs.write("task", text, extra={"due": TODAY.isoformat()})


def test_complete_links_both_ways(logs):
    writer = TaskWriter(logs, today=TODAY)
    tid = _task(logs)
    done, nxt = writer.complete(
        tid, "they want a PDF", "send the PDF tomorrow", source="t"
    )
    assert (done.status, done.status_note, done.next_task) == (
        "done",
        "they want a PDF",
        nxt.id,
    )
    assert nxt.follows == done.id
    assert nxt.due == (TODAY + timedelta(days=1)).isoformat()  # from the text
    assert nxt.title == "send the PDF"
    with pytest.raises(TaskError, match="already done"):
        writer.complete(tid, source="t")


def test_complete_without_next_step(logs):
    done, nxt = TaskWriter(logs, today=TODAY).complete(_task(logs), source="t")
    assert done.status == "done" and nxt is None and done.next_task is None


def test_links_survive_replay(tmp_path, logs):
    TaskWriter(logs, today=TODAY).complete(_task(logs), "ok", "next", source="t")
    before = {t.id: t.as_dict() for t in TaskStore(logs.db).all()}
    fresh = tmp_path / "replay"
    fresh.mkdir()
    for jsonl in Path(logs.log_dir).glob("*.jsonl"):
        (fresh / jsonl.name).write_text(jsonl.read_text())
    rebuilt = Logs(str(fresh))
    rebuilt.sync_jsonl_to_db()
    assert {t.id: t.as_dict() for t in TaskStore(rebuilt.db).all()} == before


@pytest.mark.parametrize(
    "text,expected",
    [
        ("sent the PDF → follow up Sunday", ("sent the PDF", "follow up Sunday")),
        ("sent it -> call Joy", ("sent it", "call Joy")),
        ("Sent it. Next: call Joy", ("Sent it.", "call Joy")),
        ("just done", ("just done", "")),
    ],
)
def test_split_next_step(text, expected):
    assert _split_next_step(text) == expected


@pytest.mark.asyncio
async def test_telegram_done_with_outcome_and_next(logs):
    services = types.SimpleNamespace(
        logs=logs,
        agenda=Agenda(logs),
        backlog=MagicMock(),
        reminders=MagicMock(),
        gcal=MagicMock(),
        weekly_goals=MagicMock(),
        planner=MagicMock(),
        hypotheses=MagicMock(),
        food_registry=MagicMock(),
    )
    router = TextRouter(
        bot=AsyncMock(), services=services, shabbat=MagicMock(), allowed_user=1
    )
    tid = _task(logs)
    reply = AsyncMock()
    await router.process_text("Done 1: They Replied → Send the PDF tomorrow", reply)
    tasks = {t.entry_id: t for t in TaskStore(logs.db).all()}
    assert tasks[tid].status_note == "They Replied"
    (nxt,) = [t for t in tasks.values() if t.follows == f"entry:{tid}"]
    assert nxt.title == "Send the PDF"
    assert "Next:" in reply.await_args.args[0]

    # plain "done 1" still marks it, no outcome, no next task
    other = _task(logs, "other")  # the only open item now
    await router.process_text("done 1", reply)
    task = TaskStore(logs.db).get(f"entry:{other}")
    assert (task.status, task.status_note, task.next_task) == ("done", "", None)


def test_mcp_complete_task(logs):
    writes = OpsWrites(logs, Agenda(logs), today=TODAY)
    tid = f"entry:{_task(logs)}"
    out = writes.complete_task(tid, outcome="ok", next_step="x", next_due="tomorrow")
    assert out["next_task"]["follows"] == tid
    assert out["next_task"]["due"] == (TODAY + timedelta(days=1)).isoformat()
    assert out["task"]["next_task"] == out["next_task"]["id"]
    with pytest.raises(WriteError, match="in the past"):
        writes.complete_task(f"entry:{_task(logs, 'y')}", next_due="2020-01-01")
