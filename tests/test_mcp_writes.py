"""Phase 3: append-only MCP write tools.

What these pin down:
- nothing is updated or deleted: corrections and retractions are events that
  reads overlay, and the original entries row is untouched;
- every write carries source="claude" and a uid, in SQLite and in JSONL;
- JSONL replay recovers the new event rows by uid, never turns them into
  entries, and no longer loses same-second entries with the same tag;
- validation errors name the field and the allowed values;
- the MCP wiring registers the write tools (or not, in read-only mode).
"""

import asyncio
import json
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT / "ops"))
sys.path.insert(0, str(ROOT))

import location  # noqa: E402
from agenda import Agenda  # noqa: E402
from db import Database  # noqa: E402
from logs import Logs  # noqa: E402
from ops_queries import OpsQueries  # noqa: E402
from ops_writes import OpsWrites, WriteError  # noqa: E402


@pytest.fixture
def logs(tmp_path) -> Logs:
    location.init(str(tmp_path))
    return Logs(str(tmp_path))


@pytest.fixture
def writes(logs) -> OpsWrites:
    return OpsWrites(logs, Agenda(logs))


def queries(logs) -> OpsQueries:
    return OpsQueries(Database(logs.db.path, read_only=True), logs.log_dir)


def today():
    return datetime.now(location.current_tz()).date()


def jsonl_lines(logs) -> list[dict]:
    out = []
    for fp in sorted(Path(logs.log_dir).glob("*.jsonl")):
        out += [json.loads(line) for line in fp.read_text().splitlines() if line]
    return out


# --- log_entry ---


def test_log_entry_is_stamped_claude_in_db_and_jsonl(logs, writes):
    res = writes.log_entry("note", "felt focused after shacharit")
    entry = res["entry"]
    assert entry["source"] == "claude" and res["duplicate"] is False

    row = logs.db.entry_by_id(entry["id"])
    assert row["source"] == "claude" and row["uid"]
    line = next(e for e in jsonl_lines(logs) if e.get("uid") == row["uid"])
    assert line["source"] == "claude" and line["tag"] == "note"


def test_telegram_writes_default_to_source_telegram(logs):
    entry_id = logs.write("note", "from the bot")
    assert logs.db.entry_by_id(entry_id)["source"] == "telegram"


def test_idempotency_key_prevents_duplicate(logs, writes):
    first = writes.log_entry("win", "shipped phase 3", idempotency_key="k1")
    again = writes.log_entry("win", "shipped phase 3", idempotency_key="k1")
    assert again["duplicate"] is True
    assert again["entry"]["id"] == first["entry"]["id"]
    assert len(logs.db.query("SELECT id FROM entries")) == 1


@pytest.mark.parametrize(
    "kwargs,message",
    [
        ({"tag": "habit", "content": "gym"}, "Habitify owns them"),
        ({"tag": "nonsense", "content": "x"}, "Use one of: insight"),
        ({"tag": "note", "content": "   "}, "content is empty"),
        ({"tag": "note", "content": "x", "day": "tomorrow"}, "in the future"),
        ({"tag": "note", "content": "x", "day": "2020-01-01"}, "more than 30 days"),
        ({"tag": "note", "content": "x", "day": "last week"}, "is not a date"),
    ],
)
def test_log_entry_validation_names_the_problem(writes, kwargs, message):
    with pytest.raises(WriteError, match=message):
        writes.log_entry(**kwargs)


def test_backdated_entry_lands_on_that_day_at_noon(logs, writes):
    entry = writes.log_entry("note", "late note", day="yesterday")["entry"]
    assert entry["date"] == (today() - timedelta(days=1)).isoformat()
    assert entry["ts"][11:16] == "12:00"


def test_task_entry_with_a_day_is_scheduled(logs, writes):
    res = writes.log_entry("task", "tomorrow bring the cups")
    tomorrow = today() + timedelta(days=1)
    assert res["due"] == tomorrow.isoformat()
    [item] = Agenda(logs).items_for(tomorrow)
    assert (item["id"], item["text"]) == (res["entry"]["id"], "bring the cups")


# --- record_correction ---


def test_correction_is_overlaid_and_original_row_untouched(logs, writes):
    entry_id = logs.write("note", "call the plumber")
    writes.record_correction(entry_id, "user: this was a task", tag="task")

    raw = logs.db.raw_entry_by_id(entry_id)
    assert (raw["tag"], raw["content"]) == ("note", "call the plumber")
    # The bot's readers see it through the entries_effective view.
    assert logs.db.entry_by_id(entry_id)["tag"] == "task"

    got = queries(logs).get_entries("today", "today")["entries"]
    assert [(e["tag"], e.get("corrected")) for e in got] == [("task", True)]
    # The tag change is also classifier training data.
    ev = logs.db.query("SELECT * FROM label_events")[0]
    assert (ev["from_label"], ev["to_label"], ev["source"]) == (
        "note",
        "task",
        "claude",
    )
    # …and shows up as a task.
    tasks = queries(logs).list_tasks()["tasks"]
    assert [t["id"] for t in tasks] == [f"entry:{entry_id}"]


def test_retract_hides_everywhere_and_a_later_correction_restores(logs, writes):
    entry_id = logs.write("food", "pizza — ~800 kcal, 30g protein, 30g fat, 90g carbs")
    writes.record_correction(entry_id, "logged by mistake", retract=True)

    q = queries(logs)
    assert q.get_entries("today", "today")["entries"] == []
    state = q.get_state("today")
    assert state["entries"]["counts_by_tag"] == {} and state["food"] is None
    assert len(logs.db.query("SELECT id FROM entries")) == 1  # still stored

    with pytest.raises(WriteError, match="already retracted"):
        writes.record_correction(entry_id, "again", retract=True)

    writes.record_correction(entry_id, "it was real after all", content="pizza")
    assert [e["content"] for e in q.get_entries("today", "today")["entries"]] == [
        "pizza"
    ]


@pytest.mark.parametrize(
    "kwargs,message",
    [
        ({"reason": ""}, "reason is required"),
        ({"reason": "why"}, "Nothing to correct"),
        ({"reason": "why", "retract": True, "tag": "task"}, "not both"),
        ({"reason": "why", "tag": "note"}, "already has those values"),
    ],
)
def test_correction_validation(logs, writes, kwargs, message):
    entry_id = logs.write("note", "x")
    with pytest.raises(WriteError, match=message):
        writes.record_correction(entry_id, **kwargs)


def test_correction_of_missing_entry(writes):
    with pytest.raises(WriteError, match="No entry with id 999"):
        writes.record_correction(999, "because", retract=True)


# --- replay ---


def test_replay_recovers_events_by_uid_and_never_as_entries(logs, writes):
    entry_id = logs.write("note", "x")
    writes.record_correction(entry_id, "user said so", tag="win")
    writes.commit_plan(["deep work"], day="tomorrow")
    logs.db.execute("DELETE FROM entry_events")
    logs.db.execute("DELETE FROM plans")

    logs.sync_jsonl_to_db()
    logs.sync_jsonl_to_db()  # idempotent

    assert len(logs.db.query("SELECT id FROM entry_events")) == 1
    assert len(logs.db.query("SELECT id FROM plans")) == 1
    # The plan item became a #task (plans put tasks on the agenda); the
    # events themselves never replay as entries.
    tags = sorted(r["tag"] for r in logs.db.query("SELECT tag FROM entries"))
    assert tags == ["note", "task"]


def test_replay_keeps_same_second_same_tag_entries(logs):
    """Old dedup was (ts, tag): two split items written in the same second
    collapsed to one on recovery. uid fixes that."""
    when = datetime.now(location.current_tz()).replace(microsecond=0)
    logs.write("task", "buy milk", when=when)
    logs.write("task", "call mom", when=when)
    logs.db.execute("DELETE FROM entries")

    logs.sync_jsonl_to_db()
    contents = sorted(
        r["content"] for r in logs.db.query("SELECT content FROM entries")
    )
    assert contents == ["buy milk", "call mom"]
    assert {r["source"] for r in logs.db.query("SELECT source FROM entries")} == {
        "telegram"
    }


# --- tasks ---


def test_add_task_and_status_history(logs, writes):
    res = writes.add_task("renew passport", due="tomorrow")
    task_id = res["task_id"]
    assert res["due"] == (today() + timedelta(days=1)).isoformat()
    upcoming = Agenda(logs).upcoming()
    assert [(i["text"], i["date"]) for i in upcoming] == [
        ("renew passport", res["due"])
    ]

    writes.set_task_status(task_id, "done", note="did it early")
    writes.set_task_status(task_id, "open", note="form was rejected")
    (task,) = queries(logs).list_tasks()["tasks"]
    assert (task["status"], task["due"]) == ("open", res["due"])
    assert len(logs.db.query("SELECT id FROM task_events")) == 2


def test_add_task_due_today_goes_on_agenda(logs, writes):
    writes.add_task("water plants", due="today")
    assert [i["text"] for i in Agenda(logs).get_open()] == ["water plants"]
    assert not list(Path(logs.log_dir).glob("*agenda*.json"))  # no files


def test_set_task_status_on_todays_agenda_item(logs, writes):
    """Today's agenda items are tasks: their entry id takes the status, and
    the Telegram agenda sees it (one identity)."""
    agenda = Agenda(logs)
    [item] = agenda.accept_items(["deep work"], source="user")
    writes.set_task_status(f"entry:{item['id']}", "done")
    assert agenda.get_status()[0]["status"] == "done"


@pytest.mark.parametrize(
    "task_id,status,message",
    [
        ("backlog:ab12", "done", "Backlog items can't be changed"),
        ("entry:999", "done", "is not a task"),
        ("agenda:2020-01-01:0", "done", "kept as history and read-only"),
        ("whatever", "done", "Bad task_id"),
        ("entry:1", "finished", "Use one of: open, done"),
    ],
)
def test_set_task_status_validation(writes, task_id, status, message):
    with pytest.raises(WriteError, match=message):
        writes.set_task_status(task_id, status)


# --- plans ---


def test_commit_plan_today_and_supersede(logs, writes):
    first = writes.commit_plan(["deep work", "gym"])
    second = writes.commit_plan(["deep work", "walk"])
    assert second["supersedes_plan_ids"] == [first["plan_id"]]
    assert {i["text"] for i in Agenda(logs).get_open()} == {
        "deep work",
        "gym",
        "walk",
    }


def test_commit_plan_future_becomes_tasks_due_that_day(logs, writes):
    writes.commit_plan(["submit grant"], day="tomorrow")
    [item] = Agenda(logs).upcoming()
    assert (item["text"], item["date"]) == (
        "submit grant",
        (today() + timedelta(days=1)).isoformat(),
    )


def test_record_override_matches_the_plan(logs, writes):
    plan = writes.commit_plan(["Deep work", "gym"])
    res = writes.record_override("deep WORK", "skipped", "kids were sick")
    assert (res["plan_id"], res["item"]) == (plan["plan_id"], "Deep work")

    with pytest.raises(WriteError, match="Plan items: Deep work; gym"):
        writes.record_override("swim", "skipped", "pool closed")
    writes.record_override("swim", "added", "pool reopened")  # unplanned is fine


def test_record_override_without_plan(writes):
    with pytest.raises(WriteError, match="No plan committed"):
        writes.record_override("x", "skipped", "because")


def test_commit_plan_validation(writes):
    with pytest.raises(WriteError, match="in the past"):
        writes.commit_plan(["x"], day="yesterday")
    with pytest.raises(WriteError, match="at least one item"):
        writes.commit_plan([])


# --- MCP wiring ---


def test_write_tools_registered_with_errors_readable(logs, writes):
    from mcp import Client

    from mcp_server.server import build_server

    async def run(server):
        async with Client(server) as client:
            tools = (await client.list_tools()).tools
            ok = await client.call_tool("log_entry", {"tag": "note", "content": "hi"})
            bad = await client.call_tool(
                "log_entry", {"tag": "habit", "content": "gym"}
            )
            return tools, ok, bad

    tools, ok, bad = asyncio.run(run(build_server(queries(logs), writes=writes)))
    by_name = {t.name: t for t in tools}
    write_tools = {
        "log_entry",
        "record_correction",
        "add_task",
        "set_task_status",
        "reschedule_task",
        "defer_task",
        "drop_task",
        "add_task_note",
        "link_note",
        "set_task_repeat",
        "set_task_time",
        "create_content",
        "set_content_stage",
        "add_project_note",
        "log_food",
        "commit_plan",
        "record_override",
    }
    assert write_tools <= by_name.keys()
    assert all(by_name[n].annotations.read_only_hint is False for n in write_tools)
    assert all(by_name[n].annotations.destructive_hint is False for n in write_tools)
    # No update/delete/SQL tools exist at all.
    assert not any(
        word in n for n in by_name for word in ("update", "delete", "sql", "remove")
    )
    assert ok.structured_content["entry"]["source"] == "claude"
    assert bad.is_error and "Habitify owns them" in bad.content[0].text


def test_read_only_server_has_no_write_tools(logs):
    from mcp import Client

    from mcp_server.server import build_server

    async def run():
        async with Client(build_server(queries(logs))) as client:
            return (await client.list_tools()).tools

    assert all(t.annotations.read_only_hint for t in asyncio.run(run()))
