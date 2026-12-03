"""The daily agenda as a view over tasks (tasks plan 1b/1c).

There is no agenda file: adding to the agenda writes a #task with a due date,
ticking it writes a task status event, and the same task is what list_tasks,
the morning delivery and the review see.
"""

import json
import sys
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "ops"))
import location
from agenda import Agenda
from logs import Logs
from tasks import TaskStore

TODAY = date.today()


@pytest.fixture
def logs(tmp_path) -> Logs:
    location.init(str(tmp_path))
    return Logs(str(tmp_path))


@pytest.fixture
def agenda(logs) -> Agenda:
    return Agenda(logs)


def _tasks(logs):
    return {t.title: t for t in TaskStore(logs.db).all()}


def test_empty(agenda):
    assert agenda.get_status() == []
    assert agenda.get_open() == []


def test_accept_items_writes_tasks_due_today_and_no_file(agenda, logs):
    items = agenda.accept_items(["Deep work", "Gym"], source="llm")
    assert [i["text"] for i in items] == ["Deep work", "Gym"]
    tasks = _tasks(logs)
    assert {t.due for t in tasks.values()} == {TODAY.isoformat()}
    assert {t.source for t in tasks.values()} == {"llm"}
    assert [i["id"] for i in agenda.get_open()] == [t.entry_id for t in tasks.values()]
    assert not list(Path(logs.log_dir).glob("*agenda*.json"))


def test_adding_the_same_text_again_does_not_duplicate(agenda, logs):
    agenda.accept_items(["Deep work"])
    assert agenda.accept_items(["deep  WORK"]) == []
    assert len(_tasks(logs)) == 1


def test_adding_an_undated_task_moves_it_instead_of_copying(agenda, logs):
    entry_id = logs.write("task", "call the plumber")
    [item] = agenda.accept_items(["Call the plumber"])
    assert item["id"] == entry_id
    assert _tasks(logs)["call the plumber"].due == TODAY.isoformat()


def test_a_task_due_today_is_not_pushed_later(agenda, logs):
    agenda.accept_items(["pay rent"])
    assert agenda.add(["pay rent"], TODAY + timedelta(days=3)) == []
    assert _tasks(logs)["pay rent"].due == TODAY.isoformat()


def test_mark_status_records_an_event(agenda, logs):
    a, b = agenda.accept_items(["A", "B"])
    assert agenda.mark_status(a["id"], "done")
    assert agenda.mark_status(b["id"], "missed")
    assert {i["text"]: i["status"] for i in agenda.get_status()} == {
        "A": "done",
        "B": "missed",
    }
    assert agenda.get_open() == []
    assert len(logs.db.query("SELECT id FROM task_events")) == 2


def test_mark_status_refuses_a_non_task(agenda, logs):
    """A button from a pre-switch agenda message carries a small file id, not
    a task's entry id; it must not write anything."""
    note_id = logs.write("note", "just a note")
    assert agenda.mark_status(note_id, "done") is False
    assert agenda.mark_status(999, "done") is False
    assert logs.db.query("SELECT id FROM task_events") == []


def test_edit_item_is_a_correction_not_a_rewrite(agenda, logs):
    [item] = agenda.accept_items(["Old text"])
    assert agenda.edit_item(item["id"], "New text") == "Old text"
    assert [i["text"] for i in agenda.get_open()] == ["New text"]
    raw = logs.db.raw_entry_by_id(item["id"])
    assert raw["content"] == "Old text"  # the entry row is untouched
    assert agenda.edit_item(999, "x") is None


def test_reconcile_rejection_never_silently_deletes(agenda, logs):
    """Unchecking an item takes it off today's agenda. One the planner added
    today is dropped (with a reason); the user's own task goes back to undated."""
    agenda.accept_items(["planner idea"], source="llm")
    logs.write("task", "user task", extra={"due": TODAY.isoformat()})
    agenda.reconcile(accepted=["walk"], rejected=["planner idea", "user task"])
    tasks = _tasks(logs)
    assert (tasks["planner idea"].status, tasks["planner idea"].status_note) == (
        "dropped",
        "unchecked in today's plan",
    )
    assert (tasks["user task"].status, tasks["user task"].due) == ("open", None)
    assert [i["text"] for i in agenda.get_open()] == ["walk"]


def test_reconcile_keeps_completed_items(agenda):
    [item] = agenda.accept_items(["Done task"])
    agenda.mark_status(item["id"], "done")
    agenda.reconcile(accepted=[], rejected=["Done task"])
    assert [(i["text"], i["status"]) for i in agenda.get_status()] == [
        ("Done task", "done")
    ]


def test_overdue_open_tasks_show_late_and_future_ones_wait(agenda):
    agenda.add(["late one"], TODAY - timedelta(days=2))
    agenda.add(["later"], TODAY + timedelta(days=1))
    [item] = agenda.get_open()
    assert (item["text"], item["late"]) == ("late one", True)
    assert [i["text"] for i in agenda.upcoming()] == ["later"]


def test_day_history_reads_old_files_and_tasks(agenda, logs):
    yesterday = TODAY - timedelta(days=1)
    (Path(logs.log_dir) / f"{yesterday}-agenda.json").write_text(
        json.dumps({"items": [{"id": 0, "text": "old item", "status": "done"}]})
    )
    agenda.add(["task item", "old item"], yesterday)
    texts = [i["text"] for i in agenda.day_history(yesterday)]
    assert texts == ["old item", "task item"]


def test_existing_summary(agenda):
    assert agenda.existing_summary() == ""
    a, _ = agenda.accept_items(["Done task", "Open task"])
    agenda.mark_status(a["id"], "done")
    summary = agenda.existing_summary()
    assert "Already completed/missed" in summary and "Done task" in summary
    assert "Still open" in summary and "Open task" in summary


@pytest.mark.asyncio
async def test_generate_passes_existing_summary(agenda):
    agenda.accept_items(["Existing open task"])
    planner = AsyncMock()
    planner.propose.return_value = ["Item 1"]
    assert await agenda.generate(planner, calendar_events="10:00 standup") == ["Item 1"]
    calendar, summary = planner.propose.call_args[0]
    assert calendar == "10:00 standup"
    assert "Existing open task" in summary
