"""ops_queries.py — the deterministic read layer behind the MCP server.

Every public method answers one question about the stored data and returns a plain
dict that can be serialized to JSON. Each result carries an `assumptions` block (the
window, timezone, filters, aggregation and data sources actually used) so the
caller, human or model, can see what a number means and ask again with different
parameters.

No MCP, Telegram or LLM imports here, which keeps this layer testable on its own
and keeps "AI at the edges, deterministic core" honest. The MCP server
(`mcp_server/server.py`) is a thin wrapper that turns these into tools.

Reads only: construct it with a `Database(path, read_only=True)` and SQLite itself
refuses any write.
"""

from __future__ import annotations

import json
import logging
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from datetime import date, datetime, timedelta
from pathlib import Path
from statistics import fmean
from typing import Any, Literal, Protocol

import guardrails as gr
from db import Database
from domains import (
    DEFAULT_UNITS,
    Aggregation,
    Domain,
    DomainConfigError,
    MetricDef,
    daily_series,
    last_touched,
    load_domains,
)
from habit_tracker import _matches, compute_streak, load_habit_logs_from_db
from location import current_tz
from logs import food_totals
import weekly_review
from inbox import inbox_items
from projects import ProjectStore
from tasks import TASK_STATUSES, TaskStore, match_agenda

logger = logging.getLogger(__name__)

# Longest window get_entries will return in one call: big enough for a quarter,
# small enough that the result stays readable in a model's context.
MAX_ENTRY_RANGE_DAYS = 92
MAX_TREND_DAYS = 1825
STREAK_LOOKBACK_DAYS = 400
HABITIFY_TIMEOUT_S = 6.0

# Auto-generated bookkeeping rows: one per missed due habit per day. They are
# counted in get_state but not listed unless asked for, or they drown everything.
NOISE_TAGS = frozenset({"habit_missed"})


MAX_EXCLUDED_DAYS = 1825
LAY_OF_THE_LAND_MAX_DAYS = 365
GUARDRAIL_HISTORY_MAX_PERIODS = 52
# Below this relative change between the two halves of a window, a trend is
# "flat" — unless the metric sets its own absolute `flat_within`.
FLAT_THRESHOLD = 0.02


class QueryError(ValueError):
    """Bad input the caller can fix. The message says what was wrong and what
    the valid options are, so a model can correct its own call."""


class HabitifyReader(Protocol):
    """The one Habitify call get_state needs (HabitifyHabitSync satisfies it)."""

    def completions_for_date(self, target_date: str) -> dict[str, Any]: ...


def _week_start(d: date) -> date:
    """The Sunday starting `d`'s week. Same rule as weekly_goals._week_start."""
    return d - timedelta(days=(d.weekday() + 1) % 7)


def _to_number(value: str) -> float | None:
    try:
        n = float(value)
    except (TypeError, ValueError):
        return None
    return n if n == n else None  # drop NaN


def _trend(
    values: dict[str, float], start: date, end: date, flat_within: float | None = None
) -> dict[str, Any]:
    """Direction of a daily series: the mean of the window's second half
    against its first half. Needs a value in each half."""
    mid = start + timedelta(days=(end - start).days // 2)
    first = [v for d, v in values.items() if d <= mid.isoformat()]
    second = [v for d, v in values.items() if d > mid.isoformat()]
    if not first or not second:
        return {"direction": "insufficient_data"}
    m1, m2 = fmean(first), fmean(second)
    change = m2 - m1
    if flat_within is not None:
        flat = abs(change) <= flat_within
    else:
        flat = abs(change) <= FLAT_THRESHOLD * abs(m1) if m1 else change == 0
    return {
        "direction": "flat" if flat else ("up" if change > 0 else "down"),
        "first_half_mean": round(m1, 2),
        "second_half_mean": round(m2, 2),
        "change": round(change, 2),
    }


class OpsQueries:
    def __init__(
        self,
        db: Database,
        log_dir: str | Path,
        habitify: HabitifyReader | None = None,
        today: date | None = None,
        domains: dict[str, Domain] | None = None,
    ) -> None:
        """`today` pins "today" for tests; by default it is the current date in
        the active location's timezone (the same business day the bot writes to).
        `domains` pins the domain definitions for tests; by default
        ops/domains.json is read on every call, so an edit needs no restart."""
        self._domains = domains
        self.db = db
        self.log_dir = Path(log_dir)
        self.habitify = habitify
        self._today = today
        self._pool = ThreadPoolExecutor(max_workers=2)

    # --- Shared helpers ---

    def today(self) -> date:
        return self._today or datetime.now(current_tz()).date()

    def parse_date(self, value: str, field: str = "date") -> date:
        """ISO `YYYY-MM-DD`, or the words `today` / `yesterday`."""
        v = (value or "").strip().lower()
        match v:
            case "today" | "":
                return self.today()
            case "yesterday":
                return self.today() - timedelta(days=1)
        try:
            return date.fromisoformat(v)
        except ValueError:
            raise QueryError(
                f"{field}={value!r} is not a date. Use YYYY-MM-DD, 'today' or 'yesterday'."
            ) from None

    def domains(self) -> dict[str, Domain]:
        if self._domains is not None:
            return self._domains
        try:
            return load_domains()
        except DomainConfigError as exc:
            raise QueryError(f"ops/domains.json: {exc}") from None

    def metric_def(self, domain: str, metric: str) -> MetricDef:
        try:
            return gr.resolve_metric(f"{domain}/{metric}", self.domains())
        except gr.RuleError as exc:
            raise QueryError(str(exc).replace("rule.metric", "domain/metric")) from None

    def parse_exclusions(self, values: list[str] | None) -> tuple[set[date], list[str]]:
        """`exclude_dates` items: 'YYYY-MM-DD' or a range 'YYYY-MM-DD..YYYY-MM-DD'
        (inclusive). Returns the set of days and the normalized list, echoed back
        in assumptions so the caller sees exactly what was dropped."""
        days: set[date] = set()
        normalized: list[str] = []
        for raw in values or []:
            first, sep, last = (raw or "").strip().partition("..")
            try:
                a = date.fromisoformat(first.strip())
                b = date.fromisoformat(last.strip()) if sep else a
            except ValueError:
                raise QueryError(
                    f"exclude_dates item {raw!r} must be 'YYYY-MM-DD' or "
                    "'YYYY-MM-DD..YYYY-MM-DD'."
                ) from None
            if b < a:
                raise QueryError(f"exclude_dates range {raw!r} ends before it starts.")
            days.update(a + timedelta(days=i) for i in range((b - a).days + 1))
            normalized.append(f"{a}..{b}" if sep else a.isoformat())
            if len(days) > MAX_EXCLUDED_DAYS:
                raise QueryError(
                    f"exclude_dates covers more than {MAX_EXCLUDED_DAYS} days."
                )
        return days, normalized

    def _base_assumptions(self) -> dict[str, Any]:
        return {
            "timezone": str(current_tz()),
            "day_boundary": "local midnight in that timezone",
        }

    def _has_table(self, name: str) -> bool:
        return bool(
            self.db.query(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
                (name,),
            )
        )

    def _entries_where(self, where: str, params: tuple, tags: set[str]) -> list[dict]:
        """Effective entries (corrections applied, retractions dropped) whose
        corrected tag is in `tags`. Also pulls rows a correction may have
        retagged INTO `tags`, which a plain `WHERE tag IN …` would miss."""
        corrected = (
            " OR id IN (SELECT ref_entry_id FROM entry_events)"
            if self.db._has_table("entry_events")
            else ""
        )
        rows = self.db.query(
            f"SELECT * FROM entries WHERE ({where}){corrected} ORDER BY ts", params
        )
        return [r for r in self.db.effective_entries(rows) if r["tag"] in tags]

    @staticmethod
    def _entry_dict(r) -> dict[str, Any]:
        out = {
            "id": r["id"],
            "ts": r["ts"],
            "date": r["date"],
            "tag": r["tag"],
            "content": r["content"],
            "source": r.get("source", "telegram"),
        }
        if r.get("corrected"):
            out["corrected"] = True
        extra = r.get("extra", "")
        if extra:
            try:
                out["extra"] = json.loads(extra)
            except ValueError:
                out["extra"] = extra
        return out

    # --- get_entries ---

    def get_entries(
        self,
        date_from: str,
        date_to: str,
        tag: str | None = None,
        include_noise: bool = False,
    ) -> dict[str, Any]:
        start = self.parse_date(date_from, "date_from")
        end = self.parse_date(date_to, "date_to")
        if start > end:
            raise QueryError(
                f"date_from ({start}) is after date_to ({end}). Swap them."
            )
        span = (end - start).days + 1
        if span > MAX_ENTRY_RANGE_DAYS:
            raise QueryError(
                f"Range is {span} days; the maximum is {MAX_ENTRY_RANGE_DAYS}. "
                "Split it into smaller ranges, or filter by tag."
            )
        if tag is not None:
            tag = tag.strip().lstrip("#").lower()
            known = {
                r["tag"] for r in self.db.query("SELECT DISTINCT tag FROM entries")
            }
            if tag not in known:
                raise QueryError(
                    f"Unknown tag {tag!r}. Tags present in the log: "
                    + ", ".join(sorted(known))
                )
        rows = self.db.effective_entries(self.db.entries_for_range(start, end))
        hidden = 0
        items = []
        for r in rows:
            if tag is not None and r["tag"] != tag:
                continue
            if tag is None and not include_noise and r["tag"] in NOISE_TAGS:
                hidden += 1
                continue
            items.append(self._entry_dict(r))
        return {
            "entries": items,
            "assumptions": {
                **self._base_assumptions(),
                "date_from": start.isoformat(),
                "date_to": end.isoformat(),
                "inclusive": True,
                "order": "oldest first (by timestamp)",
                "tag_filter": tag,
                "hidden_noise_tags": sorted(NOISE_TAGS)
                if tag is None and not include_noise
                else [],
                "hidden_count": hidden,
                "metrics_included": False,
                "corrections": (
                    "applied: retracted entries are omitted, corrected ones show the "
                    "corrected tag/content and corrected=true"
                ),
            },
        }

    # --- get_directives ---

    def get_directives(self) -> dict[str, Any]:
        rows = self._entries_where(
            "tag IN ('directive', 'values')", (), {"directive", "values"}
        )
        return {
            "directives": [
                {
                    "id": r["id"],
                    "date": r["date"],
                    "tag": r["tag"],
                    "text": r["content"],
                }
                for r in rows
            ],
            "assumptions": {
                "order": "oldest first",
                "included_tags": ["directive", "values"],
                "note": (
                    "Directives are declared with a 'directive:' or 'policy:' prefix, "
                    "never inferred. 'values' rows are legacy entries from before the "
                    "#values to #directive rename that have not been backfilled. Later "
                    "directives do not automatically supersede earlier ones."
                ),
            },
        }

    # --- get_trend ---

    def get_trend(
        self,
        domain: str,
        metric: str,
        days: int = 30,
        aggregation: Aggregation | None = None,
        exclude_dates: list[str] | None = None,
    ) -> dict[str, Any]:
        m = self.metric_def(domain, metric)
        if not 1 <= days <= MAX_TREND_DAYS:
            raise QueryError(f"days must be between 1 and {MAX_TREND_DAYS}.")
        if aggregation is not None and m.kind != "metric":
            raise QueryError(
                f"{m.ref} counts {m.kind}s per day; aggregation only applies to "
                "metric readings."
            )
        excluded, excluded_list = self.parse_exclusions(exclude_dates)
        end = self.today()
        start = end - timedelta(days=days - 1)
        s = daily_series(self.db, m, start, end, excluded, aggregation)
        return {
            "domain": m.domain,
            "metric": m.name,
            "unit": m.unit,
            "description": m.description,
            "points": [{"date": d, "value": v} for d, v in sorted(s.values.items())],
            "assumptions": {
                **self._base_assumptions(),
                "window_start": start.isoformat(),
                "window_end": end.isoformat(),
                "order": "oldest first",
                "source": m.source_text(),
                "days_without_data": (
                    "counted as 0" if s.zero_filled else "omitted, not zero-filled"
                ),
                "excluded_dates": excluded_list,
                **s.notes,
            },
        }

    # --- Domains (Phase 4) ---

    def list_domains(self) -> dict[str, Any]:
        return {
            "domains": [
                {
                    "domain": d.name,
                    "description": d.description,
                    "metrics": [m.as_dict() for m in d.metrics],
                }
                for d in self.domains().values()
            ],
            "assumptions": {
                "source": "ops/domains.json, written by the user",
            },
        }

    def lay_of_the_land(
        self, days: int = 28, exclude_dates: list[str] | None = None
    ) -> dict[str, Any]:
        if not 4 <= days <= LAY_OF_THE_LAND_MAX_DAYS:
            raise QueryError(f"days must be between 4 and {LAY_OF_THE_LAND_MAX_DAYS}.")
        excluded, excluded_list = self.parse_exclusions(exclude_dates)
        end = self.today()
        start = end - timedelta(days=days - 1)
        out = []
        for d in self.domains().values():
            metrics = []
            for m in d.metrics:
                s = daily_series(self.db, m, start, end, excluded)
                # Trend over complete days only: today's steps, counts and habits
                # are still accumulating and would read as a drop.
                yesterday = end - timedelta(days=1)
                complete = {
                    k: v for k, v in s.values.items() if k <= yesterday.isoformat()
                }
                trend = _trend(complete, start, yesterday, m.flat_within)
                if m.better and trend["direction"] in ("up", "down"):
                    trend["assessment"] = (
                        "improving" if trend["direction"] == m.better else "worsening"
                    )
                touched = last_touched(self.db, m, end)
                real = {k: v for k, v in s.values.items() if not s.zero_filled or v > 0}
                latest = max(real) if real else None
                metrics.append(
                    {
                        **m.as_dict(),
                        "latest": (
                            {"date": latest, "value": real[latest]} if latest else None
                        ),
                        "trend": trend,
                        "window_total" if s.zero_filled else "days_with_data": (
                            round(sum(s.values.values()), 2)
                            if s.zero_filled
                            else len(s.values)
                        ),
                        "last_touched": touched,
                    }
                )
            touched_dates = [x["last_touched"] for x in metrics if x["last_touched"]]
            out.append(
                {
                    "domain": d.name,
                    "description": d.description,
                    "last_touched": max(touched_dates) if touched_dates else None,
                    "metrics": metrics,
                }
            )
        return {
            "domains": out,
            "assumptions": {
                **self._base_assumptions(),
                "window_start": start.isoformat(),
                "window_end": end.isoformat(),
                "excluded_dates": excluded_list,
                "trend_method": (
                    "over complete days only (the window minus today, which is "
                    "still accumulating): mean of the second half minus the first half, over "
                    "days with data; 'flat' when the change is within "
                    f"{FLAT_THRESHOLD:.0%} of the first-half mean, or within the "
                    "metric's own flat_within (in its unit) when set; "
                    "'insufficient_data' without data in both halves"
                ),
                "latest": "the last day in the window with a reading, a nonzero count or the habit done",
                "last_touched": "the same, looking back up to 365 days, ignoring exclusions",
                "counts_and_habits": "days without an entry or the habit count as 0",
            },
        }

    # --- Guardrails (Phase 4) ---

    def _guardrails(self) -> dict[str, dict[str, Any]]:
        if not self._has_table("guardrail_events"):
            return {}
        return gr.fold_events(
            self.db.query("SELECT * FROM guardrail_events ORDER BY id")
        )

    def list_guardrails(self, include_retired: bool = False) -> dict[str, Any]:
        out = []
        for g in self._guardrails().values():
            if not g["active"] and not include_retired:
                continue
            out.append(
                {
                    "id": g["id"],
                    "statement": g.get("statement", ""),
                    "rule": g["rule"],
                    "checks": gr.describe_rule(g["rule"]),
                    "active": g["active"],
                    "created": g["created"],
                    "versions": g["history"],
                }
            )
        return {
            "guardrails": out,
            "assumptions": {
                "source": "guardrail_events (append-only); current rule = latest version",
                "include_retired": include_retired,
            },
        }

    def _check_one(
        self, rule: dict[str, Any], ref: date, excluded: set[date]
    ) -> dict[str, Any]:
        try:
            m = gr.resolve_metric(rule["metric"], self.domains())
        except gr.RuleError as exc:
            return {"status": "invalid", "error": str(exc)}
        start, end = gr.period_bounds(rule["period"], ref)
        s = daily_series(self.db, m, start, min(end, self.today()), excluded)
        return gr.evaluate(rule, s.values, start, end, self.today(), excluded)

    def _reference_date(self, when: str) -> tuple[str, date | None]:
        v = (when or "current").strip().lower()
        if v in ("current", "previous"):
            return v, None
        d = self.parse_date(v, "when")
        if d > self.today():
            raise QueryError("when can't be in the future.")
        return "date", d

    def check_guardrails(
        self, when: str = "current", exclude_dates: list[str] | None = None
    ) -> dict[str, Any]:
        mode, ref_date = self._reference_date(when)
        excluded, excluded_list = self.parse_exclusions(exclude_dates)
        today = self.today()
        results = []
        for g in self._guardrails().values():
            if not g["active"]:
                continue
            period = g["rule"]["period"]
            ref = ref_date or (
                gr.previous_period(period, today) if mode == "previous" else today
            )
            rule, retroactive = gr.rule_in_effect(g, ref)
            res = self._check_one(rule, ref, excluded)
            results.append(
                {
                    "id": g["id"],
                    "statement": g.get("statement", ""),
                    "checks": gr.describe_rule(rule),
                    **res,
                    **({"rule_applied_retroactively": True} if retroactive else {}),
                }
            )
        counts: dict[str, int] = {}
        for r in results:
            counts[r["status"]] = counts.get(r["status"], 0) + 1
        return {
            "results": results,
            "summary": counts,
            "assumptions": {
                **self._base_assumptions(),
                "when": when,
                "periods": "each rule's own period (day / Sunday–Saturday week / month) containing the reference date",
                "rule_version": "the version in force at the end of the reference date",
                "excluded_dates": excluded_list,
                "statuses": (
                    "kept/broken = decided; pending = period still running; "
                    "no_data = finished with nothing to judge; excluded = every day excluded"
                ),
            },
        }

    def guardrail_history(
        self,
        guardrail_id: str,
        periods: int = 8,
        exclude_dates: list[str] | None = None,
    ) -> dict[str, Any]:
        g = self._guardrails().get((guardrail_id or "").strip().lower())
        if g is None:
            raise QueryError(
                f"No guardrail {guardrail_id!r}. Get ids from list_guardrails."
            )
        if not 1 <= periods <= GUARDRAIL_HISTORY_MAX_PERIODS:
            raise QueryError(
                f"periods must be between 1 and {GUARDRAIL_HISTORY_MAX_PERIODS}."
            )
        excluded, excluded_list = self.parse_exclusions(exclude_dates)
        period = g["rule"]["period"]
        ref = gr.previous_period(period, self.today())  # last finished period
        rows = []
        for _ in range(periods):
            rule, retroactive = gr.rule_in_effect(g, gr.period_bounds(period, ref)[1])
            res = self._check_one(rule, ref, excluded)
            res["checks"] = gr.describe_rule(rule)
            if retroactive:
                res["rule_applied_retroactively"] = True
            rows.append(res)
            ref = gr.previous_period(rule["period"], ref)
        rows.reverse()
        decided = [r for r in rows if r["status"] in ("kept", "broken")]
        kept = sum(r["status"] == "kept" for r in decided)
        return {
            "id": g["id"],
            "statement": g.get("statement", ""),
            "periods": rows,
            "adherence": {
                "kept": kept,
                "decided": len(decided),
                "rate": round(kept / len(decided), 2) if decided else None,
            },
            "amendments": [v for v in g["history"] if v["op"] != "add"],
            "assumptions": {
                **self._base_assumptions(),
                "order": "oldest first; finished periods only (the current one is in check_guardrails)",
                "rule_version": (
                    "each period is judged by the version in force at its end; "
                    "periods before the guardrail existed use its first version "
                    "and are flagged rule_applied_retroactively"
                ),
                "adherence_rate": "kept / (kept + broken); no_data and excluded periods don't count",
                "excluded_dates": excluded_list,
            },
        }

    # --- weekly review / inbox (tasks plan, commit 6) ---

    def get_weekly_review(self) -> dict[str, Any]:
        review = weekly_review.build(self.db, self.log_dir, self.today())
        review["assumptions"] = {**self._base_assumptions(), **review["assumptions"]}
        return review

    def list_inbox(self) -> dict[str, Any]:
        items = inbox_items(self.db)
        return {
            "items": items,
            "assumptions": {
                **self._base_assumptions(),
                "inbox": "#inbox entries not yet triaged, oldest first; "
                "triage_inbox removes an item by correcting or retracting it",
            },
        }

    # --- list_projects ---

    def list_projects(
        self, include_closed: bool = False, kind: str | None = None
    ) -> dict[str, Any]:
        projects = ProjectStore(self.db).all()
        if kind:
            projects = [p for p in projects if p.kind == kind]
        if not include_closed:
            projects = [p for p in projects if p.status in ("active", "someday")]
        projects.sort(key=lambda p: (not p.stalled, p.status != "active", p.name))
        return {
            "projects": [p.as_dict() for p in projects],
            "assumptions": {
                **self._base_assumptions(),
                "order": "stalled first, then active, then someday; by name",
                "next_action": (
                    "the last task set as next action, followed along its "
                    "close-the-loop chain (done → next step) to the end"
                ),
                "stalled": (
                    "active and the next action isn't open (done, dropped, "
                    "missed, someday, or none): it needs a new next action. "
                    "A blocked next action counts as waiting, not stalled"
                ),
                "content": (
                    "kind 'content' is a piece of writing with a stage (idea → "
                    "outline → draft → published; published = done). An idea "
                    "without a next action isn't stalled"
                ),
                "excluded": [] if include_closed else ["done and dropped projects"],
            },
        }

    # --- list_tasks ---

    def list_tasks(
        self,
        status: str | None = None,
        scope: Literal["tasks", "all"] = "tasks",
        days: int = 30,
    ) -> dict[str, Any]:
        if status is not None and status not in TASK_STATUSES:
            raise QueryError(
                f"Unknown status {status!r}. Use one of: {', '.join(TASK_STATUSES)}."
            )
        if scope not in ("tasks", "all"):
            raise QueryError("scope must be 'tasks' or 'all'.")
        if not 1 <= days <= 365:
            raise QueryError("days must be between 1 and 365.")
        end = self.today()
        start = end - timedelta(days=days - 1)

        items: list[dict[str, Any]] = []
        all_tasks = TaskStore(self.db).all()
        lo, hi = start.isoformat(), end.isoformat()
        tasks = {t.id: t for t in all_tasks if lo <= t.created <= hi}
        agenda = self._agenda_items(start, end)
        # An agenda item copied from a #task is the same task: list it once,
        # and let the agenda tick stand in for a status the task never got.
        merged = 0
        for item_id, task in match_agenda(all_tasks, agenda).items():
            item = next(i for i in agenda if i["id"] == item_id)
            agenda.remove(item)
            merged += 1
            if task.status_from == "default" and item["status"] != "open":
                task.status = item["status"]
                task.status_from = "agenda tick"
        in_project = ProjectStore(self.db).task_projects()
        for t in tasks.values():
            d = t.as_dict()
            if t.id in in_project:
                d["project"] = in_project[t.id]
            items.append(d)
        items.extend(agenda)
        if scope == "all":
            for b in self._backlog_items():
                items.append(b)
        if status is not None:
            items = [i for i in items if i["status"] == status]
        items.sort(key=lambda i: i["date"])
        return {
            "tasks": items,
            "assumptions": {
                **self._base_assumptions(),
                "window_start": start.isoformat(),
                "window_end": end.isoformat(),
                "order": "oldest first (by date)",
                "sources": ["#task entries", "daily agenda files"]
                + (["backlog (no date window)"] if scope == "all" else []),
                "status_filter": status,
                "excluded": ["weekly goals"]
                + (["backlog (pass scope='all')"] if scope == "tasks" else []),
                "task_status": (
                    "a #task entry's status is its latest status event; with "
                    "none, a done/missed tick on the agenda copy of it "
                    "(status_from='agenda tick'); otherwise 'open'"
                ),
                "agenda_copies_merged": merged,
                "caveats": [
                    "Agenda items are matched to the #task they came from by "
                    "text (date phrase removed); an agenda item with no "
                    "matching #task is listed as its own agenda_item.",
                ],
            },
        }

    def _day_agenda(self, d: date) -> list[dict[str, Any]]:
        """The day's agenda: tasks on it (tasks.on_agenda) plus, for days
        before the switch, the old agenda file's items."""
        from types import SimpleNamespace

        from agenda import Agenda

        agenda = Agenda(
            SimpleNamespace(db=self.db, log_dir=str(self.log_dir)), today=self.today()
        )
        legacy = [
            {k: v for k, v in i.items() if k != "kind"}
            for i in self._agenda_items(d, d)
        ]
        seen = {" ".join(i["text"].lower().split()) for i in legacy}
        tasks = [
            {
                "id": f"entry:{i['id']}",
                "text": i["text"],
                "status": i["status"],
                "due": i["due"],
                "late": i["late"],
            }
            for i in agenda.items_for(d)
            if " ".join(i["text"].lower().split()) not in seen
        ]
        return legacy + tasks

    def _agenda_items(self, start: date, end: date) -> list[dict[str, Any]]:
        out = []
        d = start
        while d <= end:
            fp = self.log_dir / f"{d.isoformat()}-agenda.json"
            if fp.exists():
                try:
                    data = json.loads(fp.read_text())
                except ValueError:
                    logger.warning("Unreadable agenda file %s", fp.name)
                    data = {"items": []}
                for it in data.get("items", []):
                    out.append(
                        {
                            "id": f"agenda:{d.isoformat()}:{it.get('id')}",
                            "kind": "agenda_item",
                            "date": d.isoformat(),
                            "text": it.get("text", ""),
                            "status": it.get("status", "open"),
                            "proposed_by": it.get("source", ""),
                        }
                    )
            d += timedelta(days=1)
        return out

    def _backlog_items(self) -> list[dict[str, Any]]:
        fp = self.log_dir / "backlog.json"
        if not fp.exists():
            return []
        try:
            raw = json.loads(fp.read_text())
        except ValueError:
            logger.warning("Unreadable backlog.json")
            return []
        return [
            {
                "id": f"backlog:{b.get('id')}",
                "kind": "backlog_item",
                "date": b.get("added", ""),
                "text": b.get("text", ""),
                "status": "someday",
                "domain": b.get("domain", ""),
            }
            for b in raw
        ]

    # --- get_state ---

    def get_state(self, day: str = "today") -> dict[str, Any]:
        d = self.parse_date(day)
        entries = self.db.effective_entries(self.db.entries_for_date(d))
        counts: dict[str, int] = {}
        for r in entries:
            counts[r["tag"]] = counts.get(r["tag"], 0) + 1
        listed = [self._entry_dict(r) for r in entries if r["tag"] not in NOISE_TAGS]

        food_rows = [
            {"id": r["id"], "content": r["content"]}
            for r in entries
            if r["tag"] == "food"
        ]
        food = food_totals(self.db, food_rows)

        habits, habit_assumptions = self._habit_state(d)
        return {
            "date": d.isoformat(),
            "entries": {"counts_by_tag": counts, "items": listed},
            "metrics": self._day_metrics(d),
            "food": (
                {k: round(v, 1) for k, v in food.items()} | {"entries": len(food_rows)}
                if food
                else None
            ),
            "habits": habits,
            "agenda": self._day_agenda(d),
            "assumptions": {
                **self._base_assumptions(),
                "entries_order": "oldest first",
                "hidden_noise_tags": sorted(NOISE_TAGS),
                "metrics": "one value per key: max for steps, last reading of the day otherwise",
                "food": (
                    "sum of macro estimates parsed from #food entries, net of "
                    "retractions (food_negations); entries with no estimate are not counted"
                ),
                **habit_assumptions,
            },
        }

    def _day_metrics(self, d: date) -> dict[str, Any]:
        rows = self.db.query(
            "SELECT key, value, unit, ts FROM metrics WHERE date = ? ORDER BY ts",
            (d.isoformat(),),
        )
        out: dict[str, Any] = {}
        for r in rows:
            n = _to_number(r["value"])
            value: Any = n if n is not None else r["value"]
            unit = r["unit"] or DEFAULT_UNITS.get(r["key"], "")
            prev = out.get(r["key"])
            if r["key"] == "steps" and prev and n is not None:
                if isinstance(prev["value"], float) and prev["value"] >= n:
                    continue
            out[r["key"]] = {"value": value, "unit": unit, "ts": r["ts"]}
        return out

    def _tracked_habits(self) -> list[dict[str, Any]]:
        if not self._has_table("habits"):
            return []
        aliases: dict[int, list[str]] = {}
        if self._has_table("habit_aliases"):
            for a in self.db.query("SELECT habit_id, alias FROM habit_aliases"):
                aliases.setdefault(a["habit_id"], []).append(a["alias"])
        out = []
        for r in self.db.query(
            "SELECT * FROM habits WHERE tracked = 1 ORDER BY position, id"
        ):
            keys = r.keys()

            def col(name: str) -> str:
                return (r[name] if name in keys else "") or ""

            paused = None
            if col("paused_from") and col("paused_until"):
                paused = (
                    date.fromisoformat(col("paused_from")),
                    date.fromisoformat(col("paused_until")),
                )
            days = [int(x) for x in r["days"].split(",") if x != ""] or None
            out.append(
                {
                    "name": r["name"].strip(),
                    "section": r["section"],
                    "days": days,
                    "aliases": aliases.get(r["id"], []),
                    "paused": paused,
                    "periodicity": col("goal_periodicity") or "daily",
                    "goal_value": col("goal_value"),
                    "goal_unit": col("goal_unit"),
                }
            )
        return out

    def _live_completions(self, d: date) -> tuple[list[str] | None, str | None]:
        """Names Habitify reports completed on `d`, or (None, reason) on any failure."""
        if self.habitify is None:
            return None, "Habitify not configured"
        future = self._pool.submit(self.habitify.completions_for_date, d.isoformat())
        try:
            result = future.result(timeout=HABITIFY_TIMEOUT_S)
        except FutureTimeout:
            return None, f"Habitify timed out after {HABITIFY_TIMEOUT_S:g}s"
        except Exception as exc:  # network, auth, API shape: all fall back to local
            logger.warning("Habitify read failed: %s", exc)
            return None, f"Habitify error: {type(exc).__name__}"
        return [c["name"].strip().lower() for c in result.get("completed", [])], None

    def _habit_state(self, d: date) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        habits = self._tracked_habits()
        logged_by_day = load_habit_logs_from_db(self.db, STREAK_LOOKBACK_DAYS, today=d)
        live, fallback_reason = self._live_completions(d)
        if live is not None:
            day_logs = logged_by_day.setdefault(d.isoformat(), [])
            day_logs.extend(n for n in live if n not in day_logs)

        def done_on(name: str, aliases: list[str], day: date) -> bool:
            return any(
                _matches(name, logged, aliases)
                for logged in logged_by_day.get(day.isoformat(), [])
            )

        week_start = _week_start(d)
        out = []
        for h in habits:
            row: dict[str, Any] = {
                "name": h["name"],
                "section": h["section"],
                "periodicity": h["periodicity"],
                "done_on_date": done_on(h["name"], h["aliases"], d),
                "paused": bool(h["paused"] and h["paused"][0] <= d <= h["paused"][1]),
            }
            if h["periodicity"] == "weekly":
                done = sum(
                    done_on(h["name"], h["aliases"], week_start + timedelta(days=i))
                    for i in range((d - week_start).days + 1)
                )
                goal = int(_to_number(h["goal_value"]) or 0)
                row["weekly_quota"] = {
                    "week_start": week_start.isoformat(),
                    "done": done,
                    "goal": goal,
                    "met": goal > 0 and done >= goal,
                    "days_left_in_week": 6 - (d - week_start).days,
                }
                row["streak"] = None
            else:
                current, longest = compute_streak(
                    None,
                    h["name"],
                    lookback=STREAK_LOOKBACK_DAYS,
                    due_weekdays=h["days"],
                    logged_by_day=logged_by_day,
                    today=d,
                    paused=h["paused"],
                    aliases=h["aliases"],
                )
                row["streak"] = {"current": current, "longest": longest}
            out.append(row)

        assumptions = {
            "habits_source": "habitify_live+local" if live is not None else "local",
            "habits_fallback_reason": fallback_reason,
            "habit_streaks": (
                f"computed locally over {STREAK_LOOKBACK_DAYS} days: Shabbat and "
                "non-scheduled days never break a streak; one missed due day is "
                "forgiven, two in a row break it; paused windows are skipped"
            ),
            "weekly_quota": "counted from Sunday through the requested date; weekly habits have no daily streak",
        }
        return out, assumptions
