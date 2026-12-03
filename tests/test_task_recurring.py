"""Recurring tasks (tasks plan, commit 7).

A repeating task is an ordinary task with a `repeat` event. Closing an
instance (done or missed, by any route) writes the next one as a new task;
dropping one ends the series. Date maths is where this goes wrong, so most
tests are about next_due.
"""

import sys
import types
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ops"))

import location  # noqa: E402
from agenda import Agenda  # noqa: E402
from logs import Logs  # noqa: E402
from ops_writes import OpsWrites, WriteError  # noqa: E402
from recurrence import Rule, anchored, next_due, parse_rule  # noqa: E402
from tasks import TaskError, TaskStore, TaskWriter  # noqa: E402
from text_router import TextRouter  # noqa: E402

TODAY = date.today()


@pytest.fixture
def logs(tmp_path) -> Logs:
    location.init(str(tmp_path))
    return Logs(str(tmp_path))


def _task(logs, text="book the mock OPI", due=TODAY):
    extra = {"due": due.isoformat()} if due else None
    return logs.write("task", text, extra=extra)


# --- the grammar ---


@pytest.mark.parametrize(
    "text,rule",
    [
        ("daily", Rule(1, "day")),
        ("Weekly", Rule(1, "week")),
        ("quarterly", Rule(3, "month")),
        ("every 3 months", Rule(3, "month")),
        ("every quarter", Rule(3, "month")),
        ("every other week", Rule(2, "week")),
        ("every year", Rule(1, "year")),
        ("every sunday", Rule(1, "week", weekday=6)),
        ("every 4 weeks after done", Rule(4, "week", after_done=True)),
        ("monthly from completion", Rule(1, "month", after_done=True)),
    ],
)
def test_parse_rule(text, rule):
    assert parse_rule(text) == rule


@pytest.mark.parametrize("text", ["", "sometimes", "every 0 days", "every blue moon"])
def test_parse_rule_rejects(text):
    with pytest.raises(ValueError):
        parse_rule(text)


# --- the date maths ---


def test_on_schedule_counts_from_the_due_date_not_the_done_date():
    rule = Rule(3, "month", day=10)
    # due 10 Dec, done late on the 14th: next is still 10 Mar
    assert next_due(
        rule, date(2026, 12, 10), date(2026, 12, 14), date(2026, 12, 14)
    ) == date(2027, 3, 10)


def test_after_done_counts_from_the_done_date():
    rule = Rule(4, "week", after_done=True)
    assert next_due(
        rule, date(2026, 12, 1), date(2026, 12, 5), date(2026, 12, 5)
    ) == date(2027, 1, 2)


def test_missed_periods_are_skipped_not_piled_up():
    # a weekly task last due 5 weeks ago comes back once, next week-day in the future
    today = date(2026, 12, 3)
    nxt = next_due(Rule(1, "week"), today - timedelta(weeks=5), today, today)
    assert today < nxt <= today + timedelta(weeks=1)
    assert nxt.weekday() == today.weekday()


def test_month_end_keeps_its_day():
    rule = anchored(Rule(1, "month"), date(2027, 1, 31))
    feb = next_due(rule, date(2027, 1, 31), date(2027, 1, 31), date(2027, 1, 31))
    mar = next_due(rule, feb, feb, feb)
    assert (feb, mar) == (date(2027, 2, 28), date(2027, 3, 31))


def test_yearly_on_29_feb():
    rule = anchored(Rule(1, "year"), date(2028, 2, 29))
    assert next_due(
        rule, date(2028, 2, 29), date(2028, 2, 29), date(2028, 2, 29)
    ) == date(2029, 2, 28)


# --- the series ---


def test_done_creates_the_next_instance(logs):
    writer = TaskWriter(logs, today=TODAY)
    tid = _task(logs)
    writer.set_repeat(tid, "every 3 months", source="t")
    done = writer.set_status(tid, "done", source="t")
    nxt = writer.get(done.repeat_next)
    assert nxt.status == "open" and nxt.title == "book the mock OPI"
    assert nxt.repeats_from == done.id
    assert nxt.rule == Rule(3, "month", day=TODAY.day)  # the series goes on
    assert nxt.due > TODAY.isoformat()
    assert done.as_dict()["repeat"] == "quarterly"


def test_only_one_next_instance_per_instance(logs):
    writer = TaskWriter(logs, today=TODAY)
    tid = _task(logs)
    writer.set_repeat(tid, "weekly", source="t")
    writer.set_status(tid, "done", source="t")
    writer.set_status(tid, "open", source="t")  # reopened by mistake
    writer.set_status(tid, "done", source="t")
    assert len([t for t in TaskStore(logs.db).all() if t.repeats_from]) == 1


def test_missed_continues_dropped_ends(logs):
    writer = TaskWriter(logs, today=TODAY)
    a, b = _task(logs, "a"), _task(logs, "b")
    for tid in (a, b):
        writer.set_repeat(tid, "daily", source="t")
    assert writer.set_status(a, "missed", source="t").repeat_next
    assert writer.drop(b, "not doing this any more", source="t").repeat_next is None


def test_complete_with_next_step_also_repeats(logs):
    writer = TaskWriter(logs, today=TODAY)
    tid = _task(logs)
    writer.set_repeat(tid, "monthly", source="t")
    done, follow_up = writer.complete(tid, "booked", "pay the fee", source="t")
    assert follow_up is not None and follow_up.follows == done.id
    assert writer.get(done.repeat_next).repeats_from == done.id


def test_agenda_done_button_creates_the_next_instance(logs):
    """Agenda.mark_status (Done/Missed buttons, "done N") used to write its own
    status event; it must go through TaskWriter or repeats never happen."""
    tid = _task(logs)
    TaskWriter(logs, today=TODAY).set_repeat(tid, "weekly", source="t")
    assert Agenda(logs, today=TODAY).mark_status(tid, "done")
    assert TaskStore(logs.db).get(f"entry:{tid}").repeat_next


def test_undated_task_gets_a_first_due_date(logs):
    writer = TaskWriter(logs, today=TODAY)
    tid = _task(logs, due=None)
    task = writer.set_repeat(tid, "every sunday", source="t")
    due = date.fromisoformat(task.due)
    assert due.weekday() == 6 and TODAY <= due < TODAY + timedelta(days=7)


def test_stop_repeating(logs):
    writer = TaskWriter(logs, today=TODAY)
    tid = _task(logs)
    writer.set_repeat(tid, "daily", source="t")
    assert writer.set_repeat(tid, "off", source="t").rule is None
    assert writer.set_status(tid, "done", source="t").repeat_next is None
    with pytest.raises(TaskError, match="not open"):
        writer.set_repeat(tid, "daily", source="t")


def test_series_survives_replay(tmp_path, logs):
    writer = TaskWriter(logs, today=TODAY)
    tid = _task(logs)
    writer.set_repeat(tid, "every 2 weeks", source="t")
    writer.set_status(tid, "done", source="t")
    before = {t.id: t.as_dict() for t in TaskStore(logs.db).all()}
    fresh = tmp_path / "replay"
    fresh.mkdir()
    for jsonl in Path(logs.log_dir).glob("*.jsonl"):
        (fresh / jsonl.name).write_text(jsonl.read_text())
    rebuilt = Logs(str(fresh))
    rebuilt.sync_jsonl_to_db()
    assert {t.id: t.as_dict() for t in TaskStore(rebuilt.db).all()} == before


# --- the front ends ---


@pytest.mark.asyncio
async def test_telegram_repeat_by_name_and_by_number(logs):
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
    tid = _task(logs, "Book Arabic mock OPI", due=None)
    reply = AsyncMock()
    await router.process_text("repeat mock OPI every 3 months", reply)
    assert "repeats quarterly" in reply.await_args.args[0]
    assert TaskStore(logs.db).get(f"entry:{tid}").due == TODAY.isoformat()

    await router.process_text("repeat 1 off", reply)  # now on today's agenda
    assert "no longer repeats" in reply.await_args.args[0]

    await router.process_text("repeat nothing like this weekly", reply)
    assert "No open task matches" in reply.await_args.args[0]


def test_mcp_set_task_repeat(logs):
    writes = OpsWrites(logs, Agenda(logs), today=TODAY)
    tid = f"entry:{_task(logs)}"
    out = writes.set_task_repeat(tid, "every 4 weeks after done")
    assert out["task"]["repeat"] == "every 4 weeks after done"
    with pytest.raises(WriteError, match="Can't read"):
        writes.set_task_repeat(tid, "now and then")
    done = writes.set_task_status(tid, "done")
    assert done["task"]["repeat_next"].startswith("entry:")
