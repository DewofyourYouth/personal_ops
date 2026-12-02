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
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from statistics import fmean
from typing import Any, Literal, Protocol

from db import Database
from habit_tracker import _matches, compute_streak, load_habit_logs_from_db
from location import current_tz
from logs import food_totals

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

TASK_STATUSES = ("open", "done", "missed", "someday")

Aggregation = Literal["latest", "max", "min", "mean"]


class QueryError(ValueError):
    """Bad input the caller can fix. The message says what was wrong and what
    the valid options are, so a model can correct its own call."""


class HabitifyReader(Protocol):
    """The one Habitify call get_state needs (HabitifyHabitSync satisfies it)."""

    def completions_for_date(self, target_date: str) -> dict[str, Any]: ...


@dataclass(frozen=True)
class TrendSpec:
    domain: str
    metric: str
    key: str  # metrics.key in SQLite
    unit: str
    aggregation: Aggregation  # default way to collapse several readings in a day
    description: str


# The (domain, metric) pairs get_trend knows about. Phase 4 replaces this with
# user-defined domains; until then it is a fixed, explicit list.
TRENDS: dict[tuple[str, str], TrendSpec] = {
    (s.domain, s.metric): s
    for s in (
        TrendSpec(
            "health",
            "weight",
            "weight",
            "kg",
            "latest",
            "body weight; the last reading of each day",
        ),
        TrendSpec(
            "health",
            "steps",
            "steps",
            "steps",
            "max",
            "daily step count; readings accumulate during the day, so the max is the day's total",
        ),
        TrendSpec("health", "sleep", "sleep", "h", "latest", "hours slept, as logged"),
        TrendSpec(
            "state",
            "mood",
            "mood",
            "",
            "mean",
            "self-reported mood, on the scale it was logged in (usually 1–5)",
        ),
        TrendSpec(
            "state",
            "energy",
            "energy",
            "",
            "mean",
            "self-reported energy, on the scale it was logged in (usually 1–5)",
        ),
    )
}

# Default units for metric keys that were historically logged with an empty unit.
_DEFAULT_UNITS = {"weight": "kg", "steps": "steps", "sleep": "h"}


def _week_start(d: date) -> date:
    """The Sunday starting `d`'s week. Same rule as weekly_goals._week_start."""
    return d - timedelta(days=(d.weekday() + 1) % 7)


def _to_number(value: str) -> float | None:
    try:
        n = float(value)
    except (TypeError, ValueError):
        return None
    return n if n == n else None  # drop NaN


def _aggregate(values: list[float], how: Aggregation) -> float:
    match how:
        case "latest":
            return values[-1]
        case "max":
            return max(values)
        case "min":
            return min(values)
        case "mean":
            return fmean(values)


class OpsQueries:
    def __init__(
        self,
        db: Database,
        log_dir: str | Path,
        habitify: HabitifyReader | None = None,
        today: date | None = None,
    ) -> None:
        """`today` pins "today" for tests; by default it is the current date in
        the active location's timezone (the same business day the bot writes to)."""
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
    ) -> dict[str, Any]:
        spec = TRENDS.get((domain.strip().lower(), metric.strip().lower()))
        if spec is None:
            raise QueryError(
                f"Unknown trend {domain}/{metric}. Available: "
                + ", ".join(f"{d}/{m}" for d, m in TRENDS)
            )
        if not 1 <= days <= MAX_TREND_DAYS:
            raise QueryError(f"days must be between 1 and {MAX_TREND_DAYS}.")
        how: Aggregation = aggregation or spec.aggregation
        end = self.today()
        start = end - timedelta(days=days - 1)
        rows = self.db.query(
            "SELECT date, ts, value FROM metrics WHERE key = ? AND date >= ? "
            "AND date <= ? ORDER BY date, ts",
            (spec.key, start.isoformat(), end.isoformat()),
        )
        by_day: dict[str, list[float]] = {}
        unparseable = 0
        for r in rows:
            n = _to_number(r["value"])
            if n is None:
                unparseable += 1
                continue
            by_day.setdefault(r["date"], []).append(n)
        points = [
            {"date": d, "value": round(_aggregate(vals, how), 2)}
            for d, vals in by_day.items()
        ]
        return {
            "domain": spec.domain,
            "metric": spec.metric,
            "unit": spec.unit,
            "description": spec.description,
            "points": points,
            "assumptions": {
                **self._base_assumptions(),
                "window_start": start.isoformat(),
                "window_end": end.isoformat(),
                "order": "oldest first",
                "one_point_per": "day that has at least one reading",
                "days_without_readings": "omitted, not zero-filled",
                "aggregation_within_day": how,
                "readings_used": sum(len(v) for v in by_day.values()),
                "readings_skipped_unparseable": unparseable,
                "source": f"metrics table, key={spec.key!r}",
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
        statuses = self._task_statuses()
        for r in self._entries_where("tag = 'task'", (), {"task"}):
            if not start.isoformat() <= r["date"] <= end.isoformat():
                continue
            ref = f"entry:{r['id']}"
            item = {
                "id": ref,
                "kind": "task_entry",
                "date": r["date"],
                "text": r["content"],
                "status": statuses.get(ref, "open"),
            }
            extra = r.get("extra") or ""
            if extra:
                try:
                    if due := json.loads(extra).get("due"):
                        item["due"] = due
                except (ValueError, AttributeError):
                    pass
            items.append(item)
        items.extend(self._agenda_items(start, end))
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
                "caveats": [
                    "A #task entry's status is its latest set_task_status event; "
                    "with none it is 'open'. Ticking an agenda item in Telegram "
                    "does not change the matching #task entry.",
                    "A #task entry routed to the agenda can appear twice: once as "
                    "a task_entry and once as an agenda_item.",
                ],
            },
        }

    def _task_statuses(self) -> dict[str, str]:
        """task_ref → latest status from task_events."""
        if not self.db._has_table("task_events"):
            return {}
        return {
            r["task_ref"]: r["status"]
            for r in self.db.query(
                "SELECT task_ref, status FROM task_events ORDER BY id"
            )
        }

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
            "agenda": [
                {k: v for k, v in i.items() if k != "kind"}
                for i in self._agenda_items(d, d)
            ],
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
            unit = r["unit"] or _DEFAULT_UNITS.get(r["key"], "")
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
