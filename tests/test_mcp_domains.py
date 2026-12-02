"""Phase 4: domains, guardrails and transparent analysis.

What these pin down:
- domains.json is validated with messages that name the domain/metric/field,
  and the shipped file keeps the old get_trend pairs working;
- the three metric sources (metric readings, tag counts, habits) produce the
  daily series they claim, and exclude_dates really drops days, echoed back in
  assumptions ("drop the sick week" = call again with exclude_dates);
- guardrails: rules are validated against defined metrics only; evaluation of
  kept / broken / pending / excluded, including a running period that is
  already decided; amendments are append-only and history judges each period
  by the version in force then; retire hides; JSONL replay restores them.
"""

import asyncio
import json
import sys
from datetime import date, datetime, time, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT / "ops"))
sys.path.insert(0, str(ROOT))

import guardrails as gr  # noqa: E402
import location  # noqa: E402
from agenda import Agenda  # noqa: E402
from agenda_queue import AgendaQueue  # noqa: E402
from db import Database  # noqa: E402
from domains import DomainConfigError, load_domains, parse_domains  # noqa: E402
from logs import Logs  # noqa: E402
from ops_queries import OpsQueries, QueryError  # noqa: E402
from ops_writes import OpsWrites, WriteError  # noqa: E402

DOMAINS = parse_domains(
    {
        "domains": [
            {
                "name": "health",
                "metrics": [
                    {
                        "name": "weight",
                        "source": {"metric": "weight"},
                        "better": "down",
                    },
                    {
                        "name": "steps",
                        "source": {"metric": "steps", "aggregation": "max"},
                    },
                ],
            },
            {
                "name": "religious",
                "metrics": [
                    {"name": "shacharit", "source": {"habit": "Pray Shacharit"}}
                ],
            },
            {
                "name": "work",
                "metrics": [
                    {
                        "name": "job_search",
                        "source": {"tag": "task", "contains": "apply"},
                    }
                ],
            },
        ]
    }
)


@pytest.fixture
def logs(tmp_path) -> Logs:
    location.init(str(tmp_path))
    return Logs(str(tmp_path))


def today() -> date:
    return datetime.now(location.current_tz()).date()


def queries(logs) -> OpsQueries:
    return OpsQueries(
        Database(logs.db.path, read_only=True), logs.log_dir, domains=DOMAINS
    )


@pytest.fixture
def writes(logs) -> OpsWrites:
    return OpsWrites(
        logs, Agenda(logs.log_dir), AgendaQueue(logs.log_dir), domains=DOMAINS
    )


def on(d: date) -> datetime:
    return datetime.combine(d, time(9), location.current_tz())


# --- domains.json ---


def test_shipped_domains_file_keeps_the_old_trend_pairs():
    domains = load_domains()
    refs = {m.ref for d in domains.values() for m in d.metrics}
    assert {
        "health/weight",
        "health/steps",
        "health/sleep",
        "state/mood",
        "state/energy",
    } <= refs


@pytest.mark.parametrize(
    "bad,msg",
    [
        ({"domains": [{"name": "x", "metrics": []}]}, "needs 1–3 metrics"),
        (
            {"domains": [{"name": "x", "metrics": [{"name": "a", "source": {}}]}]},
            "x/a: source needs exactly one",
        ),
        (
            {
                "domains": [
                    {
                        "name": "x",
                        "metrics": [
                            {
                                "name": "a",
                                "source": {"metric": "w", "aggregation": "p90"},
                            }
                        ],
                    }
                ]
            },
            "aggregation must be one of",
        ),
        ({"domains": [{"name": "Bad Name", "metrics": []}]}, "lowercase"),
    ],
)
def test_domain_config_errors_name_the_problem(bad, msg):
    with pytest.raises(DomainConfigError, match=msg):
        parse_domains(bad)


# --- series and exclusions ---


def test_metric_tag_and_habit_series(logs):
    t = today()
    logs.write_metric("weight", 90.0, when=on(t - timedelta(days=2)))
    logs.write_metric("weight", 89.5, when=on(t))
    logs.write("habit", "pray shacharit", when=on(t - timedelta(days=1)))
    logs.write("task", "apply to Acme", when=on(t))
    logs.write("task", "buy milk", when=on(t))  # doesn't contain "apply"
    q = queries(logs)

    weight = q.get_trend("health", "weight", days=3)
    assert [p["value"] for p in weight["points"]] == [90.0, 89.5]  # gap omitted
    assert weight["assumptions"]["days_without_data"] == "omitted, not zero-filled"

    shacharit = q.get_trend("religious", "shacharit", days=3)
    assert [p["value"] for p in shacharit["points"]] == [0.0, 1.0, 0.0]
    assert shacharit["assumptions"]["days_without_data"] == "counted as 0"

    jobs = q.get_trend("work", "job_search", days=1)
    assert jobs["points"] == [{"date": t.isoformat(), "value": 1.0}]


def test_exclude_dates_drops_days_and_is_echoed(logs):
    t = today()
    for i, kg in enumerate([95.0, 94.0, 93.0]):
        logs.write_metric("weight", kg, when=on(t - timedelta(days=2 - i)))
    q = queries(logs)
    sick = f"{t - timedelta(days=2)}..{t - timedelta(days=1)}"

    res = q.get_trend("health", "weight", days=3, exclude_dates=[sick])

    assert [p["value"] for p in res["points"]] == [93.0]
    assert res["assumptions"]["excluded_dates"] == [sick]
    with pytest.raises(QueryError, match="must be 'YYYY-MM-DD'"):
        q.get_trend("health", "weight", exclude_dates=["last week"])


def test_unknown_metric_lists_what_exists(logs):
    with pytest.raises(QueryError, match="health/weight"):
        queries(logs).get_trend("arabic", "anki")


def test_lay_of_the_land_trend_assessment_and_last_touched(logs):
    t = today()
    for i in range(8):  # weight falling over 8 days
        logs.write_metric("weight", 95.0 - i, when=on(t - timedelta(days=7 - i)))
        steps = 2000 if i == 7 else 9000  # today: only partway through
        logs.write_metric("steps", steps, when=on(t - timedelta(days=7 - i)))
    logs.write("habit", "pray shacharit", when=on(t - timedelta(days=100)))

    land = {d["domain"]: d for d in queries(logs).lay_of_the_land(days=8)["domains"]}

    weight = land["health"]["metrics"][0]
    assert weight["trend"]["direction"] == "down"
    steps = land["health"]["metrics"][1]
    # Today's partial step count must not read as a drop.
    assert steps["trend"]["direction"] == "flat"
    assert steps["latest"]["value"] == 2000.0
    assert weight["trend"]["assessment"] == "improving"  # better = down
    assert weight["latest"] == {"date": t.isoformat(), "value": 88.0}
    # Nothing in the window, but last touched still found further back.
    religious = land["religious"]
    assert religious["metrics"][0]["latest"] is None
    assert religious["last_touched"] == (t - timedelta(days=100)).isoformat()
    assert land["work"]["last_touched"] is None


# --- guardrail evaluation (pure) ---

WEEK = (date(2026, 11, 29), date(2026, 12, 5))  # Sunday..Saturday


def _eval(rule, values, today_, excluded=frozenset()):
    return gr.evaluate(rule, values, *WEEK, today_, set(excluded))


def _days_rule(op=">=", n=3):
    return gr.validate_rule(
        {
            "metric": "religious/shacharit",
            "period": "week",
            "measure": "days",
            "op": op,
            "threshold": n,
        },
        DOMAINS,
    )


def test_running_week_already_kept_once_threshold_reached():
    values = {"2026-11-29": 1.0, "2026-11-30": 1.0, "2026-12-01": 1.0}
    res = _eval(_days_rule(), values, date(2026, 12, 1))
    assert (res["status"], res["value"], res["in_progress"]) == ("kept", 3.0, True)


def test_running_week_pending_then_finished_week_broken():
    values = {"2026-11-29": 1.0}
    assert _eval(_days_rule(), values, date(2026, 12, 1))["status"] == "pending"
    assert _eval(_days_rule(), values, date(2026, 12, 7))["status"] == "broken"


def test_upper_bound_broken_early():
    # "at most 2 days" already exceeded on Tuesday.
    values = dict.fromkeys(["2026-11-29", "2026-11-30", "2026-12-01"], 1.0)
    assert _eval(_days_rule("<=", 2), values, date(2026, 12, 1))["status"] == "broken"


def test_fully_excluded_week_is_excluded_not_broken():
    week = {WEEK[0] + timedelta(days=i) for i in range(7)}
    res = _eval(_days_rule(), {}, date(2026, 12, 9), week)
    assert res["status"] == "excluded"


def test_mean_rule_with_no_readings_is_no_data():
    rule = gr.validate_rule(
        {
            "metric": "health/weight",
            "period": "week",
            "measure": "mean",
            "op": "<=",
            "threshold": 90,
        },
        DOMAINS,
    )
    assert _eval(rule, {}, date(2026, 12, 9))["status"] == "no_data"


def test_rule_validation_only_accepts_defined_metrics():
    with pytest.raises(gr.RuleError, match="ops/domains.json"):
        gr.validate_rule(
            {
                "metric": "arabic/anki",
                "period": "week",
                "measure": "days",
                "op": ">=",
                "threshold": 3,
            },
            DOMAINS,
        )


# --- guardrail writes, reads, history ---

RULE = {
    "metric": "religious/shacharit",
    "period": "week",
    "measure": "days",
    "op": ">=",
    "threshold": 3,
}


def test_add_check_amend_retire(logs, writes):
    res = writes.add_guardrail(
        "shacharit_3x", "Shacharit at least 3 times a week", RULE
    )
    assert res["guardrail"]["checks"] == (
        "days per week with religious/shacharit > 0 >= 3"
    )
    with pytest.raises(WriteError, match="already exists"):
        writes.add_guardrail("shacharit_3x", "again", RULE)
    with pytest.raises(WriteError, match="ops/domains.json"):
        writes.add_guardrail("anki", "Anki daily", {**RULE, "metric": "arabic/anki"})

    # Last week: done on 3 days → kept.
    start, _ = gr.period_bounds("week", gr.previous_period("week", today()))
    for i in (0, 2, 4):
        logs.write("habit", "Pray Shacharit", when=on(start + timedelta(days=i)))
    q = queries(logs)
    prev = q.check_guardrails("previous")["results"][0]
    assert (prev["status"], prev["value"]) == ("kept", 3.0)

    with pytest.raises(WriteError, match="reason is required"):
        writes.amend_guardrail("shacharit_3x", "", rule={**RULE, "threshold": 4})
    writes.amend_guardrail(
        "shacharit_3x", "raising the bar", rule={**RULE, "threshold": 4}
    )
    g = q.list_guardrails()["guardrails"][0]
    assert g["rule"]["threshold"] == 4
    assert g["statement"] == "Shacharit at least 3 times a week"  # kept
    assert [v["op"] for v in g["versions"]] == ["add", "amend"]

    writes.amend_guardrail("shacharit_3x", "not tracking this now", retire=True)
    assert q.list_guardrails()["guardrails"] == []
    assert q.list_guardrails(include_retired=True)["guardrails"][0]["active"] is False
    assert q.check_guardrails()["results"] == []


def test_history_judges_each_period_by_the_version_in_force(logs):
    """An amendment made two weeks ago applies from then on; older weeks keep
    the old threshold, and weeks before the guardrail existed are flagged."""
    t = today()
    last_week = gr.previous_period("week", t)
    two_ago = gr.previous_period("week", last_week)
    three_ago = gr.previous_period("week", two_ago)
    # Done twice in each of the last three weeks.
    for ref in (last_week, two_ago, three_ago):
        start, _ = gr.period_bounds("week", ref)
        for i in (0, 1):
            logs.write("habit", "Pray Shacharit", when=on(start + timedelta(days=i)))

    def event(ts: date, op: str, threshold: int, reason: str) -> None:
        logs.db.insert_event(
            "guardrail_event",
            {
                "uid": f"u-{op}-{ts}",
                "ts": f"{ts}T08:00:00+02:00",
                "guardrail_id": "shacharit",
                "op": op,
                "rule": json.dumps(
                    {**gr.validate_rule(RULE, DOMAINS), "threshold": threshold}
                ),
                "statement": "Shacharit" if op == "add" else "",
                "reason": reason,
                "source": "claude",
            },
        )

    event(gr.period_bounds("week", two_ago)[0], "add", 3, "added by the user")
    event(gr.period_bounds("week", last_week)[0], "amend", 2, "3 was too much")

    hist = queries(logs).guardrail_history("shacharit", periods=3)
    statuses = [(p["status"], p["threshold"]) for p in hist["periods"]]
    assert statuses == [("broken", 3.0), ("broken", 3.0), ("kept", 2.0)]
    assert hist["periods"][0]["rule_applied_retroactively"] is True
    assert "rule_applied_retroactively" not in hist["periods"][1]
    assert hist["adherence"] == {"kept": 1, "decided": 3, "rate": 0.33}
    assert hist["amendments"][0]["reason"] == "3 was too much"


def test_guardrail_events_replay_from_jsonl(logs, writes, tmp_path):
    writes.add_guardrail("shacharit_3x", "Shacharit 3x a week", RULE)
    replay = tmp_path / "replay"
    replay.mkdir()
    for fp in Path(logs.log_dir).glob("*.jsonl"):
        (replay / fp.name).write_text(fp.read_text())
    fresh = Logs(str(replay))
    fresh.sync_jsonl_to_db()
    rows = fresh.db.query("SELECT guardrail_id, op, source FROM guardrail_events")
    assert [tuple(r) for r in rows] == [("shacharit_3x", "add", "claude")]


# --- MCP wiring ---


def test_phase4_tools_registered(logs, writes):
    from mcp import Client

    from mcp_server.server import build_server

    async def run():
        async with Client(build_server(queries(logs), writes=writes)) as client:
            tools = {t.name: t for t in (await client.list_tools()).tools}
            bad = await client.call_tool(
                "add_guardrail",
                {"guardrail_id": "x", "statement": "x", "rule": {"metric": "no/such"}},
            )
            land = await client.call_tool("lay_of_the_land", {})
            return tools, bad, land

    tools, bad, land = asyncio.run(run())
    reads = {
        "list_domains",
        "lay_of_the_land",
        "list_guardrails",
        "check_guardrails",
        "guardrail_history",
    }
    assert reads <= tools.keys()
    assert all(tools[n].annotations.read_only_hint for n in reads)
    assert {"add_guardrail", "amend_guardrail"} <= tools.keys()
    assert bad.is_error and "not a defined domain metric" in bad.content[0].text
    assert not land.is_error
