"""Phase 5b confidence gate: unsure classifications are logged straight away
and checked in one evening batch, not with a picker tap per message.

Pins: an unsure entry is written with its guess and a `review` marker and no
picker; an unsure #task isn't scheduled until the review confirms it; pending
= unsure entries with no label_event yet (a Reclassify tap or a Claude
correction counts), never retracted ones; the batch is silent when empty;
✅ / ✅ All / 🏷 do what they say and the message shrinks as items are done.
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
from agenda_queue import AgendaQueue
from logs import Logs
from reclassify_handlers import ReclassifyHandlers
from review_handlers import ReviewHandlers, pending_review
from task_due import TaskDue
from text_router import TextRouter


def _setup(tmp_path):
    location.init(str(tmp_path))
    logs = Logs(str(tmp_path))
    agenda, queue = Agenda(str(tmp_path)), AgendaQueue(str(tmp_path))
    services = types.SimpleNamespace(
        logs=logs,
        agenda=agenda,
        queue=queue,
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
    rc = ReclassifyHandlers(AsyncMock(), logs, allowed_user=1)
    rc.task_due = TaskDue(agenda, queue)
    router.reclassify = rc
    review = ReviewHandlers(AsyncMock(), logs, rc, allowed_user=1)
    return router, rc, review, logs, queue


def _unsure(router, tag: str):
    async def classify(text):
        return tag, text, 0.3

    router._classify_entry_with_llm = classify


@pytest.mark.asyncio
async def test_unsure_entry_is_logged_with_guess_and_no_picker(tmp_path):
    router, _, _, logs, _ = _setup(tmp_path)
    _unsure(router, "note")
    reply = AsyncMock()

    await router.process_text("the boiler thing", reply)

    text = reply.await_args.args[0]
    assert "in tonight's review" in text
    buttons = [
        b.callback_data
        for row in reply.await_args.kwargs["reply_markup"].inline_keyboard
        for b in row
    ]
    assert not any(c.startswith(("rc:keep", "rc:set")) for c in buttons)  # no picker
    [entry] = pending_review(logs.db)
    assert entry["tag"] == "note"
    assert '"guess": "note"' in entry["extra"]


@pytest.mark.asyncio
async def test_unsure_task_waits_for_review_then_is_scheduled(tmp_path):
    router, _, review, logs, queue = _setup(tmp_path)
    _unsure(router, "task")
    await router.process_text("tomorrow bring the cups", AsyncMock())
    assert queue.load() == []  # not scheduled on a guess

    [entry] = pending_review(logs.db)
    query = MagicMock()
    query.data = f"rv:ok:{entry['id']}"
    query.from_user.id = 1
    query.message.reply_markup.inline_keyboard = []
    query.answer = AsyncMock()
    query.edit_message_text = AsyncMock()
    await review.handle_callback(types.SimpleNamespace(callback_query=query), None)

    assert queue.load()[0]["date"] == (date.today() + timedelta(days=1)).isoformat()
    assert pending_review(logs.db) == []
    assert "Review done" in query.edit_message_text.await_args.args[0]


def _flagged(logs, tag, text):
    return logs.write(tag, text, extra={"review": {"guess": tag, "confidence": 0.3}})


def test_pending_skips_labelled_and_retracted_and_shows_corrections(tmp_path):
    _, rc, _, logs, _ = _setup(tmp_path)
    tapped = _flagged(logs, "note", "reclassified in the chat")
    gone = _flagged(logs, "note", "retracted")
    fixed = _flagged(logs, "note", "corrected by Claude, no label yet")
    waiting = _flagged(logs, "insight", "still waiting")
    logs.write("note", "confident, never flagged")

    rc.apply_reclassify(tapped, "task")
    logs.retract_entry(gone, "mistake", source="telegram")
    logs.correct_entry(fixed, {"content": "new text"}, "typo")

    pending = pending_review(logs.db)
    assert [e["id"] for e in pending] == [fixed, waiting]
    assert pending[0]["content"] == "new text"


@pytest.mark.asyncio
async def test_batch_is_silent_when_empty_and_numbered_otherwise(tmp_path):
    _, _, review, logs, _ = _setup(tmp_path)
    assert await review.send_review(1) is False
    review.bot.send_message.assert_not_awaited()

    _flagged(logs, "note", "first")
    _flagged(logs, "insight", "second")
    assert await review.send_review(1) is True
    kwargs = review.bot.send_message.await_args.kwargs
    assert "2 unsure tags" in kwargs["text"] and "1. <b>#note</b>" in kwargs["text"]
    labels = [b.text for row in kwargs["reply_markup"].inline_keyboard for b in row]
    assert labels == ["✅ 1 #note", "🏷 1", "✅ 2 #insight", "🏷 2", "✅ All as guessed"]


@pytest.mark.asyncio
async def test_all_confirms_only_the_items_in_the_message(tmp_path):
    _, _, review, logs, _ = _setup(tmp_path)
    a = _flagged(logs, "note", "first")
    b = _flagged(logs, "insight", "second")
    later = _flagged(logs, "note", "arrived after the batch was sent")

    query = MagicMock()
    query.data = f"rv:all:{b}"
    query.from_user.id = 1
    query.message.reply_markup.inline_keyboard = []
    query.answer = AsyncMock()
    query.edit_message_text = AsyncMock()
    await review.handle_callback(types.SimpleNamespace(callback_query=query), None)

    assert [e["id"] for e in pending_review(logs.db)] == [later]
    events = logs.db.query("SELECT ref_entry_id, event_type FROM label_events")
    assert sorted((e["ref_entry_id"], e["event_type"]) for e in events) == [
        (a, "confirm"),
        (b, "confirm"),
    ]


@pytest.mark.asyncio
async def test_pick_sends_that_entrys_picker(tmp_path):
    _, _, review, logs, _ = _setup(tmp_path)
    entry_id = _flagged(logs, "note", "which is it")
    query = MagicMock()
    query.data = f"rv:pick:{entry_id}"
    query.from_user.id = 1
    query.message.chat_id = 1
    query.answer = AsyncMock()
    await review.handle_callback(types.SimpleNamespace(callback_query=query), None)

    markup = review.bot.send_message.await_args.kwargs["reply_markup"]
    data = [b.callback_data for row in markup.inline_keyboard for b in row]
    assert f"rc:keep:{entry_id}:note" in data
