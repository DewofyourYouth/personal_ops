"""Tests for the read-only MCP layer (ops/ops_queries.py + mcp_server/server.py).

What's worth locking in here:
- read-only is enforced by SQLite, not by convention;
- the day math (inclusive windows, one point per day, steps=max vs weight=latest,
  missing days omitted rather than zero-filled) — easy to get subtly wrong;
- the Habitify live read degrades to local data and *says so* in assumptions;
- weekly quotas count from Sunday;
- bad arguments come back as clear, fixable tool errors through MCP.
"""

import asyncio
import json
import sqlite3
import sys
import time
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT / "ops"))
sys.path.insert(0, str(ROOT))

import location  # noqa: E402
import ops_queries  # noqa: E402
from context import Context  # noqa: E402
from db import Database  # noqa: E402
from habit_handlers import HabitStore  # noqa: E402
from logs import Logs  # noqa: E402
from ops_queries import OpsQueries, QueryError  # noqa: E402

TZ = ZoneInfo("Asia/Jerusalem")
TODAY = date(2026, 12, 1)  # a Tuesday; its week started Sunday 2026-11-29


def at(day: str, hm: str = "09:00") -> datetime:
    return datetime.fromisoformat(f"{day}T{hm}").replace(tzinfo=TZ)


@pytest.fixture
def logs(tmp_path) -> Logs:
    location.init(str(tmp_path))
    return Logs(str(tmp_path))


def ro_queries(logs: Logs, habitify=None) -> OpsQueries:
    return OpsQueries(
        Database(logs.db.path, read_only=True),
        logs.log_dir,
        habitify=habitify,
        today=TODAY,
    )


# --- read-only enforcement ---


def test_read_only_connection_refuses_writes(logs):
    logs.write("note", "hello", when=at("2026-12-01"))
    ro = Database(logs.db.path, read_only=True)
    assert len(ro.entries_for_date(TODAY)) == 1
    with pytest.raises(sqlite3.OperationalError, match="readonly"):
        ro.execute("DELETE FROM entries")
    assert len(logs.db.entries_for_date(TODAY)) == 1


def test_read_only_never_creates_a_missing_db(tmp_path):
    ro = Database(str(tmp_path / "nope.db"), read_only=True)
    with pytest.raises(sqlite3.OperationalError):
        ro.query("SELECT 1 FROM entries")
    assert not (tmp_path / "nope.db").exists()


# --- get_trend ---


def test_weight_trend_is_last_reading_per_day_oldest_first(logs):
    logs.write_metric("weight", 91.0, "kg", when=at("2026-11-30", "07:00"))
    logs.write_metric("weight", 90.4, "kg", when=at("2026-11-30", "21:00"))
    logs.write_metric("weight", 90.8, "", when=at("2026-11-28"))  # legacy empty unit
    # 2026-11-29 has no reading: omitted, not zero-filled
    result = ro_queries(logs).get_trend("health", "weight", days=7)
    assert result["points"] == [
        {"date": "2026-11-28", "value": 90.8},
        {"date": "2026-11-30", "value": 90.4},
    ]
    assert result["unit"] == "kg"
    assert result["assumptions"]["aggregation_within_day"] == "latest"
    assert result["assumptions"]["readings_used"] == 3


def test_steps_trend_uses_daily_max_and_window_is_inclusive(logs):
    logs.write_metric("steps", 3000, "steps", when=at("2026-11-25", "12:00"))
    logs.write_metric("steps", 9000, "steps", when=at("2026-11-25", "20:00"))
    logs.write_metric("steps", 500, "steps", when=at("2026-11-24"))  # outside 7d
    result = ro_queries(logs).get_trend("health", "steps", days=7)
    assert result["assumptions"]["window_start"] == "2026-11-25"
    assert result["points"] == [{"date": "2026-11-25", "value": 9000}]


def test_trend_aggregation_override_and_unparseable_values(logs):
    logs.write_metric("mood", 2, when=at("2026-11-30", "08:00"))
    logs.write_metric("mood", 4, when=at("2026-11-30", "20:00"))
    logs.write_metric("mood", "meh", when=at("2026-11-30", "21:00"))
    q = ro_queries(logs)
    assert q.get_trend("state", "mood")["points"][0]["value"] == 3.0  # default mean
    result = q.get_trend("state", "mood", aggregation="max")
    assert result["points"][0]["value"] == 4
    assert result["assumptions"]["readings_skipped_unparseable"] == 1


def test_unknown_trend_lists_the_available_ones(logs):
    with pytest.raises(QueryError, match="health/weight"):
        ro_queries(logs).get_trend("health", "bmi")


# --- get_entries ---


def test_entries_hide_habit_missed_by_default_and_report_it(logs):
    logs.write("insight", "rest is work", when=at("2026-11-30"))
    logs.write("habit_missed", "Anki", when=at("2026-11-30", "23:00"))
    q = ro_queries(logs)
    result = q.get_entries("2026-11-30", "2026-11-30")
    assert [e["tag"] for e in result["entries"]] == ["insight"]
    assert result["assumptions"]["hidden_count"] == 1
    assert len(q.get_entries("2026-11-30", "today", include_noise=True)["entries"]) == 2


@pytest.mark.parametrize(
    "args, message",
    [
        (("2026-12-01", "2026-11-01"), "after"),
        (("2026-01-01", "2026-12-01"), "maximum is 92"),
        (("last week", "today"), "YYYY-MM-DD"),
    ],
)
def test_entries_range_errors_are_actionable(logs, args, message):
    with pytest.raises(QueryError, match=message):
        ro_queries(logs).get_entries(*args)


def test_unknown_tag_error_lists_known_tags(logs):
    logs.write("insight", "x", when=at("2026-11-30"))
    with pytest.raises(QueryError, match="insight"):
        ro_queries(logs).get_entries("yesterday", "today", tag="insights")


# --- list_tasks ---


def _write_agenda(logs: Logs, day: str, items: list[dict]) -> None:
    (Path(logs.log_dir) / f"{day}-agenda.json").write_text(json.dumps({"items": items}))


def test_list_tasks_merges_task_entries_and_agenda(logs):
    logs.write("task", "clean the office", when=at("2026-11-30"))
    _write_agenda(
        logs,
        "2026-11-29",
        [
            {"id": 0, "text": "apply to 2 jobs", "status": "done", "source": "llm"},
            {"id": 1, "text": "unpack a box", "status": "open", "source": "llm"},
        ],
    )
    (Path(logs.log_dir) / "backlog.json").write_text(
        json.dumps([{"id": "ab12", "text": "learn Go", "added": "2026-01-01"}])
    )
    q = ro_queries(logs)
    tasks = q.list_tasks()["tasks"]
    assert [t["id"] for t in tasks] == [
        "agenda:2026-11-29:0",
        "agenda:2026-11-29:1",
        f"entry:{logs.db.entries_by_tag('task')[0]['id']}",
    ]
    assert {t["text"] for t in q.list_tasks(status="open")["tasks"]} == {
        "unpack a box",
        "clean the office",
    }
    assert any(t["kind"] == "backlog_item" for t in q.list_tasks(scope="all")["tasks"])
    with pytest.raises(QueryError, match="open, done, missed, dropped, someday"):
        q.list_tasks(status="pending")


# --- get_state: food, metrics, habits ---


def test_state_food_is_net_of_negations_and_steps_use_max(logs):
    food_id = logs.write(
        "food",
        "lasagna — ~480 kcal, 24g protein, 21g fat, 47g carbs",
        when=at("2026-12-01", "13:00"),
    )
    assert food_id is not None
    logs.db.insert_food_negation(
        "2026-12-01T14:00:00+02:00", food_id, 0.5, -240, -12, -10.5, -23.5
    )
    logs.write_metric("steps", 8000, "steps", when=at("2026-12-01", "18:00"))
    logs.write_metric("steps", 4000, "steps", when=at("2026-12-01", "19:00"))
    state = ro_queries(logs).get_state("today")
    assert state["food"]["kcal"] == 240
    assert state["metrics"]["steps"]["value"] == 8000


def _habits(logs: Logs, tmp_path) -> None:
    store = HabitStore(logs.db, Context(tmp_path))
    store.add("Anki")
    store.add("Pray Shacharit")
    logs.db.execute(
        "UPDATE habits SET goal_periodicity = 'weekly', goal_value = '3' "
        "WHERE name = 'Pray Shacharit'"
    )


def test_weekly_quota_counts_from_sunday(logs, tmp_path):
    _habits(logs, tmp_path)
    logs.write("habit", "Pray Shacharit", when=at("2026-11-28"))  # Shabbat, prior week
    logs.write("habit", "Pray Shacharit", when=at("2026-11-29"))
    logs.write("habit", "Pray Shacharit", when=at("2026-12-01"))
    state = ro_queries(logs).get_state("today")
    shacharit = next(h for h in state["habits"] if h["name"] == "Pray Shacharit")
    assert shacharit["weekly_quota"] == {
        "week_start": "2026-11-29",
        "done": 2,
        "goal": 3,
        "met": False,
        "days_left_in_week": 4,
    }
    assert shacharit["streak"] is None


class _FakeHabitify:
    def __init__(self, completed=(), error=None, delay=0.0):
        self.completed, self.error, self.delay = completed, error, delay

    def completions_for_date(self, target_date):
        time.sleep(self.delay)
        if self.error:
            raise self.error
        return {"completed": [{"id": "x", "name": n} for n in self.completed]}


def test_live_habitify_completion_counts_and_is_reported(logs, tmp_path):
    _habits(logs, tmp_path)
    state = ro_queries(logs, _FakeHabitify(completed=["Anki"])).get_state("today")
    anki = next(h for h in state["habits"] if h["name"] == "Anki")
    assert anki["done_on_date"] is True
    assert anki["streak"]["current"] == 1
    assert state["assumptions"]["habits_source"] == "habitify_live+local"


@pytest.mark.parametrize(
    "reader, reason",
    [
        (None, "not configured"),
        (_FakeHabitify(error=ConnectionError("down")), "ConnectionError"),
        (_FakeHabitify(completed=["Anki"], delay=0.5), "timed out"),
    ],
)
def test_habitify_failure_falls_back_to_local(
    logs, tmp_path, monkeypatch, reader, reason
):
    monkeypatch.setattr(ops_queries, "HABITIFY_TIMEOUT_S", 0.1)
    _habits(logs, tmp_path)
    logs.write("habit", "Anki", when=at("2026-12-01"))
    state = ro_queries(logs, reader).get_state("today")
    assert state["assumptions"]["habits_source"] == "local"
    assert reason in state["assumptions"]["habits_fallback_reason"]
    assert next(h for h in state["habits"] if h["name"] == "Anki")["done_on_date"]


# --- MCP wiring ---


def test_mcp_tools_are_read_only_and_errors_are_readable(logs):
    from mcp import Client

    from mcp_server.server import build_server

    logs.write("directive", "more is not always better", when=at("2026-11-01"))
    server = build_server(ro_queries(logs))

    async def run():
        async with Client(server) as client:
            tools = (await client.list_tools()).tools
            ok = await client.call_tool("get_directives", {})
            bad = await client.call_tool(
                "get_entries", {"date_from": "2026-12-01", "date_to": "2026-01-01"}
            )
            return tools, ok, bad

    tools, ok, bad = asyncio.run(run())
    assert {t.name for t in tools} == {
        "get_state",
        "list_tasks",
        "list_projects",
        "get_weekly_review",
        "list_inbox",
        "get_directives",
        "get_trend",
        "get_entries",
        "list_domains",
        "lay_of_the_land",
        "list_guardrails",
        "check_guardrails",
        "guardrail_history",
    }
    assert all(t.annotations and t.annotations.read_only_hint for t in tools)
    assert not ok.is_error
    assert ok.structured_content["directives"][0]["text"] == "more is not always better"
    assert bad.is_error
    assert "after date_to" in bad.content[0].text
