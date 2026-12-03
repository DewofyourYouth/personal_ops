"""Inbox capture/triage and the weekly review (tasks plan, commit 6)."""

import sys
import types
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ops"))

import location  # noqa: E402
import weekly_review  # noqa: E402
from agenda import Agenda  # noqa: E402
from inbox import Inbox, inbox_items  # noqa: E402
from logs import Logs  # noqa: E402
from ops_queries import OpsQueries  # noqa: E402
from ops_writes import OpsWrites, WriteError  # noqa: E402
from projects import ProjectStore, ProjectWriter  # noqa: E402
from task_handlers import TaskHandlers  # noqa: E402
from tasks import TaskError, TaskStore, TaskWriter  # noqa: E402
from text_router import TextRouter  # noqa: E402

TODAY = date.today()


@pytest.fixture
def logs(tmp_path) -> Logs:
    location.init(str(tmp_path))
    return Logs(str(tmp_path))


@pytest.fixture
def inbox(logs) -> Inbox:
    return Inbox(logs, today=TODAY)


def _tasks(logs):
    return {t.title: t for t in TaskStore(logs.db).all()}


@pytest.mark.asyncio
async def test_inbox_prefix_captures_without_classifying(logs):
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
    await router.process_text("inbox: call the plumber tomorrow maybe", AsyncMock())
    (item,) = inbox_items(logs.db)
    assert item["text"] == "call the plumber tomorrow maybe"
    assert _tasks(logs) == {}  # not a task, not scheduled


def test_triage_task_takes_the_date_from_the_text(logs, inbox):
    eid = inbox.capture("call the plumber tomorrow", source="t")
    assert inbox.triage(eid, "task", source="t").startswith("a task due")
    assert inbox_items(logs.db) == []
    task = _tasks(logs)["call the plumber"]
    assert task.due == (TODAY + timedelta(days=1)).isoformat()
    with pytest.raises(TaskError, match="not in the inbox"):
        inbox.triage(eid, "note", source="t")


def test_triage_someday_note_drop_project(logs, inbox):
    a, b, c, d = (
        inbox.capture(t, source="t") for t in ("learn Go", "idea", "junk", "book OPI")
    )
    inbox.triage(a, "someday", source="t")
    inbox.triage(b, "note", source="t")
    with pytest.raises(TaskError, match="needs a reason"):
        inbox.triage(c, "drop", source="t")
    inbox.triage(c, "drop", reason="not mine", source="t")
    ProjectWriter(logs, TODAY).create("OPI", "", "first step", source="t")
    inbox.triage(d, "project", project="OPI", source="t")

    assert inbox_items(logs.db) == []
    assert _tasks(logs)["learn Go"].status == "someday"
    assert [r["tag"] for r in logs.db.entries_by_tag("note")] == ["note"]
    assert ProjectStore(logs.db).find("OPI").next_action.title == "book OPI"
    # the dropped one is retracted, not deleted: the raw row is still there
    assert logs.db.raw_entry_by_id(c)["content"] == "junk"


def test_weekly_review_sections(logs):
    w = TaskWriter(logs, today=TODAY)
    done = logs.write("task", "shipped it")
    w.complete(done, "ok", "follow up", source="t")
    dropped = logs.write("task", "meh")
    w.drop(dropped, "not worth it", source="t")
    logs.write("task", "late", extra={"due": (TODAY - timedelta(days=4)).isoformat()})
    pushed = logs.write("task", "pushed", extra={"due": TODAY.isoformat()})
    w.defer(pushed, source="t")
    w.defer(pushed, TODAY + timedelta(days=3), source="t")
    blocked = logs.write("task", "waits")
    w.block(blocked, "Joy", source="t")
    ProjectWriter(logs, TODAY).create("Stuck", "", "only step", source="t")
    (stuck,) = ProjectStore(logs.db).all()
    w.set_status(stuck.next_action.entry_id, "done", source="t")
    Inbox(logs, TODAY).capture("a thought", source="t")

    r = weekly_review.build(logs.db, logs.log_dir, TODAY)
    need = r["needs_a_decision"]
    assert r["wins"]["done"]["count"] == 2 and r["wins"]["closed_with_next_step"] == 1
    assert r["let_go"]["dropped"]["items"][0]["note"] == "not worth it"
    assert [t["text"] for t in need["overdue"]["items"]] == ["late"]
    assert need["pushed_again_and_again"]["items"][0]["deferrals"] == 2
    assert [t["text"] for t in need["undated"]["items"]] == ["follow up"]
    assert [p["name"] for p in need["stalled_projects"]] == ["Stuck"]
    assert need["inbox"]["count"] == 1
    assert r["waiting"]["items"][0]["waiting_on"] == "Joy"


def test_mcp_capture_triage_review(logs):
    writes = OpsWrites(logs, Agenda(logs), today=TODAY)
    queries = OpsQueries(logs.db, logs.log_dir)
    eid = writes.capture("think about Sukkot")["entry_id"]
    assert [i["id"] for i in queries.list_inbox()["items"]] == [eid]
    out = writes.triage_inbox(eid, "task", due="tomorrow")
    assert "due" in out["result"]
    assert queries.get_weekly_review()["needs_a_decision"]["inbox"]["count"] == 0
    with pytest.raises(WriteError, match="Unknown disposition"):
        writes.triage_inbox(writes.capture("x")["entry_id"], "later")


@pytest.mark.asyncio
async def test_telegram_inbox_and_review_buttons(logs):
    feature = TaskHandlers(AsyncMock(), logs, allowed_user=1)
    eid = Inbox(logs, TODAY).capture("a thought", source="t")
    query = MagicMock(data=f"ib_task:{eid}")
    query.answer = AsyncMock()
    query.edit_message_text = AsyncMock()
    await feature.handle_inbox(MagicMock(callback_query=query), MagicMock())
    query.edit_message_text.assert_awaited_with(
        "📥 Inbox empty.", parse_mode="HTML", reply_markup=None
    )

    # the new undated task is a decision in the review
    tid = _tasks(logs)["a thought"].entry_id
    await feature.send_review(1)
    texts = [c.kwargs["text"] for c in feature.bot.send_message.await_args_list]
    assert "Weekly review" in texts[0] and "a thought" in texts[1]
    query.data = f"wr_today:{tid}"
    await feature.handle_review(MagicMock(callback_query=query), MagicMock())
    assert _tasks(logs)["a thought"].due == feature.tasks.today().isoformat()
