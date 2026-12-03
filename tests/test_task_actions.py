"""Reschedule, defer, drop and notes on tasks (tasks plan, commit 2).

All of them are task events: nothing about the #task entry changes. The fold
is the only place their meaning lives, so it's pinned here; MCP and Telegram
are checked to go through the same writer.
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
from agenda_handlers import AgendaHandlers  # noqa: E402
from logs import Logs  # noqa: E402
from ops_queries import OpsQueries  # noqa: E402
from ops_writes import OpsWrites, WriteError  # noqa: E402
from tasks import TaskError, TaskStore, TaskWriter  # noqa: E402
from text_router import TextRouter  # noqa: E402

TODAY = date.today()


@pytest.fixture
def logs(tmp_path) -> Logs:
    location.init(str(tmp_path))
    return Logs(str(tmp_path))


@pytest.fixture
def writer(logs) -> TaskWriter:
    return TaskWriter(logs, today=TODAY)


def _task(logs, text="call the plumber", due=TODAY):
    return logs.write("task", text, extra={"due": due.isoformat()} if due else None)


# --- the fold ---


def test_defer_moves_the_due_date_and_counts(logs, writer):
    tid = _task(logs)
    writer.defer(tid, source="t")
    task = writer.defer(tid, TODAY + timedelta(days=5), "waiting on a form", source="t")
    assert (task.due, task.deferrals) == ((TODAY + timedelta(days=5)).isoformat(), 2)
    assert task.status == "open"
    assert Agenda(logs, today=TODAY).get_open() == []  # off today's agenda


def test_reschedule_is_not_a_deferral_and_can_undate(logs, writer):
    tid = _task(logs)
    task = writer.reschedule(tid, TODAY + timedelta(days=2), source="t")
    assert task.deferrals == 0
    assert writer.reschedule(tid, None, source="t").due is None


@pytest.mark.parametrize(
    "call,message",
    [
        (lambda w, t: w.defer(t, TODAY, source="t"), "later day"),
        (lambda w, t: w.drop(t, "", source="t"), "needs a reason"),
        (lambda w, t: w.add_note(t, "  ", source="t"), "empty"),
        (lambda w, t: w.defer(999, source="t"), "not a task"),
    ],
)
def test_validation(logs, writer, call, message):
    tid = _task(logs)
    with pytest.raises(TaskError, match=message):
        call(writer, tid)
    assert logs.db.query("SELECT id FROM task_events") == []


def test_only_open_tasks_are_deferred(logs, writer):
    tid = _task(logs)
    writer.set_status(tid, "done", source="t")
    with pytest.raises(TaskError, match="is done, not open"):
        writer.defer(tid, source="t")


def test_drop_keeps_the_reason_and_the_task(logs, writer):
    tid = _task(logs)
    task = writer.drop(tid, "no longer relevant", source="t")
    assert (task.status, task.status_note) == ("dropped", "no longer relevant")
    writer.drop(tid, "again", source="t")  # already dropped: no second event
    assert len(logs.db.query("SELECT id FROM task_events")) == 1
    # set_status("dropped") goes through the same rule
    with pytest.raises(TaskError, match="needs a reason"):
        writer.set_status(_task(logs, "other"), "dropped", source="t")


def test_notes_written_and_linked(logs, writer):
    tid = _task(logs)
    note_id = logs.write("note", "DocumentCloud wants a PDF")
    writer.add_note(tid, "emailed them", source="t")
    writer.link_note(tid, note_id, source="t")
    writer.link_note(tid, note_id, source="t")  # no-op
    logs.correct_entry(note_id, {"content": "DocumentCloud wants a PDF/A"}, reason="t")
    task = TaskStore(logs.db).get(f"entry:{tid}")
    assert [n["text"] for n in task.notes] == [
        "emailed them",
        "DocumentCloud wants a PDF/A",  # the note's current text
    ]
    assert len(logs.db.query("SELECT id FROM task_events")) == 2


def test_link_note_refuses_a_non_note(logs, writer):
    tid = _task(logs)
    with pytest.raises(TaskError, match="not a #note"):
        writer.link_note(tid, tid, source="t")


def test_replay_from_jsonl_rebuilds_the_same_task(tmp_path, logs, writer):
    """JSONL is the recovery log: the new ops must survive a rebuild."""
    tid = _task(logs)
    writer.defer(tid, source="t")
    writer.add_note(tid, "n", source="t")
    before = TaskStore(logs.db).get(f"entry:{tid}").as_dict()
    fresh = tmp_path / "replay"
    fresh.mkdir()
    for jsonl in Path(logs.log_dir).glob("*.jsonl"):
        (fresh / jsonl.name).write_text(jsonl.read_text())
    rebuilt = Logs(str(fresh))
    rebuilt.sync_jsonl_to_db()
    assert TaskStore(rebuilt.db).get(f"entry:{tid}").as_dict() == before


# --- MCP ---


def test_mcp_task_tools_and_list_tasks(logs):
    writes = OpsWrites(logs, Agenda(logs), today=TODAY)
    tid = f"entry:{_task(logs)}"
    out = writes.defer_task(tid, reason="busy")
    assert out["task"]["deferrals"] == 1 and "assumptions" in out
    writes.add_task_note(tid, "context")
    note = logs.write("note", "linked")
    writes.link_note(tid, f"entry:{note}")
    (task,) = OpsQueries(logs.db, logs.log_dir).list_tasks()["tasks"]
    assert task["deferrals"] == 1
    assert [n["text"] for n in task["notes"]] == ["context", "linked"]
    writes.drop_task(tid, "not needed")
    assert OpsQueries(logs.db, logs.log_dir).list_tasks(status="dropped")["tasks"][0]["id"] == tid
    with pytest.raises(WriteError, match="needs a reason"):
        writes.drop_task(f"entry:{_task(logs, 'x')}", "")
    with pytest.raises(WriteError, match="in the past"):
        writes.reschedule_task(f"entry:{_task(logs, 'y')}", "2020-01-01")


# --- Telegram ---


def _router(logs) -> TextRouter:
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
    return TextRouter(
        bot=AsyncMock(), services=services, shabbat=MagicMock(), allowed_user=1
    )


@pytest.mark.asyncio
async def test_telegram_task_commands(logs):
    router = _router(logs)
    a, b, c = (_task(logs, t) for t in ("alpha", "beta", "gamma"))
    reply = AsyncMock()

    await router.process_text("Note 1: Called Them At Noon", reply)
    await router.process_text("drop 2 Not Worth It", reply)  # beta (2nd open)
    await router.process_text("push 2 to sunday", reply)  # gamma is 2nd now
    await router.process_text("not today 1", reply)  # alpha

    tasks = {t.title: t for t in TaskStore(logs.db).all()}
    assert [n["text"] for n in tasks["alpha"].notes] == ["Called Them At Noon"]
    assert (tasks["beta"].status, tasks["beta"].status_note) == (
        "dropped",
        "Not Worth It",
    )
    assert date.fromisoformat(tasks["gamma"].due).weekday() == 6
    assert tasks["alpha"].due == (TODAY + timedelta(days=1)).isoformat()
    # none of these were logged as entries
    assert {r["tag"] for r in logs.db.query("SELECT tag FROM entries")} == {"task"}

    _task(logs, "delta")
    reply.reset_mock()
    await router.process_text("drop 1", reply)
    assert "Why drop it?" in reply.await_args.args[0]


@pytest.mark.asyncio
async def test_defer_button(logs):
    tid = _task(logs)
    feature = AgendaHandlers(
        AsyncMock(),
        Agenda(logs),
        gcal=MagicMock(),
        planner=MagicMock(),
        logs=logs,
        allowed_user=1,
    )
    query = MagicMock(data=f"ag_defer:{tid}")
    query.answer = AsyncMock()
    query.edit_message_text = AsyncMock()
    update = MagicMock(callback_query=query)
    await feature.handle_agenda_callback(update, MagicMock())
    assert TaskStore(logs.db).get(f"entry:{tid}").deferrals == 1
    query.edit_message_text.assert_awaited_with("✅ All items resolved.")
