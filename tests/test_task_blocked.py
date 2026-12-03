"""Blocked / waiting-on tasks (tasks plan, commit 3).

A blocked task leaves the actionable agenda, is listed by /waiting, and is
nudged from its nudge date on. Unblocking puts it first on today's agenda.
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
from task_handlers import TaskHandlers  # noqa: E402
from tasks import TaskError, TaskStore, TaskWriter, nudges_due, record  # noqa: E402
from text_router import TextRouter  # noqa: E402

TODAY = date.today()


@pytest.fixture
def logs(tmp_path) -> Logs:
    location.init(str(tmp_path))
    return Logs(str(tmp_path))


@pytest.fixture
def writer(logs) -> TaskWriter:
    return TaskWriter(logs, today=TODAY)


def _task(logs, text, due=TODAY):
    return logs.write("task", text, extra={"due": due.isoformat()})


def _get(logs, tid):
    return TaskStore(logs.db).get(f"entry:{tid}")


def test_blocked_leaves_the_agenda_and_unblock_puts_it_first(logs, writer):
    a = _task(logs, "older", TODAY - timedelta(days=3))
    b = _task(logs, "waits")
    writer.block(b, "Everlaw's reply", source="t")
    agenda = Agenda(logs, today=TODAY)
    assert [i["text"] for i in agenda.get_open()] == ["older"]
    task = _get(logs, b)
    assert (task.waiting_on, task.blocked_since) == (
        "Everlaw's reply",
        TODAY.isoformat(),
    )
    assert task.nudge_after == (TODAY + timedelta(days=3)).isoformat()

    writer.unblock(b, "they replied", source="t")
    items = agenda.get_open()
    assert [i["text"] for i in items] == ["waits", "older"]  # unblocked first
    assert items[0]["priority"] and not _get(logs, b).blocked
    assert a  # the late one is still there, second


def test_reblocking_keeps_since_and_updates_the_nudge(logs, writer):
    tid = _task(logs, "x")
    writer.block(tid, "Joy", source="t")
    task = writer.snooze_nudge(tid, 7, source="t")
    assert task.blocked_since == TODAY.isoformat()
    assert task.nudge_after == (TODAY + timedelta(days=7)).isoformat()
    assert task.waiting_on == "Joy"


def test_done_clears_blocked(logs, writer):
    tid = _task(logs, "x")
    writer.block(tid, "Joy", source="t")
    task = writer.set_status(tid, "done", source="t")
    assert not task.blocked and task.as_dict().get("blocked") is None


@pytest.mark.parametrize(
    "call,message",
    [
        (lambda w, t: w.block(t, " ", source="t"), "waiting on"),
        (lambda w, t: w.block(t, "Joy", TODAY, source="t"), "after today"),
        (lambda w, t: w.unblock(t, source="t"), "isn't blocked"),
        (lambda w, t: w.snooze_nudge(t, source="t"), "isn't blocked"),
    ],
)
def test_validation(logs, writer, call, message):
    tid = _task(logs, "x")
    with pytest.raises(TaskError, match=message):
        call(writer, tid)


def test_nudges_due_by_date(logs):
    a, b = _task(logs, "a"), _task(logs, "b")
    for tid, nudge in ((a, TODAY), (b, TODAY + timedelta(days=1))):
        record(
            logs,
            tid,
            "block",
            source="t",
            fields={"waiting_on": "w", "nudge_after": nudge.isoformat()},
        )
    assert [t.title for t in nudges_due(TaskStore(logs.db).all(), TODAY)] == ["a"]


@pytest.mark.asyncio
async def test_nudge_job_and_buttons(logs):
    tid = _task(logs, "follow up with Everlaw")
    record(
        logs,
        tid,
        "block",
        source="t",
        fields={"waiting_on": "Everlaw", "nudge_after": TODAY.isoformat()},
    )
    bot = AsyncMock()
    feature = TaskHandlers(bot, logs, allowed_user=1)
    await feature.nudge_blocked(1)
    kwargs = bot.send_message.await_args.kwargs
    assert "Still waiting" in kwargs["text"] and "Everlaw" in kwargs["text"]
    buttons = [
        b.callback_data for row in kwargs["reply_markup"].inline_keyboard for b in row
    ]
    assert buttons == [f"tb_unblock:{tid}", f"tb_snooze:{tid}"]

    query = MagicMock(data=f"tb_snooze:{tid}")
    query.answer = AsyncMock()
    query.edit_message_text = AsyncMock()
    await feature.handle_callback(MagicMock(callback_query=query), MagicMock())
    assert _get(logs, tid).nudge_after > TODAY.isoformat()

    query.data = f"tb_unblock:{tid}"
    await feature.handle_callback(MagicMock(callback_query=query), MagicMock())
    assert not _get(logs, tid).blocked
    query.edit_message_text.assert_awaited_with("✅ Nothing is waiting any more.")

    bot.send_message.reset_mock()
    await feature.nudge_blocked(1)  # nothing blocked: silent
    bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_waiting_text_command(logs):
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
    tid = _task(logs, "get the quote")
    reply = AsyncMock()
    await router.process_text("Waiting 1 on Relativity Sales", reply)
    assert _get(logs, tid).waiting_on == "Relativity Sales"
    assert "/waiting" in reply.await_args.args[0]


def test_mcp_block_and_unblock(logs):
    writes = OpsWrites(logs, Agenda(logs), today=TODAY)
    tid = f"entry:{_task(logs, 'x')}"
    out = writes.block_task(tid, "Joy", nudge_after="tomorrow")
    assert (
        out["task"]["blocked"]["nudge_after"] == (TODAY + timedelta(days=1)).isoformat()
    )
    out = writes.unblock_task(tid)
    assert out["task"]["priority"] is True and "blocked" not in out["task"]
    with pytest.raises(WriteError, match="isn't blocked"):
        writes.unblock_task(tid)
