"""Projects with exactly one next action (tasks plan, commit 5).

The next action is derived: the last task set as next action, followed along
its close-the-loop chain. So finishing it with a next step moves the project
on, and a project whose next action isn't open is stalled.
"""

import sys
import types
from datetime import date
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ops"))

import location  # noqa: E402
from agenda import Agenda  # noqa: E402
from logs import Logs  # noqa: E402
from ops_queries import OpsQueries  # noqa: E402
from ops_writes import OpsWrites, WriteError  # noqa: E402
from projects import ProjectStore, ProjectWriter  # noqa: E402
from task_handlers import TaskHandlers  # noqa: E402
from tasks import TaskError, TaskWriter  # noqa: E402
from text_router import TextRouter  # noqa: E402

TODAY = date.today()


@pytest.fixture
def logs(tmp_path) -> Logs:
    location.init(str(tmp_path))
    return Logs(str(tmp_path))


@pytest.fixture
def pw(logs) -> ProjectWriter:
    return ProjectWriter(logs, today=TODAY)


def test_create_needs_a_next_action_and_makes_the_task(logs, pw):
    with pytest.raises(TaskError, match="needs a next action"):
        pw.create("Levantine OPI", "booked", "", source="t")
    p = pw.create("Levantine OPI", "booked", "email the tester", source="t")
    assert p.id == "project:levantine-opi"
    assert p.next_action.title == "email the tester" and not p.stalled
    with pytest.raises(TaskError, match="already exists"):
        pw.create("levantine opi", "", "x", source="t")


def test_completing_with_a_next_step_moves_the_project_on(logs, pw):
    p = pw.create("OPI", "", "email the tester", source="t")
    tw = TaskWriter(logs, today=TODAY)
    _, nxt = tw.complete(p.next_action.entry_id, "sent", "book a slot", source="t")
    p = ProjectStore(logs.db).find("OPI")
    assert p.next_action.id == nxt.id and not p.stalled
    assert len(p.tasks) == 2

    tw.complete(nxt.entry_id, "booked", source="t")  # no next step
    p = ProjectStore(logs.db).find("OPI")
    assert p.stalled and p.next_action.status == "done"


def test_one_next_action_replaces_the_last(logs, pw):
    p = pw.create("OPI", "", "first", source="t")
    tid = f"entry:{logs.write('task', 'existing task')}"
    p = pw.set_next_action("opi", tid, source="t")
    assert p.next_action.id == tid
    assert p.tasks[-1] == tid and len(p.tasks) == 2


def test_blocked_next_action_is_waiting_not_stalled(logs, pw):
    p = pw.create("OPI", "", "first", source="t")
    TaskWriter(logs, today=TODAY).block(p.next_action.entry_id, "Joy", source="t")
    assert not ProjectStore(logs.db).find("OPI").stalled


def test_status_and_validation(logs, pw):
    pw.create("OPI", "", "first", source="t")
    with pytest.raises(TaskError, match="needs a reason"):
        pw.set_status("OPI", "dropped", source="t")
    p = pw.set_status("OPI", "someday", source="t")
    assert p.status == "someday" and not p.stalled
    with pytest.raises(TaskError, match="reactivate"):
        pw.set_next_action("OPI", "x", source="t")
    with pytest.raises(TaskError, match="No project matches"):
        pw.set_next_action("nope", "x", source="t")
    done = TaskWriter(logs, today=TODAY)
    tid = logs.write("task", "closed one")
    done.set_status(tid, "done", source="t")
    pw.set_status("OPI", "active", source="t")
    with pytest.raises(TaskError, match="not an open task"):
        pw.set_next_action("OPI", f"entry:{tid}", source="t")


def test_mcp_projects_and_list_tasks_shows_project(logs):
    writes = OpsWrites(logs, Agenda(logs), today=TODAY)
    queries = OpsQueries(logs.db, logs.log_dir)
    out = writes.create_project("Content", "a post a week", "outline the post")
    assert "one_next_action" in out["assumptions"]
    writes.create_project("Done one", "", "x")
    writes.set_project_status("Done one", "done")
    listed = queries.list_projects()["projects"]
    assert [p["name"] for p in listed] == ["Content"]
    assert len(queries.list_projects(include_closed=True)["projects"]) == 2
    (task,) = [
        t for t in queries.list_tasks()["tasks"] if t["text"] == "outline the post"
    ]
    assert task["project"] == "Content"
    with pytest.raises(WriteError, match="No project matches"):
        writes.set_next_action("nope", "x")


@pytest.mark.asyncio
async def test_telegram_projects(logs):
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
    reply = AsyncMock()
    await router.process_text("new project Levantine OPI → Email the tester", reply)
    await router.process_text("next opi: Book a slot", reply)
    p = ProjectStore(logs.db).find("Levantine OPI")
    assert p.next_action.title == "Book a slot"

    text = TaskHandlers(AsyncMock(), logs, 1).projects_text()
    assert "Levantine OPI → Book a slot" in text

    # "next …:" that names no project is an ordinary message, not an error
    reply.reset_mock()
    await router.process_text("next week: think about Sukkot", reply)
    assert "No project" not in str(reply.await_args)
