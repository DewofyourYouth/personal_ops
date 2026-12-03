"""One task identity (tasks plan): the #task entry plus its folded task_events."""

import json
import sys
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ops"))

import location  # noqa: E402
from db import Database  # noqa: E402
from logs import Logs  # noqa: E402
from ops_queries import OpsQueries  # noqa: E402
from tasks import Task, TaskStore, fold, match_agenda  # noqa: E402

TZ = ZoneInfo("Asia/Jerusalem")
TODAY = date(2026, 12, 3)


def at(day: str, hm: str = "09:00") -> datetime:
    return datetime.fromisoformat(f"{day}T{hm}").replace(tzinfo=TZ)


@pytest.fixture
def logs(tmp_path) -> Logs:
    location.init(str(tmp_path))
    return Logs(str(tmp_path))


def _status(logs: Logs, entry_id: int, status: str, note: str = "") -> None:
    logs.append_event(
        "task_event",
        {
            "task_ref": f"entry:{entry_id}",
            "status": status,
            "note": note,
            "source": "test",
            "op": "status",
            "fields": "{}",
        },
    )


def _agenda(logs: Logs, day: str, items: list[dict]) -> None:
    (Path(logs.log_dir) / f"{day}-agenda.json").write_text(json.dumps({"items": items}))


def _queries(logs: Logs) -> OpsQueries:
    return OpsQueries(Database(logs.db.path, read_only=True), logs.log_dir, today=TODAY)


def test_fold_latest_status_wins_and_unknown_ops_are_skipped():
    entry = {"id": 7, "content": "call Rav Sudri", "date": "2026-12-01", "extra": ""}
    events = [
        {
            "ts": "t1",
            "task_ref": "entry:7",
            "op": "status",
            "status": "done",
            "note": "",
        },
        {
            "ts": "t2",
            "task_ref": "entry:7",
            "op": "from_the_future",
            "status": "",
            "fields": "{}",
        },
        {
            "ts": "t3",
            "task_ref": "entry:7",
            "op": "status",
            "status": "open",
            "note": "not yet",
        },
        {
            "ts": "t4",
            "task_ref": "entry:8",
            "op": "status",
            "status": "done",
            "note": "",
        },
    ]
    (task,) = fold([entry], events)
    assert (task.status, task.status_note) == ("open", "not yet")
    assert [e["op"] for e in task.events] == ["status", "status"]


def test_reschedule_replaces_the_due_date_from_the_entry():
    entry = {
        "id": 1,
        "content": "x",
        "date": "2026-12-01",
        "extra": json.dumps({"due": "2026-12-02"}),
    }
    ev = {
        "ts": "t",
        "task_ref": "entry:1",
        "op": "reschedule",
        "status": "",
        "fields": json.dumps({"due": "2026-12-09"}),
    }
    assert fold([entry], [])[0].due == "2026-12-02"
    assert fold([entry], [ev])[0].due == "2026-12-09"


def test_agenda_copy_matches_task_text_without_its_date_phrase():
    task = Task(
        entry_id=5, text="Call Rav Sudri tomorrow", created="2026-12-01", source="t"
    )
    items = [
        {"id": "agenda:2026-12-02:0", "text": "call rav  sudri", "date": "2026-12-02"},
        # before the task existed: not a copy of it
        {"id": "agenda:2026-11-30:0", "text": "Call Rav Sudri", "date": "2026-11-30"},
    ]
    assert match_agenda([task], items) == {"agenda:2026-12-02:0": task}


def test_task_routed_to_agenda_is_listed_once_with_the_agenda_tick(logs):
    """Regression: a #task routed to the agenda appeared twice (task_entry +
    agenda_item), and ticking the agenda item didn't touch the task."""
    tid = logs.write(
        "task", "email Joy tomorrow", extra={"due": "2026-12-03"}, when=at("2026-12-02")
    )
    _agenda(
        logs,
        "2026-12-03",
        [
            {"id": 0, "text": "email Joy", "status": "done", "source": "queued"},
            {"id": 1, "text": "unpack a box", "status": "open", "source": "llm"},
        ],
    )
    res = _queries(logs).list_tasks()
    by_id = {t["id"]: t for t in res["tasks"]}
    assert set(by_id) == {f"entry:{tid}", "agenda:2026-12-03:1"}
    assert by_id[f"entry:{tid}"]["status"] == "done"
    assert by_id[f"entry:{tid}"]["status_from"] == "agenda tick"
    assert res["assumptions"]["agenda_copies_merged"] == 1


def test_a_status_event_beats_the_agenda_tick(logs):
    tid = logs.write(
        "task", "email Joy", extra={"due": "2026-12-03"}, when=at("2026-12-02")
    )
    _status(logs, tid, "missed", "she was away")
    _agenda(logs, "2026-12-03", [{"id": 0, "text": "email Joy", "status": "done"}])
    (task,) = _queries(logs).list_tasks()["tasks"]
    assert (task["status"], task["status_note"]) == ("missed", "she was away")
    assert "status_from" not in task


def test_old_status_lines_replay_into_the_new_shape(tmp_path, logs):
    """task_event JSONL lines written before op/fields existed still recover."""
    tid = logs.write("task", "renew passport", when=at("2026-12-01"))
    old_line = {
        "tag": "task_event",
        "uid": "old-1",
        "ts": "2026-12-01T10:00:00+02:00",
        "task_ref": f"entry:{tid}",
        "status": "done",
        "note": "",
        "source": "mcp",
    }
    jsonl = next(Path(logs.log_dir).glob("2026-12-01.jsonl"))
    with jsonl.open("a") as f:
        f.write(json.dumps(old_line) + "\n")
    fresh = tmp_path / "replay"
    fresh.mkdir()
    (fresh / jsonl.name).write_text(jsonl.read_text())
    replayed = Logs(str(fresh))
    replayed.sync_jsonl_to_db()
    (task,) = TaskStore(replayed.db).all()
    assert task.status == "done"
    row = replayed.db.query("SELECT op, fields FROM task_events")[0]
    assert (row["op"], row["fields"]) == ("status", "{}")


def test_task_store_reads_a_db_that_predates_op_columns(tmp_path):
    import sqlite3

    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.executescript(
        "CREATE TABLE entries (id INTEGER PRIMARY KEY, ts TEXT, date TEXT, tag TEXT,"
        " content TEXT, extra TEXT DEFAULT '', source TEXT DEFAULT 'telegram');"
        "CREATE TABLE task_events (id INTEGER PRIMARY KEY, uid TEXT, ts TEXT,"
        " task_ref TEXT, status TEXT, note TEXT, source TEXT);"
        "INSERT INTO entries VALUES (1,'t','2026-12-01','task','x','','telegram');"
        "INSERT INTO task_events VALUES (1,'u','t','entry:1','done','','mcp');"
    )
    conn.commit()
    conn.close()
    (task,) = TaskStore(Database(str(path), read_only=True)).all()
    assert task.status == "done"


def test_every_task_status_has_an_agenda_icon():
    """The agenda/status renderers index STATUS_ICONS by task status; a status
    without an icon would crash /status (dropped tasks show on the day they
    were dropped)."""
    from bot_constants import STATUS_ICONS
    from tasks import TASK_STATUSES

    assert set(TASK_STATUSES) <= set(STATUS_ICONS)
