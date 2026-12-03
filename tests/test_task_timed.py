"""Time-of-day nudges (tasks plan, commit 8).

A task with `at` ("21:30" or "bedtime") is sent by Telegram at that time on
days it's on the agenda and open, once a day, within a grace window. The
risky parts: time parsing, the window, sending twice, and a repeat keeping
its time.
"""

import sys
import types
from datetime import date, datetime, time, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ops"))

import location  # noqa: E402
from agenda import Agenda  # noqa: E402
from config import Config  # noqa: E402
from logs import Logs  # noqa: E402
from ops_writes import OpsWrites, WriteError  # noqa: E402
from task_handlers import TaskHandlers  # noqa: E402
from tasks import TaskError, TaskStore, TaskWriter, timed_due  # noqa: E402
from text_router import TextRouter  # noqa: E402
from time_of_day import due_now, parse_at  # noqa: E402

TODAY = date.today()
BEDTIME = time(20, 0)


@pytest.fixture
def logs(tmp_path) -> Logs:
    location.init(str(tmp_path))
    return Logs(str(tmp_path))


def _task(logs, text="read with Moshe Noach", due=TODAY):
    extra = {"due": due.isoformat()} if due else None
    return logs.write("task", text, extra=extra)


def _at(day: date, hh: int, mm: int = 0) -> datetime:
    return datetime.combine(day, time(hh, mm), tzinfo=location.current_tz())


# --- parsing and the window ---


@pytest.mark.parametrize(
    "text,stored",
    [
        ("bedtime", "bedtime"),
        ("at bedtime", "bedtime"),
        ("21:30", "21:30"),
        ("9pm", "21:00"),
        ("9:15 PM", "21:15"),
        ("12am", "00:00"),
        ("12pm", "12:00"),
        ("7", "07:00"),
    ],
)
def test_parse_at(text, stored):
    assert parse_at(text) == stored


@pytest.mark.parametrize("text", ["", "soon", "25:00", "13pm", "9:75"])
def test_parse_at_rejects(text):
    with pytest.raises(ValueError):
        parse_at(text)


def test_window_opens_at_the_time_and_closes_two_hours_later():
    assert not due_now("bedtime", _at(TODAY, 19, 59), BEDTIME)
    assert due_now("bedtime", _at(TODAY, 20, 0), BEDTIME)
    assert due_now("bedtime", _at(TODAY, 21, 59), BEDTIME)
    assert not due_now("bedtime", _at(TODAY, 22, 0), BEDTIME)  # stale after a restart
    assert due_now("15:00", _at(TODAY, 15, 30), BEDTIME)


def test_bad_bedtime_setting_fails_loudly(monkeypatch):
    monkeypatch.setenv("OPS_BOT_TOKEN", "t")
    monkeypatch.setenv("OPS_CHAT_ID", "1")
    monkeypatch.setenv("OPS_BEDTIME", "late")
    with pytest.raises(ValueError, match="OPS_BEDTIME"):
        Config.from_env()
    monkeypatch.setenv("OPS_BEDTIME", "19:45")
    assert Config.from_env().bedtime == time(19, 45)


# --- the task side ---


def test_set_at_dates_an_undated_task_and_can_be_removed(logs):
    writer = TaskWriter(logs, today=TODAY)
    tid = _task(logs, due=None)
    task = writer.set_at(tid, "bedtime", source="t")
    assert (task.at, task.due) == ("bedtime", TODAY.isoformat())
    assert task.as_dict()["at"] == "bedtime"
    assert writer.set_at(tid, "off", source="t").at is None
    with pytest.raises(TaskError, match="Can't read"):
        writer.set_at(tid, "whenever", source="t")


def test_timed_due_only_open_tasks_on_todays_agenda(logs):
    writer = TaskWriter(logs, today=TODAY)
    now = _at(TODAY, 20, 5)
    due_today = _task(logs, "a")
    tomorrow = _task(logs, "b", due=TODAY + timedelta(days=1))
    done = _task(logs, "c")
    blocked = _task(logs, "d")
    for tid in (due_today, tomorrow, done, blocked):
        writer.set_at(tid, "bedtime", source="t")
    writer.set_status(done, "done", source="t")
    writer.block(blocked, "Joy", source="t")
    hits = timed_due(TaskStore(logs.db).all(), now, BEDTIME)
    assert [t.entry_id for t in hits] == [due_today]


def test_a_repeat_keeps_its_time(logs):
    writer = TaskWriter(logs, today=TODAY)
    tid = _task(logs)
    writer.set_repeat(tid, "daily", source="t")
    writer.set_at(tid, "bedtime", source="t")
    done = writer.set_status(tid, "done", source="t")
    nxt = writer.get(done.repeat_next)
    assert nxt.at == "bedtime"
    assert nxt.due == (TODAY + timedelta(days=1)).isoformat()


# --- Telegram ---


@pytest.mark.asyncio
async def test_send_timed_sends_once_and_buttons_work(logs):
    h = TaskHandlers(bot=AsyncMock(), logs=logs, allowed_user=1)
    tid = _task(logs)
    TaskWriter(logs).set_repeat(tid, "daily", source="t")
    TaskWriter(logs).set_at(tid, "bedtime", source="t")
    sent: set[str] = set()
    now = _at(TODAY, 20, 1)

    await h.send_timed(1, now, BEDTIME, sent, sent.add)
    await h.send_timed(1, now, BEDTIME, sent, sent.add)  # a minute later
    assert h.bot.send_message.await_count == 1
    msg = h.bot.send_message.await_args.kwargs
    assert "Bedtime" in msg["text"] and "Moshe Noach" in msg["text"]
    buttons = [b.callback_data for b in msg["reply_markup"].inline_keyboard[0]]
    assert buttons == [f"tt_done:{tid}", f"tt_missed:{tid}", f"tt_defer:{tid}"]

    query = types.SimpleNamespace(
        data=f"tt_done:{tid}", answer=AsyncMock(), edit_message_text=AsyncMock()
    )
    update = types.SimpleNamespace(callback_query=query)
    await h.handle_timed(update, None)
    assert TaskStore(logs.db).get(f"entry:{tid}").status == "done"
    assert "Next one is scheduled" in query.edit_message_text.await_args.args[0]

    await h.handle_timed(update, None)  # a second tap changes nothing
    events = [
        e for e in TaskStore(logs.db).get(f"entry:{tid}").events if e["op"] == "status"
    ]
    assert len(events) == 1


@pytest.mark.asyncio
async def test_telegram_nudge_command(logs):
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
    tid = _task(logs, "Read with Moshe Noach", due=None)
    reply = AsyncMock()
    await router.process_text("nudge moshe noach at bedtime", reply)
    assert "bedtime" in reply.await_args.args[0]
    assert TaskStore(logs.db).get(f"entry:{tid}").at == "bedtime"

    await router.process_text("nudge 1 at 9:30pm", reply)
    assert TaskStore(logs.db).get(f"entry:{tid}").at == "21:30"

    await router.process_text("nudge 1 off", reply)
    assert TaskStore(logs.db).get(f"entry:{tid}").at is None


def test_mcp_set_task_time(logs):
    writes = OpsWrites(logs, Agenda(logs), today=TODAY)
    tid = f"entry:{_task(logs)}"
    out = writes.set_task_time(tid, "bedtime")
    assert out["task"]["at"] == "bedtime"
    assert "OPS_BEDTIME" in out["assumptions"]["this_write"]
    with pytest.raises(WriteError):
        writes.set_task_time(tid, "later")
