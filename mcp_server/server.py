"""Personal Ops MCP server (read tools, plus append-only write tools since Phase 3).

Exposes the deterministic read layer (`ops/ops_queries.py`) as MCP tools so a
conversational client (Claude Code, Claude Desktop, later a Claude.ai custom
connector) can ask about the stored data. This file only does wiring and writes
the tool docstrings. Those docstrings are what the model reads, so they are the
contract: units, ordering, inclusions and exclusions are stated there on purpose.

Run locally over stdio:
    python mcp_server/server.py

Run remotely (Streamable HTTP + OAuth, behind Caddy for TLS):
    python mcp_server/server.py --http

Environment:
    OPS_DATA_DIR               directory holding ops.db and the JSONL/agenda files
                               (default: <repo>/ops/log)
    HABITIFY_API_KEY           optional; enables live Habitify reads in get_state
    MCP_READ_ONLY              "1" registers only the read tools (no writes at all)
  --http only:
    MCP_PUBLIC_URL             public origin, e.g. https://ops.example.com (no path)
    MCP_CONSENT_PASSWORD_HASH  from `python mcp_server/auth.py hash-password`
    MCP_AUTH_DB                default: $OPS_DATA_DIR/mcp_auth.db
    MCP_PORT                   default: 8765
"""

from __future__ import annotations

import os
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

ROOT = Path(__file__).resolve().parents[1]
OPS_DIR = ROOT / "ops"
for _p in (OPS_DIR, ROOT):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from dotenv import load_dotenv  # noqa: E402
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions  # noqa: E402
from mcp.server.auth.settings import RevocationOptions  # noqa: E402
from mcp.server.mcpserver import MCPServer  # noqa: E402
from mcp.server.transport_security import TransportSecuritySettings  # noqa: E402
from starlette.applications import Starlette  # noqa: E402
from starlette.requests import Request  # noqa: E402
from starlette.responses import JSONResponse  # noqa: E402
from mcp.server.mcpserver.exceptions import ToolError  # noqa: E402
from mcp.types import ToolAnnotations  # noqa: E402

import location  # noqa: E402
from db import Database  # noqa: E402
from mcp_server.auth import SCOPE, AuthStore, OpsAuthProvider  # noqa: E402
from ops_queries import OpsQueries, QueryError  # noqa: E402
from ops_writes import OpsWrites  # noqa: E402

INSTRUCTIONS = """\
Personal Ops is one person's log: entries (tagged notes, tasks, food, check-ins),
metrics (weight, steps, mood, ...), habits and daily agendas. All dates are local
calendar days in the user's timezone. Every result includes an `assumptions` block
listing the window, filters and sources that were used. Quote those when you report
a number, and call the tool again with different parameters instead of adjusting
numbers yourself.
"""

WRITE_INSTRUCTIONS = """
Write tools only ever add records; nothing is edited or deleted in place.
A correction or retraction is recorded alongside the original, with a reason, and
every write is marked as coming from Claude. Write only what the user asked for or
clearly confirmed: don't log your own inferences as entries, and never add or
change a guardrail the user didn't state. Pass an
idempotency_key when you might retry, so a retry can't create a duplicate.
"""

_WRITE = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=False,  # append-only: nothing is overwritten or removed
    idempotent_hint=False,
    open_world_hint=False,
)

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


def build_server(
    queries: OpsQueries,
    auth_provider: OpsAuthProvider | None = None,
    writes: OpsWrites | None = None,
) -> MCPServer:
    """The MCP server. With `auth_provider`, it is also an OAuth authorization
    server: /mcp requires a bearer token and the OAuth endpoints plus the consent
    page are mounted next to it. Without it (stdio), there is no auth."""
    auth = None
    if auth_provider is not None:
        issuer = auth_provider.issuer_url
        auth = AuthSettings(
            issuer_url=issuer,
            # Must equal the URL the user types into Claude, path included.
            resource_server_url=f"{issuer}/mcp",
            required_scopes=[SCOPE],
            client_registration_options=ClientRegistrationOptions(
                enabled=True, valid_scopes=[SCOPE], default_scopes=[SCOPE]
            ),
            revocation_options=RevocationOptions(enabled=True),
            # Only this server issues tokens, and only for itself, so there is
            # no other audience a token could be meant for.
            validate_token_resource=False,
        )
    server = MCPServer(
        name="personal-ops",
        instructions=INSTRUCTIONS
        + (WRITE_INSTRUCTIONS if writes else "These tools are read-only.\n"),
        auth=auth,
        auth_server_provider=auth_provider,
    )
    if auth_provider is not None:
        server.custom_route("/consent", methods=["GET", "POST"])(
            auth_provider.consent_page
        )

    @server.custom_route("/health", methods=["GET"])
    async def health(_: Request) -> JSONResponse:
        return JSONResponse({"status": "ok"})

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
        status: Literal["open", "done", "missed", "dropped", "someday"] | None = None,
        scope: Literal["tasks", "all"] = "tasks",
        days: int = 30,
    ) -> dict[str, Any]:
        """Tasks from the last `days` days (1–365, including today), oldest first.

        Sources: #task log entries (kind "task_entry"; status is the latest
        status event, "open" if none; "due" when the task has a due date), and
        daily agenda items (kind "agenda_item"; status open, done or missed).
        An agenda item copied from a #task is listed once, as the task; if the
        task never got a status event, the agenda tick supplies it
        (status_from="agenda tick"). With scope="all", backlog
        items (kind "backlog_item", status "someday", no date window) are added.
        Weekly goals are never included.

        Args:
            status: keep only items with this status. Omit for every status.
            scope: "tasks" (default) or "all" to include the backlog.
            days: window length in days, counted back from today.

        Each item has an id like "entry:3788", "agenda:2026-07-06:1" or
        "backlog:ab12cd34". Pass it to set_task_status to change a status.
        """
        return _call(queries.list_tasks, status=status, scope=scope, days=days)

    @server.tool(annotations=_READ_ONLY)
    def get_weekly_review() -> dict[str, Any]:
        """The weekly review: what got done, what was let go, and what needs a
        decision (inbox, overdue, pushed again and again, undated tasks,
        stalled projects), plus what's waiting and which projects are moving.

        Go through `needs_a_decision` with the user one section at a time.
        For each item ask which disposition fits; `dispositions` names the
        tool for each (reschedule_task, defer_task, set_task_status someday,
        drop_task, triage_inbox, set_next_action). Don't decide for them.
        """
        return _call(queries.get_weekly_review)

    @server.tool(annotations=_READ_ONLY)
    def list_inbox() -> dict[str, Any]:
        """Captured items not yet triaged (#inbox entries), oldest first."""
        return _call(queries.list_inbox)

    @server.tool(annotations=_READ_ONLY)
    def list_projects(
        include_closed: bool = False,
        kind: Literal["project", "content"] | None = None,
    ) -> dict[str, Any]:
        """The user's projects, each with exactly one next action, and their
        content pieces (writing: kind "content", with a stage and notes).

        A project is an outcome bigger than one task. Its next action is the
        one task to do next; `stalled: true` means it has none that's open
        and needs one (ask the user what the very next step is, then call
        set_next_action). Stalled projects come first. A content piece moves
        idea → outline → draft → published, and keeps its notes together.

        Args:
            include_closed: also list done and dropped ones (published pieces
                are done).
            kind: only "project" or only "content"; default both.
        """
        return _call(queries.list_projects, include_closed=include_closed, kind=kind)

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
        aggregation: Literal["latest", "max", "min", "mean", "sum"] | None = None,
        exclude_dates: list[str] | None = None,
    ) -> dict[str, Any]:
        """A daily time series for one domain metric: `points` = [{date, value}],
        oldest first.

        The domain/metric pairs are the user's own, from list_domains (e.g.
        health/weight, health/steps, state/mood). Each metric's `source` says
        where its numbers come from.

        Args:
            domain, metric: a pair from list_domains.
            days: window length (1–1825), ending today and including it.
            aggregation: for metric readings only, overrides how several
                readings on one day are combined.
            exclude_dates: days to leave out, each 'YYYY-MM-DD' or an inclusive
                range 'YYYY-MM-DD..YYYY-MM-DD' (e.g. a sick week).

        Days with no reading are omitted for metric readings; tag counts and
        habits count a day without an entry as 0. assumptions says which applies,
        the exact window, and what was excluded.
        """
        return _call(
            queries.get_trend,
            domain,
            metric,
            days=days,
            aggregation=aggregation,
            exclude_dates=exclude_dates,
        )

    @server.tool(annotations=_READ_ONLY)
    def list_domains() -> dict[str, Any]:
        """The user's domains (areas of life they track) and each domain's 1–3
        metrics: name, unit, description and the exact data source.

        The user defines these in ops/domains.json. You can't add or change one;
        if the user wants a new domain or metric, tell them to add it there.
        """
        return _call(queries.list_domains)

    @server.tool(annotations=_READ_ONLY)
    def lay_of_the_land(
        days: int = 28, exclude_dates: list[str] | None = None
    ) -> dict[str, Any]:
        """One overview across every domain: per metric, the latest value, the
        trend direction over the window and when it was last touched; per
        domain, when anything in it was last touched.

        Args:
            days: window for latest value and trend (4–365, ending today).
            exclude_dates: days to leave out, 'YYYY-MM-DD' or
                'YYYY-MM-DD..YYYY-MM-DD'.

        Trend = second-half mean vs first-half mean of the window ('up', 'down',
        'flat', or 'insufficient_data'). Where the user set which way is better,
        an `assessment` says improving or worsening. The method is spelled out
        in assumptions: quote it rather than overstating a trend.
        """
        return _call(queries.lay_of_the_land, days=days, exclude_dates=exclude_dates)

    @server.tool(annotations=_READ_ONLY)
    def list_guardrails(include_retired: bool = False) -> dict[str, Any]:
        """The user's guardrails: rules they set for themselves. Each has the
        user's own words (`statement`), the structured `rule` code checks, a
        plain reading of that rule (`checks`) and every version with its reason.
        """
        return _call(queries.list_guardrails, include_retired=include_retired)

    @server.tool(annotations=_READ_ONLY)
    def check_guardrails(
        when: str = "current", exclude_dates: list[str] | None = None
    ) -> dict[str, Any]:
        """Kept or broken, per active guardrail. Each rule is checked over its
        own period (day, Sunday–Saturday week, or month).

        Args:
            when: 'current' (the period containing today), 'previous' (the one
                before it), or a date (YYYY-MM-DD / 'yesterday') whose period to check.
            exclude_dates: days to leave out, 'YYYY-MM-DD' or
                'YYYY-MM-DD..YYYY-MM-DD'. A period with every day excluded is
                reported as 'excluded'.

        Status: kept / broken (decided; a running period can already be decided,
        e.g. '>= 3 days' reached on Tuesday), pending (still running),
        no_data, excluded, or invalid (the rule's metric was removed from
        domains.json). Report these as they are: don't soften a broken one.
        """
        return _call(queries.check_guardrails, when=when, exclude_dates=exclude_dates)

    @server.tool(annotations=_READ_ONLY)
    def guardrail_history(
        guardrail_id: str, periods: int = 8, exclude_dates: list[str] | None = None
    ) -> dict[str, Any]:
        """Adherence over time for one guardrail: the last N finished periods,
        oldest first, each kept/broken/no_data/excluded, plus the adherence rate
        and every amendment with its reason.

        Each period is judged by the rule version in force at its end, so a
        deliberate amendment shows as a change of rule, not as drift.

        Args:
            guardrail_id: from list_guardrails.
            periods: how many finished periods (1–52).
            exclude_dates: days to leave out, as in check_guardrails.
        """
        return _call(
            queries.guardrail_history,
            guardrail_id,
            periods=periods,
            exclude_dates=exclude_dates,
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

    if writes is not None:
        _register_write_tools(server, writes)
    return server


def _register_write_tools(server: MCPServer, writes: OpsWrites) -> None:
    @server.tool(annotations=_WRITE)
    def log_entry(
        tag: str,
        content: str,
        date: str = "today",
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Add one entry to the log, the same as a Telegram message with that tag.

        Use it only for something the user said or confirmed, in their words.

        Args:
            tag: one of insight, hypothesis, note, task, friction, win, backlog,
                checkin, log, time, injection, skip, directive, discrete.
                Not "food": use log_food, with a macro estimate. Not "habit":
                Habitify owns habits. Use "directive" only when the
                user explicitly states a rule or policy for themselves.
            content: the entry text (up to 4000 characters).
            date: "today" (default), "yesterday" or YYYY-MM-DD, up to 30 days
                back. Never the future. A backdated entry is stamped at noon.
            idempotency_key: any string unique to this entry; repeating a call
                with the same key returns the first entry (duplicate=true)
                instead of logging it twice.

        A "task" entry dated today whose text names a day ("tomorrow", "on
        Sunday", "in 3 days", YYYY-MM-DD) is also scheduled. For tasks, prefer
        add_task.

        Returns the stored entry (with its id) and `duplicate`.
        """
        return _call(
            writes.log_entry, tag, content, day=date, idempotency_key=idempotency_key
        )

    @server.tool(annotations=_WRITE)
    def record_correction(
        entry_id: int,
        reason: str,
        tag: str | None = None,
        content: str | None = None,
        retract: bool = False,
    ) -> dict[str, Any]:
        """Correct or retract an existing entry. The original is kept.

        The correction is recorded alongside the original entry, with your reason,
        and every read tool shows the corrected version from then on: a retracted
        entry disappears from results, and a corrected one shows the new tag or
        content with corrected=true. The latest correction wins. A correction made
        after a retraction brings the entry back.

        Args:
            entry_id: the entry's id, from get_entries or get_state.
            reason: why, in a few words (required), e.g. "user: this was a task".
            tag: the corrected tag (same tags as log_entry).
            content: the corrected text.
            retract: true to withdraw the entry entirely (an entry logged by
                mistake). Don't combine it with tag or content.

        A tag change is also recorded as classifier training data.
        """
        return _call(
            writes.record_correction,
            entry_id,
            reason,
            tag=tag,
            content=content,
            retract=retract,
        )

    @server.tool(annotations=_WRITE)
    def log_food(
        description: str,
        items: list[dict[str, Any]],
        date: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Log something the user ate, WITH your macro estimate. Always use
        this for food (log_entry refuses tag "food").

        Estimate each item yourself from the description (typical portions if
        unstated; ask only if the amount is truly unclear) and tell the user
        the total you logged. Foods the user has saved defaults for are
        matched by exact name and use the saved numbers instead.

        Args:
            description: what was eaten, in the user's words ("shakshuka and
                two slices of bread").
            items: one dict per item: name, portion ("2 eggs", "1 slice"),
                kcal, protein_g, fat_g, carbs_g (numbers), optional servings
                (multiplier, default 1).
            date: "today" (default), "yesterday" or YYYY-MM-DD, up to 30 days back.
            idempotency_key: as in log_entry.

        Returns the entry, the totals and an `assumptions` block (including
        which items came from saved defaults).
        """
        return _call(
            writes.log_food,
            description,
            items,
            day=date,
            idempotency_key=idempotency_key,
        )

    @server.tool(annotations=_WRITE)
    def add_task(
        text: str,
        due: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Add a task the user asked for. It's logged as a #task entry.

        Args:
            text: what to do, in the user's words (up to 500 characters).
            due: optional: "today", "tomorrow" or YYYY-MM-DD. If omitted, a day
                named in the text ("call mom on Sunday") is used. Due today puts
                it on today's agenda. A later date sends it to the user in
                Telegram as "📋 Due today" on the morning of that day.
            idempotency_key: as in log_entry.

        Returns task_id ("entry:N") for set_task_status, plus due and where it
        was scheduled.
        """
        return _call(writes.add_task, text, due=due, idempotency_key=idempotency_key)

    @server.tool(annotations=_WRITE)
    def set_task_status(
        task_id: str,
        status: Literal["open", "done", "missed", "dropped", "someday"],
        note: str = "",
    ) -> dict[str, Any]:
        """Record a task's new status. Earlier statuses stay in its history.

        Args:
            task_id: an "entry:N" id from list_tasks (today's agenda items are
                tasks too). agenda:… ids are read-only history; backlog items
                can't be changed here.
            status: open, done, missed, dropped or someday. dropped needs a
                reason in `note` (prefer drop_task).
            note: optional context ("done early").

        Returns the task after the change and an `assumptions` block.
        """
        return _call(writes.set_task_status, task_id, status, note=note)

    @server.tool(annotations=_WRITE)
    def complete_task(
        task_id: str,
        outcome: str = "",
        next_step: str = "",
        next_due: str | None = None,
    ) -> dict[str, Any]:
        """Close the loop on a task: mark it done, record what came of it, and
        turn the next step into a new task linked to it. Prefer this over
        set_task_status(done) when the user says how it went or what's next.

        Args:
            task_id: "entry:N" from list_tasks.
            outcome: what happened, in the user's words ("they sent the quote").
            next_step: optional follow-up task text ("compare quotes Sunday").
            next_due: optional "today", "tomorrow" or YYYY-MM-DD; otherwise a
                day named in next_step is used, else it's undated.

        Returns the done task (with next_task), the new task (with follows),
        and an `assumptions` block.
        """
        return _call(
            writes.complete_task,
            task_id,
            outcome=outcome,
            next_step=next_step,
            next_due=next_due,
        )

    @server.tool(annotations=_WRITE)
    def reschedule_task(task_id: str, due: str | None) -> dict[str, Any]:
        """Set or clear an open task's due date.

        Use when the user gives the task a new date ("move X to the 15th"). For
        "not today" / "push it" use defer_task instead, which is counted.

        Args:
            task_id: "entry:N" from list_tasks.
            due: "today", "tomorrow", YYYY-MM-DD, or null to make it undated
                (off the agenda until it gets a date again).
        """
        return _call(writes.reschedule_task, task_id, due)

    @server.tool(annotations=_WRITE)
    def defer_task(
        task_id: str, until: str | None = None, reason: str = ""
    ) -> dict[str, Any]:
        """Push an open task off today: "not today", "do it Sunday".

        Every defer is counted (the task's `deferrals`), so a task that keeps
        getting pushed shows up as such in list_tasks and the weekly review.

        Args:
            task_id: "entry:N" from list_tasks.
            until: "tomorrow" (the default) or YYYY-MM-DD; must be after today.
            reason: optional, in the user's words ("waiting for the form").
        """
        return _call(writes.defer_task, task_id, until=until, reason=reason)

    @server.tool(annotations=_WRITE)
    def drop_task(task_id: str, reason: str) -> dict[str, Any]:
        """Decide not to do a task. Nothing is deleted: the task gets status
        "dropped" with the reason, and stays in its history.

        Args:
            task_id: "entry:N" from list_tasks.
            reason: required, a few words on why ("no longer relevant").
        """
        return _call(writes.drop_task, task_id, reason)

    @server.tool(annotations=_WRITE)
    def add_task_note(task_id: str, text: str) -> dict[str, Any]:
        """Write a note on a task (context, progress, what's next). Notes come
        back with the task wherever it is listed.

        Args:
            task_id: "entry:N" from list_tasks.
            text: the note, up to 4000 characters.
        """
        return _call(writes.add_task_note, task_id, text)

    @server.tool(annotations=_WRITE)
    def link_note(task_id: str, note_id: str) -> dict[str, Any]:
        """Attach an existing #note entry to a task, so it's listed with the
        task. The note itself is unchanged.

        Args:
            task_id: "entry:N" from list_tasks.
            note_id: "entry:N" of a #note (from get_entries with tag "note").
        """
        return _call(writes.link_note, task_id, note_id)

    @server.tool(annotations=_WRITE)
    def block_task(
        task_id: str, waiting_on: str, nudge_after: str | None = None
    ) -> dict[str, Any]:
        """Mark an open task as waiting on someone or something ("waiting on
        Everlaw's reply"). It leaves the agenda; Telegram nudges the user from
        nudge_after on until it's unblocked. Blocking again updates both.

        Args:
            task_id: "entry:N" from list_tasks.
            waiting_on: who or what, in the user's words.
            nudge_after: YYYY-MM-DD or "tomorrow"; default in 3 days.
        """
        return _call(writes.block_task, task_id, waiting_on, nudge_after=nudge_after)

    @server.tool(annotations=_WRITE)
    def unblock_task(task_id: str, note: str = "") -> dict[str, Any]:
        """The thing a task waited on arrived: it goes back on today's agenda,
        listed first.

        Args:
            task_id: "entry:N" of a blocked task (list_tasks shows `blocked`).
            note: optional ("they replied with the quote").
        """
        return _call(writes.unblock_task, task_id, note=note)

    @server.tool(annotations=_WRITE)
    def set_task_repeat(task_id: str, every: str) -> dict[str, Any]:
        """Make an open task recur, or stop it. When an instance is marked done
        or missed (by any route), the next one is created as a new task due by
        the rule; past periods are skipped, so it never piles up. Dropping an
        instance ends the series. list_tasks shows `repeat`, `repeats_from`
        and `repeat_next`.

        Args:
            task_id: "entry:N" of an open task (create it with add_task first).
            every: "daily", "weekly", "monthly", "quarterly", "yearly",
                "every N days|weeks|months|years", "every <weekday>"; add
                "after done" to count from completion instead of the due date
                ("every 4 weeks after done"). "off" stops repeating.
        """
        return _call(writes.set_task_repeat, task_id, every)

    @server.tool(annotations=_WRITE)
    def set_task_time(task_id: str, at: str) -> dict[str, Any]:
        """Give an open task a time-of-day nudge: Telegram sends it at that
        time (with Done / Missed / Tomorrow buttons) on each day it's due and
        still open, not just in the morning list. Combine with
        set_task_repeat for a daily routine ("read with Moshe Noach" daily at
        bedtime). Repeats keep the time.

        Args:
            task_id: "entry:N" of an open task. An undated task becomes due today.
            at: "21:30", "9pm", or "bedtime" (the user's OPS_BEDTIME setting;
                stored as the word, so changing the setting moves it). "off"
                removes the nudge.
        """
        return _call(writes.set_task_time, task_id, at)

    @server.tool(annotations=_WRITE)
    def capture(text: str) -> dict[str, Any]:
        """Drop something in the inbox without deciding what it is yet. Use
        when the user says "capture", "inbox" or "remind me to think about".
        It isn't classified or scheduled; triage_inbox (or the weekly review)
        decides later.

        Args:
            text: the thought, in the user's words.
        """
        return _call(writes.capture, text)

    @server.tool(annotations=_WRITE)
    def triage_inbox(
        entry_id: str,
        disposition: Literal["task", "someday", "note", "project", "drop"],
        due: str | None = None,
        reason: str = "",
        project: str = "",
    ) -> dict[str, Any]:
        """Decide what an inbox item is. It leaves the inbox.

        Args:
            entry_id: "entry:N" from list_inbox.
            disposition: task (to do), someday (keep, off the agenda), note,
                project (becomes that project's next action), or drop.
            due: for task/someday/project: "today", "tomorrow" or
                YYYY-MM-DD; default a day named in the text, else undated.
            reason: required for drop.
            project: for disposition "project": its id or name.
        """
        return _call(
            writes.triage_inbox,
            entry_id,
            disposition,
            due=due,
            reason=reason,
            project=project,
        )

    @server.tool(annotations=_WRITE)
    def create_project(name: str, outcome: str, next_action: str) -> dict[str, Any]:
        """Start a project: an outcome that takes more than one task.

        Args:
            name: short name ("Levantine OPI").
            outcome: what done looks like ("OPI booked and taken, 2+ rating").
            next_action: required. The very next physical step, as text (a new
                task is created) or an open task id "entry:N".
        """
        return _call(writes.create_project, name, outcome, next_action)

    @server.tool(annotations=_WRITE)
    def set_next_action(project: str, next_action: str) -> dict[str, Any]:
        """Replace a project's next action (there is only ever one).

        Args:
            project: "project:<slug>" from list_projects, or its name.
            next_action: text (a new task) or an open task id "entry:N".
        """
        return _call(writes.set_next_action, project, next_action)

    @server.tool(annotations=_WRITE)
    def set_project_status(
        project: str,
        status: Literal["active", "someday", "done", "dropped"],
        reason: str = "",
    ) -> dict[str, Any]:
        """Change a project's status. Nothing is deleted.

        Args:
            project: "project:<slug>" or its name.
            status: active, someday, done or dropped (dropped needs a reason).
            reason: why, in the user's words.
        """
        return _call(writes.set_project_status, project, status, reason=reason)

    @server.tool(annotations=_WRITE)
    def create_content(
        title: str, site: str = "", next_action: str = "", outcome: str = ""
    ) -> dict[str, Any]:
        """Start a piece of writing (a blog post, an explainer) as an idea.
        It keeps its notes together and moves idea → outline → draft →
        published (set_content_stage). Use add_project_note for ideas about it.

        Args:
            title: working title ("Rav Tzadok explainer").
            site: where it's for, if known ("dewofyouryouth", "dailyderja").
            next_action: optional while it's an idea: text (a new task) or an
                open task id "entry:N". From outline on, it needs one.
            outcome: optional, what the piece should do for the reader.
        """
        return _call(writes.create_content, title, site, next_action, outcome)

    @server.tool(annotations=_WRITE)
    def set_content_stage(
        content: str,
        stage: Literal["idea", "outline", "draft", "published"],
        url: str = "",
    ) -> dict[str, Any]:
        """Move a content piece to a stage. Published marks it done.

        Args:
            content: "project:<slug>" from list_projects(kind="content"), or its name.
            stage: idea, outline, draft or published.
            url: where it was published (with "published").
        """
        return _call(writes.set_content_stage, content, stage, url)

    @server.tool(annotations=_WRITE)
    def add_project_note(
        project: str, text: str = "", note_id: int | None = None
    ) -> dict[str, Any]:
        """Add a note to a project or content piece: new text, or an existing
        #note entry by id (it then shows with its current text). Give one.

        Args:
            project: "project:<slug>" or its name.
            text: a new note, in the user's words.
            note_id: an existing #note entry's id (from get_entries).
        """
        return _call(writes.add_project_note, project, text, note_id)

    @server.tool(annotations=_WRITE)
    def commit_plan(
        items: list[str],
        date: str = "today",
        note: str = "",
    ) -> dict[str, Any]:
        """Commit the user's plan for a day, after they've agreed to it.

        Args:
            items: the planned items, in order (1–30, up to 200 characters each).
            date: "today" (default), "tomorrow" or YYYY-MM-DD, up to 60 days ahead.
                Not in the past.
            note: optional context for the plan (e.g. "light day: travelling").

        For today, the items are added to today's agenda, which Telegram /agenda
        shows. For a later day, they're sent as "📋 Due today" that morning.
        Committing again for the same date adds a new plan that replaces the
        earlier one: the result lists the plan ids it replaces. Items already
        added to that day's agenda stay on it.
        """
        return _call(writes.commit_plan, items, day=date, note=note)

    @server.tool(annotations=_WRITE)
    def record_override(
        item: str,
        action: Literal["skipped", "deferred", "replaced", "added", "done_differently"],
        reason: str,
        date: str = "today",
    ) -> dict[str, Any]:
        """Record that the user departed from their committed plan for a day.

        Use it when the user says they skipped, moved or changed something they
        had planned. Their reasons are the signal for better plans later.

        Args:
            item: the plan item, matching its text in the plan (case doesn't
                matter). For action="added", any new item.
            action: skipped, deferred, replaced, added or done_differently.
            reason: why, in the user's words where possible (required).
            date: the plan's day: "today" (default), "yesterday" or YYYY-MM-DD.
                Uses the latest plan committed for that day.

        Doesn't change the agenda. Use set_task_status for that.
        """
        return _call(writes.record_override, item, action, reason, day=date)

    @server.tool(annotations=_WRITE)
    def add_guardrail(
        guardrail_id: str, statement: str, rule: dict[str, Any]
    ) -> dict[str, Any]:
        """Record a guardrail the user has stated. ONLY when the user explicitly
        asks to add this rule; never propose, infer or add one on your own. The
        rules are theirs.

        Args:
            guardrail_id: a short slug, e.g. 'job_search_mornings'.
            statement: the user's own words for the rule, as they said it.
            rule: what code checks, {metric, period, measure, op, threshold}:
                metric: a 'domain/metric' from list_domains
                period: 'day' | 'week' (Sunday–Saturday) | 'month'
                measure: 'days' (days meeting day_condition) | 'sum' | 'mean' |
                    'max' | 'min' | 'latest'
                op: '>=' | '>' | '<=' | '<' | '=='
                threshold: a number
                day_condition: for measure 'days' only, {op, value}; default
                    {">", 0} (any entry / habit done / nonzero reading)
            e.g. "job-search mornings at least 3 a week" with a work/job_search
            metric → {"metric": "work/job_search", "period": "week",
            "measure": "days", "op": ">=", "threshold": 3}.

        If the rule needs a metric that isn't defined, don't approximate it with
        another: tell the user to add it to ops/domains.json first. Read back
        the returned `checks` line so the user can confirm it matches.
        """
        return _call(writes.add_guardrail, guardrail_id, statement, rule)

    @server.tool(annotations=_WRITE)
    def amend_guardrail(
        guardrail_id: str,
        reason: str,
        rule: dict[str, Any] | None = None,
        statement: str | None = None,
        retire: bool = False,
    ) -> dict[str, Any]:
        """Change or retire a guardrail, ONLY at the user's explicit request.
        Every change is kept with its reason, so a deliberate revision is told
        apart from quiet drift; the old versions stay in the history.

        Args:
            guardrail_id: from list_guardrails.
            reason: why the user is changing it, in their words.
            rule: the full new rule (same shape as add_guardrail), if it changes.
            statement: the user's new wording, if it changes.
            retire: true to stop checking it (history is kept). Amending a
                retired guardrail brings it back.
        """
        return _call(
            writes.amend_guardrail,
            guardrail_id,
            reason,
            rule=rule,
            statement=statement,
            retire=retire,
        )


def _habitify_reader():
    key = os.getenv("HABITIFY_API_KEY", "").strip()
    if not key:
        return None
    from habitify import HabitifyClient, HabitifyHabitSync

    # A short per-request timeout; OpsQueries also caps the whole read.
    return HabitifyHabitSync(HabitifyClient(key, timeout=3.0))


def build_http_app(
    queries: OpsQueries,
    public_url: str,
    password_hash: str,
    auth_db: str | Path,
    clock: Callable[[], float] = time.time,
    writes: OpsWrites | None = None,
) -> Starlette:
    """The remote app: /mcp (bearer-protected), OAuth endpoints, /consent, /health.

    Stateless JSON mode: every request stands alone, so a container restart
    never strands a client mid-session. These tools need no server push."""
    public_url = public_url.rstrip("/")
    scheme, _, host = public_url.partition("://")
    local = host.split(":")[0] in ("localhost", "127.0.0.1")
    if not host or "/" in host or (scheme != "https" and not local):
        raise SystemExit(
            f"MCP_PUBLIC_URL={public_url!r} must be https://<hostname> "
            "(set MCP_HOSTNAME in .env; TLS terminates at Caddy)"
        )
    provider = OpsAuthProvider(AuthStore(auth_db), public_url, password_hash, clock)
    return build_server(queries, provider, writes).streamable_http_app(
        stateless_http=True,
        json_response=True,
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=[host],
            allowed_origins=[public_url, "https://claude.ai"],
        ),
    )


def main() -> None:
    # Same .env the bot reads (HABITIFY_API_KEY etc.); real env vars win.
    load_dotenv(ROOT / ".env")
    data_dir = Path(os.getenv("OPS_DATA_DIR", OPS_DIR / "log"))
    db_path = data_dir / "ops.db"
    if not db_path.exists():
        raise SystemExit(f"No database at {db_path} (set OPS_DATA_DIR)")
    location.init(str(data_dir))
    queries = OpsQueries(
        Database(str(db_path), read_only=True), data_dir, habitify=_habitify_reader()
    )
    writes = None
    if os.getenv("MCP_READ_ONLY", "").strip() != "1":
        from agenda import Agenda
        from logs import Logs

        write_logs = Logs(str(data_dir))
        writes = OpsWrites(write_logs, Agenda(write_logs))
    if "--http" not in sys.argv[1:]:
        build_server(queries, writes=writes).run("stdio")
        return

    import uvicorn

    app = build_http_app(
        queries,
        public_url=os.environ.get("MCP_PUBLIC_URL", ""),
        password_hash=os.environ.get("MCP_CONSENT_PASSWORD_HASH", ""),
        auth_db=os.getenv("MCP_AUTH_DB", str(data_dir / "mcp_auth.db")),
        writes=writes,
    )
    # Bound to all interfaces *inside* the container; compose publishes no port,
    # so only Caddy on the internal Docker network can reach it.
    uvicorn.run(
        app,
        host="0.0.0.0",
        port=int(os.getenv("MCP_PORT", "8765")),
        proxy_headers=True,
        forwarded_allow_ips="*",
    )


if __name__ == "__main__":
    main()
