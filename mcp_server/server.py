"""Personal Ops MCP server (Phase 1: read-only).

Exposes the deterministic read layer (`ops/ops_queries.py`) as MCP tools so a
conversational client (Claude Code, Claude Desktop, later a Claude.ai custom
connector) can ask about the stored data. This file only does wiring and writes
the tool docstrings. Those docstrings are what the model reads, so they are the
contract: units, ordering, inclusions and exclusions are stated there on purpose.

Run locally over stdio (from the repo root):
    python -m mcp_server.server

Environment:
    OPS_DATA_DIR      directory holding ops.db and the JSONL/agenda files
                      (default: <repo>/ops/log)
    HABITIFY_API_KEY  optional; enables live Habitify reads in get_state
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any, Literal

OPS_DIR = Path(__file__).resolve().parents[1] / "ops"
if str(OPS_DIR) not in sys.path:
    sys.path.insert(0, str(OPS_DIR))

from dotenv import load_dotenv  # noqa: E402
from mcp.server.mcpserver import MCPServer  # noqa: E402
from mcp.server.mcpserver.exceptions import ToolError  # noqa: E402
from mcp.types import ToolAnnotations  # noqa: E402

import location  # noqa: E402
from db import Database  # noqa: E402
from ops_queries import OpsQueries, QueryError  # noqa: E402

INSTRUCTIONS = """\
Personal Ops is one person's log: entries (tagged notes, tasks, food, check-ins),
metrics (weight, steps, mood, ...), habits and daily agendas. All dates are local
calendar days in the user's timezone. Every result includes an `assumptions` block
listing the window, filters and sources that were used. Quote those when you report
a number, and call the tool again with different parameters instead of adjusting
numbers yourself. These tools are read-only.
"""

_READ_ONLY = ToolAnnotations(
    read_only_hint=True,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=False,
)


def _call(fn, *args, **kwargs) -> dict[str, Any]:
    """Turn a QueryError into a ToolError: the model sees our message verbatim
    and can fix its arguments. Any other exception is a bug and stays generic."""
    try:
        return fn(*args, **kwargs)
    except QueryError as exc:
        raise ToolError(str(exc)) from exc


def build_server(queries: OpsQueries) -> MCPServer:
    server = MCPServer(name="personal-ops", instructions=INSTRUCTIONS)

    @server.tool(annotations=_READ_ONLY)
    def get_state(date: str = "today") -> dict[str, Any]:
        """Summary of one day: entries, metrics, food, habits and agenda.

        Args:
            date: YYYY-MM-DD, or "today" / "yesterday" (the user's local day).

        Returns:
            entries.counts_by_tag: number of entries per tag, including the
              auto-generated `habit_missed` rows.
            entries.items: that day's entries, oldest first, excluding
              `habit_missed`. Each has an id, ts (ISO 8601 with offset), tag and
              content.
            metrics: one value per metric key. Steps use the day's maximum (the
              count accumulates); every other key uses the last reading of the day.
              Units: weight kg, sleep hours, mood/energy on the scale they were
              logged in (usually 1–5).
            food: kcal/protein_g/fat_g/carbs_g summed from #food entries' macro
              estimates, net of retractions, or null when nothing is estimable.
            habits: each tracked habit with done_on_date. Daily habits have a
              streak {current, longest}; weekly-goal habits have
              weekly_quota {done, goal, met, week_start (Sunday),
              days_left_in_week} and streak null.
            agenda: that day's agenda items, each with a status of
              open/done/missed.
            assumptions.habits_source: "habitify_live+local", or "local" when
              Habitify was unreachable (habits_fallback_reason says why).
        """
        return _call(queries.get_state, date)

    @server.tool(annotations=_READ_ONLY)
    def list_tasks(
        status: Literal["open", "done", "missed", "someday"] | None = None,
        scope: Literal["tasks", "all"] = "tasks",
        days: int = 30,
    ) -> dict[str, Any]:
        """Tasks from the last `days` days (1–365, including today), oldest first.

        Sources: #task log entries (kind "task_entry"; these have no completion
        tracking yet, so they are always "open"), and daily agenda items (kind
        "agenda_item"; status open, done or missed). With scope="all", backlog
        items (kind "backlog_item", status "someday", no date window) are added.
        Weekly goals are never included.

        Args:
            status: keep only items with this status. Omit for every status.
            scope: "tasks" (default) or "all" to include the backlog.
            days: window length in days, counted back from today.

        Each item has an id like "entry:3788", "agenda:2026-07-06:1" or
        "backlog:ab12cd34". Keep the id; later write tools will take it.
        """
        return _call(queries.list_tasks, status=status, scope=scope, days=days)

    @server.tool(annotations=_READ_ONLY)
    def get_directives() -> dict[str, Any]:
        """Every standing directive or policy the user has declared, oldest first.

        Directives are instructions the user wrote for the system (prefix
        `directive:` or `policy:`). They are never inferred from other entries.
        Legacy rows tagged `values` are included and marked with tag "values".
        Read them as the user's own rules for how to advise and plan. A later
        directive does not automatically cancel an earlier one; if two seem to
        conflict, ask the user.
        """
        return _call(queries.get_directives)

    @server.tool(annotations=_READ_ONLY)
    def get_trend(
        domain: str,
        metric: str,
        days: int = 30,
        aggregation: Literal["latest", "max", "min", "mean"] | None = None,
    ) -> dict[str, Any]:
        """A daily time series: `points` = [{date, value}], oldest first.

        Available (domain/metric → unit, default way to combine readings within a day):
          health/weight → kg, latest      health/steps → steps, max
          health/sleep  → hours, latest   state/mood   → logged scale, mean
          state/energy  → logged scale, mean

        Args:
            domain, metric: one pair from the list above.
            days: window length (1–1825), ending today and including it.
            aggregation: overrides how several readings on one day are combined.

        Days with no reading are omitted, not filled with zero or interpolated.
        assumptions lists the exact window, the aggregation used and how many
        readings were used or skipped.
        """
        return _call(
            queries.get_trend, domain, metric, days=days, aggregation=aggregation
        )

    @server.tool(annotations=_READ_ONLY)
    def get_entries(
        date_from: str,
        date_to: str,
        tag: str | None = None,
        include_noise: bool = False,
    ) -> dict[str, Any]:
        """Log entries between two local dates (both inclusive), oldest first.

        Args:
            date_from, date_to: YYYY-MM-DD, "today" or "yesterday". At most 92
              days apart.
            tag: return only this tag (e.g. "insight", "food", "task",
              "checkin"). An unknown tag returns an error listing the tags that
              exist.
            include_noise: when no tag is given, also include the auto-generated
              `habit_missed` rows (hidden by default; assumptions.hidden_count
              says how many were hidden).

        Metric readings (weight, steps, ...) are not entries; use get_trend or
        get_state for those. Each entry has id, ts (ISO 8601 with offset), date,
        tag, content and optional extra (e.g. voice-note audio features).
        """
        return _call(
            queries.get_entries,
            date_from,
            date_to,
            tag=tag,
            include_noise=include_noise,
        )

    return server


def _habitify_reader():
    key = os.getenv("HABITIFY_API_KEY", "").strip()
    if not key:
        return None
    from habitify import HabitifyClient, HabitifyHabitSync

    # A short per-request timeout; OpsQueries also caps the whole read.
    return HabitifyHabitSync(HabitifyClient(key, timeout=3.0))


def main() -> None:
    # Same .env the bot reads (HABITIFY_API_KEY etc.); real env vars win.
    load_dotenv(Path(__file__).resolve().parents[1] / ".env")
    data_dir = Path(os.getenv("OPS_DATA_DIR", OPS_DIR / "log"))
    db_path = data_dir / "ops.db"
    if not db_path.exists():
        raise SystemExit(f"No database at {db_path} (set OPS_DATA_DIR)")
    location.init(str(data_dir))
    queries = OpsQueries(
        Database(str(db_path), read_only=True), data_dir, habitify=_habitify_reader()
    )
    build_server(queries).run("stdio")


if __name__ == "__main__":
    main()
