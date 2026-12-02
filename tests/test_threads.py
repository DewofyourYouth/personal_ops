"""Phase 5c: split once then freeze; corrections are operations on numbered
entries, applied by code; threads and swipe-replies pick the target.

The model calls (split_message, propose_corrections) are replaced by fakes:
what's pinned here is everything code does with their output — validation,
append-only application, untouched entries staying untouched, and which
thread a follow-up targets.
"""

import sys
import types
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "ops"))
import location
import text_router
import threads as th
from agenda import Agenda
from agenda_queue import AgendaQueue
from logs import Logs
from text_router import TextRouter


@pytest.fixture
def logs(tmp_path):
    location.init(str(tmp_path))
    return Logs(str(tmp_path))


# --- gate ---


@pytest.mark.parametrize(
    "text",
    [
        "2 is a task",
        "no, it was 60 minutes",
        "actually make that a win",
        "the second one should be a note",
        "delete 3",
        "that was a task",
        "#1 → insight",
    ],
)
def test_gate_catches_corrections(text):
    assert th.looks_like_correction(text)


@pytest.mark.parametrize(
    "text",
    ["shipped the deploy", "call the plumber tomorrow", "done 2", "felt great today"],
)
def test_gate_lets_ordinary_logs_through(text):
    assert not th.looks_like_correction(text)


# --- operations ---

ENTRIES = [
    {"n": 1, "tag": "win", "content": "shipped the deploy"},
    {"n": 2, "tag": "note", "content": "call the plumber"},
]


@pytest.mark.parametrize(
    "ops,msg",
    [
        ([{"op": "correct", "item": 5, "tag": "task"}], "not one of"),
        ([{"op": "correct", "item": 2, "tag": "nonsense"}], "not a known tag"),
        ([{"op": "rewrite", "item": 1}], "unknown operation"),
    ],
)
def test_bad_operations_are_rejected(ops, msg):
    with pytest.raises(th.OperationError, match=msg):
        th.validate_operations(ops, ENTRIES)


def test_noop_operations_are_dropped():
    ops = [{"op": "correct", "item": 1, "tag": "win", "content": "shipped the deploy"}]
    assert th.validate_operations(ops, ENTRIES) == []


def test_apply_changes_only_the_named_entry(logs):
    ids = [
        logs.write("win", "shipped the deploy"),
        logs.write("note", "call the plumber"),
    ]
    entries = th.numbered_entries(logs.db, ids)
    ops = th.validate_operations([{"op": "correct", "item": 2, "tag": "task"}], entries)

    lines = th.apply_operations(logs, ids, ops, entries)

    assert lines == ["✏️ 2: #note → #task"]  # echo only what changed
    assert logs.db.entry_by_id(ids[1])["tag"] == "task"
    assert logs.db.raw_entry_by_id(ids[1])["tag"] == "note"  # append-only
    assert logs.db.entry_by_id(ids[0])["tag"] == "win"  # untouched
    label = logs.db.query("SELECT * FROM label_events")[0]
    assert (label["from_label"], label["to_label"], label["source"]) == (
        "note",
        "task",
        "user_text",
    )


def test_retract_keeps_numbering(logs):
    ids = [logs.write("win", "a"), logs.write("note", "b")]
    entries = th.numbered_entries(logs.db, ids)
    th.apply_operations(logs, ids, [{"op": "retract", "item": 1}], entries)
    assert th.numbered_entries(logs.db, ids) == [
        {"n": 1, "retracted": True},
        {"n": 2, "tag": "note", "content": "b"},
    ]


# --- targeting ---


def _propose(ops):
    return AsyncMock(return_value=ops)


@pytest.mark.asyncio
async def test_open_thread_correction_and_unrelated_message_closes(logs):
    store = th.ThreadStore(logs.db)
    ids = [logs.write("note", "call the plumber")]
    store.open_thread(1, ids, [{"role": "user", "text": "call the plumber"}])

    lines = await th.try_correct(
        store,
        logs,
        _propose([{"op": "correct", "item": 1, "tag": "task"}]),
        1,
        "that's a task",
    )
    assert lines == ["✏️ 1: #note → #task"]

    # Not a correction per the model → None, and the thread is closed.
    assert (
        await th.try_correct(store, logs, _propose([]), 1, "no more coffee after 2pm")
        is None
    )
    assert store.current(1) is None


@pytest.mark.asyncio
async def test_ordinary_message_never_calls_the_model(logs):
    store = th.ThreadStore(logs.db)
    store.open_thread(1, [logs.write("note", "x")], [])
    propose = _propose([{"op": "retract", "item": 1}])
    assert await th.try_correct(store, logs, propose, 1, "shipped the deploy") is None
    propose.assert_not_awaited()


@pytest.mark.asyncio
async def test_swipe_reply_targets_that_message_even_without_gate(logs):
    store = th.ThreadStore(logs.db)
    old = [logs.write("note", "from this morning")]
    store.remember_message(1, 555, old)
    store.open_thread(1, [logs.write("win", "newer thread")], [])

    lines = await th.try_correct(
        store,
        logs,
        _propose([{"op": "correct", "item": 1, "tag": "insight"}]),
        1,
        "insight",
        555,
    )
    assert lines == ["✏️ 1: #note → #insight"]
    assert logs.db.entry_by_id(old[0])["tag"] == "insight"


def test_thread_times_out(logs, monkeypatch):
    store = th.ThreadStore(logs.db)
    store.open_thread(1, [1], [])
    later = (
        datetime.now(location.current_tz()) + th.THREAD_TIMEOUT + timedelta(minutes=1)
    )
    monkeypatch.setattr(th, "_now", lambda: later)
    assert store.current(1) is None


# --- split ---


def test_split_lines_strips_bullets():
    assert th.split_lines("- shipped it\n2) call mom\n\n") == ["shipped it", "call mom"]
    assert th.split_lines("just one line") == []


def test_validate_split_only_accepts_verbatim_full_coverage():
    text = "Shipped the deploy today. Also need to call the plumber tomorrow."
    good = ["Shipped the deploy today.", "need to call the plumber tomorrow."]
    assert th.validate_split(text, good) == good
    reworded = ["Deployed today", "Call plumber tomorrow"]
    assert th.validate_split(text, reworded) == []
    dropped = ["Shipped the deploy today.", "call"]  # loses most of the text
    assert th.validate_split(text, dropped) == []
    assert th.validate_split(text, [text]) == []  # one item = no split


# --- through the router ---


def _router(logs, tmp_path, tags):
    services = types.SimpleNamespace(
        logs=logs,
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
    router.threads = th.ThreadStore(logs.db)

    async def classify(text):
        return tags[text], text, None

    router._classify_entry_with_llm = classify
    return router


def _reply():
    counter = iter(range(100, 200))

    async def reply(msg, **kw):
        return types.SimpleNamespace(message_id=next(counter), text=msg)

    return AsyncMock(side_effect=reply)


@pytest.mark.asyncio
async def test_multi_line_message_is_split_numbered_then_corrected(
    logs, tmp_path, monkeypatch
):
    router = _router(
        logs, tmp_path, {"shipped the deploy": "win", "call the plumber": "note"}
    )
    reply = _reply()

    await router.process_text("shipped the deploy\ncall the plumber", reply, chat_id=1)

    echo = reply.await_args.args[0]
    assert echo.startswith("Logged 2:")
    assert (
        "1. #win — shipped the deploy" in echo and "2. #note — call the plumber" in echo
    )
    ids = [r["id"] for r in logs.db.query("SELECT id FROM entries ORDER BY id")]
    assert len(ids) == 2

    monkeypatch.setattr(
        text_router,
        "propose_corrections",
        AsyncMock(return_value=[{"op": "correct", "item": 2, "tag": "task"}]),
    )
    await router.process_text("2 is a task", reply, chat_id=1)

    assert reply.await_args.args[0] == "✏️ 2: #note → #task"
    assert [logs.db.entry_by_id(i)["tag"] for i in ids] == ["win", "task"]
    # Frozen: the correction added no entries.
    assert len(logs.db.query("SELECT id FROM entries")) == 2


@pytest.mark.asyncio
async def test_split_falls_back_whole_when_an_item_needs_its_own_flow(logs, tmp_path):
    router = _router(
        logs,
        tmp_path,
        {"had eggs": "food", "felt good": "checkin", "had eggs\nfelt good": "checkin"},
    )
    reply = _reply()
    await router.process_text("had eggs\nfelt good", reply, chat_id=1)
    rows = logs.db.query("SELECT tag, content FROM entries")
    assert [(r["tag"], r["content"]) for r in rows] == [
        ("checkin", "had eggs\nfelt good")
    ]


@pytest.mark.asyncio
async def test_bot_reply_is_mapped_for_swipe_reply(logs, tmp_path):
    router = _router(logs, tmp_path, {"call the plumber": "note"})
    reply = _reply()
    await router.process_text("call the plumber", reply, chat_id=1)
    entry_id = logs.db.query("SELECT id FROM entries")[0]["id"]
    assert router.threads.entries_for_message(1, 100) == [entry_id]
