"""Due dates on #task entries.

Regression: "tomorrow bring the cups" was logged as a #task and never surfaced
again. The date phrase was never read, and the only thing that drained the
AgendaQueue was the morning agenda proposal, which is switched off. These tests
pin the deterministic parser, the scheduling (today → agenda, later → queue), the
morning delivery that runs without agenda generation, and the confirm path
through the low-confidence picker.
"""

import sys
import types
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "ops"))
from agenda import Agenda
from agenda_handlers import AgendaHandlers
from agenda_queue import AgendaQueue
from reclassify_handlers import ReclassifyHandlers
from task_due import TaskDue, describe_due, parse_due
from text_router import TextRouter

WED = date(2026, 12, 2)  # a Wednesday


@pytest.mark.parametrize(
    "text,due,rest",
    [
        ("tomorrow bring the cups", date(2026, 12, 3), "bring the cups"),
        ("bring the cups tomorrow.", date(2026, 12, 3), "bring the cups."),
        ("call mom tonight", WED, "call mom"),
        ("finish report today", WED, "finish report"),
        ("renew passport on Sunday", date(2026, 12, 6), "renew passport"),
        ("send invoice by next Monday", date(2026, 12, 7), "send invoice"),
        # Same weekday as today means next week, like 'queue for <day>'.
        ("review PR on Wednesday", date(2026, 12, 9), "review PR"),
        ("pay rent by fri", date(2026, 12, 4), "pay rent"),
        ("day after tomorrow dentist", date(2026, 12, 4), "dentist"),
        ("file taxes in 3 days", date(2026, 12, 5), "file taxes"),
        ("follow up in a week", date(2026, 12, 9), "follow up"),
        ("submit grant 2026-12-20", date(2026, 12, 20), "submit grant"),
    ],
)
def test_parse_due_finds_the_date_and_strips_the_phrase(text, due, rest):
    assert parse_due(text, WED) == (due, rest)


@pytest.mark.parametrize(
    "text",
    [
        "fix the bike",
        "I sat down and planned it",  # bare 'sat' is not Saturday
        "submit grant 2026-11-20",  # past dates are ignored
    ],
)
def test_parse_due_none_when_no_usable_date(text):
    assert parse_due(text, WED) == (None, text)


def test_describe_due():
    assert describe_due(WED, WED) == "today"
    assert describe_due(WED + timedelta(days=1), WED) == "tomorrow"
    assert describe_due(date(2026, 12, 6), WED) == "Sun 6 Dec"


# --- scheduling ---


def test_schedule_today_goes_on_agenda_later_goes_to_queue(tmp_path):
    agenda, queue = Agenda(str(tmp_path)), AgendaQueue(str(tmp_path))
    task_due = TaskDue(agenda, queue)
    today = date.today()

    assert task_due.schedule("call mom today", today) == today
    assert [i["text"] for i in agenda.get_open()] == ["call mom"]

    tomorrow = today + timedelta(days=1)
    assert task_due.schedule("tomorrow bring the cups", today) == tomorrow
    assert queue.load()[0]["text"] == "bring the cups"
    assert queue.load()[0]["date"] == tomorrow.isoformat()

    assert task_due.schedule("fix the bike", today) is None


def test_schedule_is_idempotent(tmp_path):
    """Logged, then confirmed in the picker: one queued item, not two."""
    queue = AgendaQueue(str(tmp_path))
    task_due = TaskDue(Agenda(str(tmp_path)), queue)
    task_due.schedule("tomorrow bring the cups")
    task_due.schedule("tomorrow bring the cups")
    assert len(queue.load()) == 1


def test_pop_due_includes_overdue_and_keeps_future(tmp_path):
    queue = AgendaQueue(str(tmp_path))
    today = date.today()
    queue.add("missed while bot was down", today - timedelta(days=2))
    queue.add("due today", today)
    queue.add("later", today + timedelta(days=1))

    popped = queue.pop_due()
    assert [i["text"] for i in popped] == ["missed while bot was down", "due today"]
    assert [i["text"] for i in queue.load()] == ["later"]


# --- morning delivery ---


def _agenda_feature(tmp_path, generation_enabled=False):
    bot = AsyncMock()
    feature = AgendaHandlers(
        bot,
        Agenda(str(tmp_path)),
        AgendaQueue(str(tmp_path)),
        gcal=MagicMock(),
        planner=MagicMock(),
        logs=MagicMock(),
        allowed_user=1,
        generation_enabled=generation_enabled,
    )
    return feature, bot


@pytest.mark.asyncio
async def test_deliver_due_works_with_generation_disabled(tmp_path):
    feature, bot = _agenda_feature(tmp_path, generation_enabled=False)
    today = date.today()
    feature.agenda.accept_items(["already on the agenda"], source="user")
    feature.queue.add("bring the cups", today)
    feature.queue.add("pay rent", today - timedelta(days=1))
    feature.queue.add("later thing", today + timedelta(days=3))

    await feature.deliver_due(1)

    open_texts = [i["text"] for i in feature.agenda.get_open()]
    assert "bring the cups" in open_texts and "pay rent" in open_texts
    assert [i["text"] for i in feature.queue.load()] == ["later thing"]

    kwargs = bot.send_message.await_args.kwargs
    assert "Due today" in kwargs["text"]
    assert "was due" in kwargs["text"]  # the overdue one is flagged
    assert "already on the agenda" not in kwargs["text"]
    # Buttons only for the two delivered items, numbered like the message.
    buttons = [b.text for row in kwargs["reply_markup"].inline_keyboard for b in row]
    assert buttons == ["✅ 1 Done", "❌ 1 Missed", "✅ 2 Done", "❌ 2 Missed"]


@pytest.mark.asyncio
async def test_deliver_due_is_silent_when_nothing_due(tmp_path):
    feature, bot = _agenda_feature(tmp_path)
    await feature.deliver_due(1)
    bot.send_message.assert_not_awaited()


# --- the two ways a task gets its due date ---


def _router(tmp_path):
    services = types.SimpleNamespace(
        logs=MagicMock(),
        agenda=Agenda(str(tmp_path)),
        queue=AgendaQueue(str(tmp_path)),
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
    router.logs.write.return_value = 7
    return router


@pytest.mark.asyncio
async def test_confident_task_is_queued_and_reply_shows_due(tmp_path):
    router = _router(tmp_path)
    reply = AsyncMock()

    await router.process_text("task: tomorrow bring the cups", reply)

    tomorrow = date.today() + timedelta(days=1)
    assert router.queue.load()[0]["text"] == "bring the cups"
    tag, content = router.logs.write.call_args.args
    assert (tag, content) == ("task", "tomorrow bring the cups")  # entry unchanged
    assert router.logs.write.call_args.kwargs["extra"]["due"] == tomorrow.isoformat()
    assert "due tomorrow" in reply.await_args.args[0]


@pytest.mark.asyncio
async def test_picker_confirming_task_schedules_it(tmp_path):
    """The reported case: the classifier was unsure, the picker confirmed
    #task — the due date must still be picked up."""
    logs = MagicMock()
    logs.db.entry_by_id.return_value = {
        "id": 5,
        "tag": "task",
        "content": "tomorrow bring the cups",
    }
    rc = ReclassifyHandlers(AsyncMock(), logs, allowed_user=1)
    queue = AgendaQueue(str(tmp_path))
    rc.task_due = TaskDue(Agenda(str(tmp_path)), queue)

    query = MagicMock()
    query.data = "rc:keep:5:task"
    query.from_user.id = 1
    query.answer = AsyncMock()
    query.edit_message_text = AsyncMock()
    await rc.handle_callback(types.SimpleNamespace(callback_query=query), None)

    assert queue.load()[0]["text"] == "bring the cups"
    assert "due tomorrow" in query.edit_message_text.await_args.args[0]

    # Confirming a non-task label schedules nothing.
    assert rc._schedule_if_task(5, "note") == ""
