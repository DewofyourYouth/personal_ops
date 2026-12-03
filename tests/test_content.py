"""Content area (tasks plan, commit 9).

A piece of writing is a project with kind "content": a stage (idea →
outline → draft → published), its notes kept together, and the same one
next action. The rules worth guarding: ideas aren't stalled, published means
done, notes show their current text, and the migration is safe to re-run.
"""

import sys
import types
from datetime import date
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ops"))

import location  # noqa: E402
import migrate_content  # noqa: E402
from agenda import Agenda  # noqa: E402
from logs import Logs  # noqa: E402
from ops_queries import OpsQueries  # noqa: E402
from ops_writes import OpsWrites, WriteError  # noqa: E402
from projects import ProjectStore, ProjectWriter  # noqa: E402
from task_handlers import TaskHandlers  # noqa: E402
from tasks import TaskError  # noqa: E402
from text_router import TextRouter  # noqa: E402

TODAY = date.today()


@pytest.fixture
def logs(tmp_path) -> Logs:
    location.init(str(tmp_path))
    return Logs(str(tmp_path))


def _piece(logs, title="Rav Tzadok explainer", next_action=""):
    return ProjectWriter(logs, today=TODAY).create(
        title, "", next_action, source="t", kind="content", site="dewofyouryouth"
    )


def test_an_idea_needs_no_next_action_a_project_does(logs):
    p = _piece(logs)
    assert (p.kind, p.stage, p.status, p.stalled) == (
        "content",
        "idea",
        "active",
        False,
    )
    with pytest.raises(TaskError, match="next action"):
        ProjectWriter(logs).create("Real project", "", "", source="t")


def test_from_outline_on_it_needs_a_next_action(logs):
    w = ProjectWriter(logs, today=TODAY)
    p = _piece(logs)
    assert w.set_stage(p.id, "outline", source="t").stalled
    assert not w.set_next_action(p.id, "list the five sections", source="t").stalled


def test_published_is_done_and_moving_back_reopens(logs):
    w = ProjectWriter(logs, today=TODAY)
    p = _piece(logs, next_action="write it")
    p = w.set_stage(p.id, "published", "https://example.com/post", source="t")
    assert (p.status, p.url) == ("done", "https://example.com/post")
    p = w.set_stage(p.id, "draft", source="t")
    assert (p.status, p.url) == ("active", "https://example.com/post")
    with pytest.raises(TaskError, match="Unknown stage"):
        w.set_stage(p.id, "polished", source="t")


def test_stage_is_content_only(logs):
    ProjectWriter(logs).create("OPI", "", "book it", source="t")
    with pytest.raises(TaskError, match="not a content piece"):
        ProjectWriter(logs).set_stage("OPI", "draft", source="t")


def test_notes_keep_their_current_text(logs):
    w = ProjectWriter(logs, today=TODAY)
    p = _piece(logs)
    note = logs.write("note", "Idea: the Negaim mishnah turned on its head")
    task = logs.write("task", "not a note")
    w.link_note(p.id, note, source="t")
    w.link_note(p.id, note, source="t")  # no-op
    w.add_note(p.id, "keep it under 2,000 words", source="t")
    logs.correct_entry(note, {"content": "Idea: Negaim, read inside out"}, reason="t")
    notes = ProjectStore(logs.db).find(p.id).notes
    assert [n["text"] for n in notes] == [
        "Idea: Negaim, read inside out",
        "keep it under 2,000 words",
    ]
    with pytest.raises(TaskError, match="not a #note"):
        w.link_note(p.id, task, source="t")


def test_content_and_projects_lists_are_separate(logs):
    ProjectWriter(logs).create("OPI", "", "book it", source="t")
    _piece(logs)
    h = TaskHandlers(bot=AsyncMock(), logs=logs, allowed_user=1)
    assert "OPI" in h.projects_text() and "Rav Tzadok" not in h.projects_text()
    content = h.content_text()
    assert "Rav Tzadok explainer" in content and "OPI" not in content
    assert "💡" in content and "dewofyouryouth" in content


@pytest.mark.asyncio
async def test_telegram_post_commands(logs):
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
    await router.process_text(
        "new post Shadal and Benamozegh → reread the letters", reply
    )
    p = ProjectStore(logs.db).find("Shadal")
    assert p.stage == "idea" and p.next_action.title == "reread the letters"

    await router.process_text("post shadal: draft", reply)
    assert ProjectStore(logs.db).find("Shadal").stage == "draft"

    await router.process_text("post shadal: note Open with the 1863 letter", reply)
    assert (
        ProjectStore(logs.db).find("Shadal").notes[0]["text"]
        == "Open with the 1863 letter"
    )

    await router.process_text("post shadal: published https://x.example/p", reply)
    assert ProjectStore(logs.db).find("Shadal").status == "done"
    assert "published" in reply.await_args.args[0]

    # "post <something that isn't a piece>: draft" is just a message
    assert not await router._try_project_command("post office: draft", reply)


def test_mcp_content_tools(logs):
    writes = OpsWrites(logs, Agenda(logs), today=TODAY)
    out = writes.create_content("Rav Tzadok explainer", site="dewofyouryouth")
    pid = out["project"]["id"]
    assert out["project"]["stage"] == "idea" and out["project"]["next_action"] is None
    assert writes.set_content_stage(pid, "outline")["project"]["stalled"] is True
    note = logs.write("note", "an idea")
    assert (
        writes.add_project_note(pid, note_id=note)["project"]["notes"][0]["text"]
        == "an idea"
    )
    with pytest.raises(WriteError, match="either text"):
        writes.add_project_note(pid)
    with pytest.raises(WriteError, match="either text"):
        writes.add_project_note(pid, "x", note_id=note)

    writes.create_project("OPI", "", "book it")
    queries = OpsQueries(logs.db, log_dir=logs.log_dir)
    kinds = [
        p.get("kind", "project")
        for p in queries.list_projects(kind="content")["projects"]
    ]
    assert kinds == ["content"]
    assert len(queries.list_projects()["projects"]) == 2


def test_migration_is_safe_to_rerun(logs, monkeypatch, capsys):
    task = logs.write("task", "Write the explainer")
    notes = [logs.write("note", f"idea {i}") for i in range(3)]
    monkeypatch.setattr(
        migrate_content,
        "PIECES",
        [
            {
                "title": "Explainer",
                "site": "",
                "outcome": "",
                "task": task,
                "notes": notes,
            }
        ],
    )
    assert "create (idea)" in migrate_content.plan(logs.db)[0]
    migrate_content.apply(logs)
    migrate_content.apply(logs)  # again: nothing doubles
    (p,) = ProjectStore(logs.db).all()
    assert p.next_action.entry_id == task
    assert [n["text"] for n in p.notes] == ["idea 0", "idea 1", "idea 2"]
    assert "exists" in migrate_content.plan(logs.db)[0]
