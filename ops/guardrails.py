"""guardrails.py — the user's own rules, checked by code (MCP Phase 4).

A guardrail is a rule the user wrote ("job-search mornings ≥ 3 a week"). It is
stored twice over: the user's own words (`statement`, never evaluated) and a
small structured rule that code checks against a domain metric:

    {"metric": "work/job_search", "period": "week",
     "measure": "days", "op": ">=", "threshold": 3,
     "day_condition": {"op": ">", "value": 0}}      # only for measure "days"

- period: day | week (Sunday–Saturday, like the weekly goals) | month
- measure: how the period's daily values become one number —
  days (how many days meet day_condition; default value > 0), sum, mean, max,
  min, latest
- op / threshold: what that number must satisfy

Storage is append-only (`guardrail_events`: add / amend / retire, each with a
reason), so a deliberate revision is on record and never looks like quiet
drift. The current rule is the latest event per guardrail id.

No MCP, Telegram or LLM imports.
"""

from __future__ import annotations

import json
import operator
import re
from calendar import monthrange
from collections.abc import Callable
from datetime import date, timedelta
from typing import Any

from domains import Domain, MetricDef

PERIODS = ("day", "week", "month")
MEASURES = ("days", "sum", "mean", "max", "min", "latest")
OPS: dict[str, Callable[[float, float], bool]] = {
    ">=": operator.ge,
    ">": operator.gt,
    "<=": operator.le,
    "<": operator.lt,
    "==": operator.eq,
}
_ID_RE = re.compile(r"^[a-z][a-z0-9_]{0,39}$")


class RuleError(ValueError):
    """A rule that can't be checked. The message says which field and why."""


def guardrail_id(value: str) -> str:
    v = (value or "").strip().lower()
    if not _ID_RE.match(v):
        raise RuleError(
            f"guardrail_id {value!r} must be lowercase letters, digits or _, "
            "starting with a letter (e.g. 'job_search_mornings')."
        )
    return v


def resolve_metric(ref: str, domains: dict[str, Domain]) -> MetricDef:
    domain, _, name = (ref or "").strip().lower().partition("/")
    d = domains.get(domain)
    m = d.metric(name) if d else None
    if m is None:
        available = ", ".join(m.ref for d in domains.values() for m in d.metrics)
        raise RuleError(
            f"rule.metric {ref!r} is not a defined domain metric. Available: "
            f"{available}. New metrics are added to ops/domains.json by the user."
        )
    return m


def _number(value: Any, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise RuleError(f"{field} must be a number.")
    return float(value)


def validate_rule(rule: Any, domains: dict[str, Domain]) -> dict[str, Any]:
    """Check a rule and return it normalized (defaults filled in)."""
    if not isinstance(rule, dict):
        raise RuleError(
            "rule must be an object: {metric, period, measure, op, threshold}."
        )
    unknown = set(rule) - {
        "metric",
        "period",
        "measure",
        "op",
        "threshold",
        "day_condition",
    }
    if unknown:
        raise RuleError(f"rule has unknown fields: {', '.join(sorted(unknown))}.")
    m = resolve_metric(rule.get("metric", ""), domains)
    period = rule.get("period")
    if period not in PERIODS:
        raise RuleError(f"rule.period must be one of {', '.join(PERIODS)}.")
    measure = rule.get("measure")
    if measure not in MEASURES:
        raise RuleError(f"rule.measure must be one of {', '.join(MEASURES)}.")
    op = rule.get("op")
    if op not in OPS:
        raise RuleError(f"rule.op must be one of {', '.join(OPS)}.")
    out: dict[str, Any] = {
        "metric": m.ref,
        "period": period,
        "measure": measure,
        "op": op,
        "threshold": _number(rule.get("threshold"), "rule.threshold"),
    }
    cond = rule.get("day_condition")
    if measure == "days":
        cond = cond or {"op": ">", "value": 0}
        if not isinstance(cond, dict) or cond.get("op") not in OPS:
            raise RuleError("rule.day_condition must be {op, value}.")
        out["day_condition"] = {
            "op": cond["op"],
            "value": _number(cond.get("value"), "rule.day_condition.value"),
        }
    elif cond is not None:
        raise RuleError("rule.day_condition only applies when measure is 'days'.")
    if measure == "days" and period == "day" and out["threshold"] > 1:
        raise RuleError("A daily rule counting days can only reach 1.")
    return out


def describe_rule(rule: dict[str, Any]) -> str:
    """Plain-language reading of the structured rule (what code checks)."""
    t = f"{rule['threshold']:g}"
    if rule["measure"] == "days":
        c = rule["day_condition"]
        return (
            f"days per {rule['period']} with {rule['metric']} {c['op']} {c['value']:g}"
            f" {rule['op']} {t}"
        )
    return (
        f"{rule['measure']} of {rule['metric']} per {rule['period']} {rule['op']} {t}"
    )


# --- Events → current state ---


def fold_events(rows: list) -> dict[str, dict[str, Any]]:
    """Guardrails by id from guardrail_events rows (oldest first): the current
    rule and statement, active or retired, plus every version with its reason."""
    out: dict[str, dict[str, Any]] = {}
    for r in rows:
        g = out.get(r["guardrail_id"])
        rule = json.loads(r["rule"]) if r["rule"] else None
        version = {
            "op": r["op"],
            "ts": r["ts"],
            "rule": rule,
            "statement": r["statement"],
            "reason": r["reason"],
            "source": r["source"],
        }
        if g is None:
            g = out[r["guardrail_id"]] = {
                "id": r["guardrail_id"],
                "created": r["ts"],
                "history": [],
            }
        g["history"].append(version)
        g["active"] = r["op"] != "retire"
        if rule is not None:
            g["rule"] = rule
        if r["statement"]:
            g["statement"] = r["statement"]
    return out


def rule_in_effect(g: dict[str, Any], at: date) -> tuple[dict[str, Any], bool]:
    """The rule version in force at the end of day `at`, and whether it is
    applied retroactively (the guardrail didn't exist yet: its first version)."""
    current = None
    for v in g["history"]:
        if v["rule"] is not None and v["ts"][:10] <= at.isoformat():
            current = v["rule"]
    if current is not None:
        return current, False
    first = next(v["rule"] for v in g["history"] if v["rule"] is not None)
    return first, True


# --- Periods ---


def period_bounds(period: str, ref: date) -> tuple[date, date]:
    match period:
        case "day":
            return ref, ref
        case "week":
            start = ref - timedelta(days=(ref.weekday() + 1) % 7)  # Sunday
            return start, start + timedelta(days=6)
        case "month":
            start = ref.replace(day=1)
            return start, ref.replace(day=monthrange(ref.year, ref.month)[1])
    raise RuleError(f"unknown period {period!r}")


def previous_period(period: str, ref: date) -> date:
    """A date inside the period before the one containing `ref`."""
    start, _ = period_bounds(period, ref)
    return start - timedelta(days=1)


# --- Evaluation ---


def evaluate(
    rule: dict[str, Any],
    values: dict[str, float],
    start: date,
    end: date,
    today: date,
    excluded: set[date],
) -> dict[str, Any]:
    """Check one rule over one period. `values` is the metric's daily series
    for the period (excluded days already left out).

    Status:
      kept / broken  — decided (a finished period, or one already decided:
                       e.g. a ">= 3 days" rule met on Tuesday is kept)
      pending        — period still running and not yet decided
      no_data        — a finished period with no readings to judge
      excluded       — every day of the period was excluded by the caller
    """
    period_days = [start + timedelta(days=i) for i in range((end - start).days + 1)]
    counted = [d for d in period_days if d <= today and d not in excluded]
    n_excluded = sum(1 for d in period_days if d in excluded)
    in_progress = end >= today
    base = {
        "period_start": start.isoformat(),
        "period_end": end.isoformat(),
        "in_progress": in_progress,
        "days_counted": len(counted),
        "days_excluded": n_excluded,
        "threshold": rule["threshold"],
        "op": rule["op"],
    }
    if n_excluded == len(period_days):
        return {**base, "status": "excluded", "value": None}

    present = [values[d.isoformat()] for d in counted if d.isoformat() in values]
    measure = rule["measure"]
    value: float | None
    match measure:
        case "days":
            c = rule["day_condition"]
            test = OPS[c["op"]]
            value = float(
                sum(
                    1
                    for d in counted
                    if d.isoformat() in values
                    and test(values[d.isoformat()], c["value"])
                )
            )
        case "sum":
            value = float(sum(present))
        case _:
            if not present:
                value = None
            else:
                match measure:
                    case "mean":
                        value = round(sum(present) / len(present), 2)
                    case "max":
                        value = max(present)
                    case "min":
                        value = min(present)
                    case _:  # latest
                        value = present[-1]
    base["value"] = value
    if value is None:
        return {**base, "status": "pending" if in_progress else "no_data"}
    met = OPS[rule["op"]](value, rule["threshold"])
    if not in_progress:
        return {**base, "status": "kept" if met else "broken"}
    # A running period can already be decided when the measure only moves one
    # way: counts, sums (of non-negative values) and max only grow; min only shrinks.
    grows = measure in ("days", "max") or (
        measure == "sum" and min(present, default=0) >= 0
    )
    shrinks = measure == "min"
    upper = rule["op"] in ("<=", "<")
    lower = rule["op"] in (">=", ">")
    if (grows and lower and met) or (shrinks and upper and met):
        return {**base, "status": "kept"}
    if (grows and upper and not met) or (shrinks and lower and not met):
        return {**base, "status": "broken"}
    return {**base, "status": "pending"}
