"""Due dates on #task entries.

Regression: "tomorrow bring the cups" was logged as a #task and never surfaced
again. These tests pin the deterministic parser, the due date stored on the
task (no agenda/queue files), the morning delivery that runs without agenda
generation, and the confirm path through the low-confidence picker.
"""

import sys
import types
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "ops"))
import location
from agenda import Agenda
from agenda_handlers import AgendaHandlers
from logs import Logs
from reclassify_handlers import ReclassifyHandlers
from task_due import describe_due, parse_due
from tasks import TaskDue, TaskStore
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


@pytest.fixture
def logs(tmp_path) -> Logs:
    location.init(str(tmp_path))
    return Logs(str(tmp_path))


def test_due_for_parses_without_side_effects(logs):
    today = date.today()
    assert TaskDue.due_for("call mom today", today) == today
    assert TaskDue.due_for("tomorrow bring the cups", today) == today + timedelta(1)
    assert TaskDue.due_for("fix the bike", today) is None
    assert not list(Path(logs.log_dir).glob("*agenda*.json"))


def test_schedule_records_the_due_date_once(logs):
    """Logged, then confirmed in the picker: one reschedule event, not two."""
    entry_id = logs.write("task", "tomorrow bring the cups")
    task_due = TaskDue(logs)
    task_due.schedule(entry_id, "tomorrow bring the cups")
    task_due.schedule(entry_id, "tomorrow bring the cups")
    [task] = TaskStore(logs.db).all()
    assert task.due == (date.today() + timedelta(days=1)).isoformat()
    assert len(logs.db.query("SELECT id FROM task_events")) == 1


# --- morning delivery ---


def _agenda_feature(logs, generation_enabled=False):
    bot = AsyncMock()
    feature = AgendaHandlers(
        bot,
        Agenda(logs),
        gcal=MagicMock(),
        planner=MagicMock(),
        logs=logs,
        allowed_user=1,
        generation_enabled=generation_enabled,
    )
    return feature, bot


@pytest.mark.asyncio
async def test_deliver_due_works_with_generation_disabled(logs):
    feature, bot = _agenda_feature(logs, generation_enabled=False)
    today = date.today()
    feature.agenda.add(["bring the cups"], today)
    feature.agenda.add(["pay rent"], today - timedelta(days=1))
    feature.agenda.add(["later thing"], today + timedelta(days=3))

    await feature.deliver_due(1)

    kwargs = bot.send_message.await_args.kwargs
    assert "Due today" in kwargs["text"]
    assert "pay rent" in kwargs["text"] and "bring the cups" in kwargs["text"]
    assert "was due" in kwargs["text"]  # the overdue one is flagged
    assert "later thing" not in kwargs["text"]
    buttons = [b.text for row in kwargs["reply_markup"].inline_keyboard for b in row]
    assert buttons == ["✅ 1 Done", "❌ 1 Missed", "⏭ 1", "✅ 2 Done", "❌ 2 Missed", "⏭ 2"]


@pytest.mark.asyncio
async def test_overdue_task_stays_until_resolved(logs):
    """Nothing silently drops off: an overdue open task is delivered again the
    next morning, and stops once it's ticked."""
    feature, bot = _agenda_feature(logs)
    [item] = feature.agenda.add(["pay rent"], date.today() - timedelta(days=3))
    await feature.deliver_due(1)
    assert "pay rent" in bot.send_message.await_args.kwargs["text"]
    assert feature.agenda.mark_status(item["id"], "done")
    bot.send_message.reset_mock()
    await feature.deliver_due(1)
    bot.send_message.assert_not_awaited()
    # ...but it still shows on today's status as done today.
    assert [i["status"] for i in feature.agenda.get_status()] == ["done"]


@pytest.mark.asyncio
async def test_deliver_due_is_silent_when_nothing_due(logs):
    feature, bot = _agenda_feature(logs)
    await feature.deliver_due(1)
    bot.send_message.assert_not_awaited()


# --- the two ways a task gets its due date ---


def _router(logs):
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
async def test_confident_task_gets_its_due_date_and_reply_shows_it(logs):
    router = _router(logs)
    reply = AsyncMock()

    await router.process_text("task: tomorrow bring the cups", reply)

    tomorrow = date.today() + timedelta(days=1)
    [task] = TaskStore(logs.db).all()
    assert task.text == "tomorrow bring the cups"  # entry unchanged
    assert (task.title, task.due) == ("bring the cups", tomorrow.isoformat())
    assert "due tomorrow" in reply.await_args.args[0]
    # One identity: tomorrow's agenda shows the task itself, by its entry id.
    [item] = Agenda(logs).items_for(tomorrow)
    assert item["id"] == task.entry_id


@pytest.mark.asyncio
async def test_picker_confirming_task_schedules_it(logs):
    """The reported case: the classifier was unsure, the picker confirmed
    #task — the due date must still be picked up."""
    entry_id = logs.write("task", "tomorrow bring the cups")
    rc = ReclassifyHandlers(AsyncMock(), logs, allowed_user=1)
    rc.task_due = TaskDue(logs)

    query = MagicMock()
    query.data = f"rc:keep:{entry_id}:task"
    query.from_user.id = 1
    query.answer = AsyncMock()
    query.edit_message_text = AsyncMock()
    await rc.handle_callback(types.SimpleNamespace(callback_query=query), None)

    [task] = TaskStore(logs.db).all()
    assert task.due == (date.today() + timedelta(days=1)).isoformat()
    assert "due tomorrow" in query.edit_message_text.await_args.args[0]

    # Confirming a non-task label schedules nothing.
    assert rc._schedule_if_task(entry_id, "note") == ""
