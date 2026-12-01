import json
import re
from datetime import date, timedelta

from logs import Logs

SHABBAT = 5  # Saturday

_ABBR = {0: "mon", 1: "tue", 2: "wed", 3: "thu", 4: "fri", 5: "sat", 6: "sun"}


def format_habits_for_prompt(db) -> str:
    """Render Habitify's local read projection for planner context.

    Habitify owns definitions; the habits table is its synchronized projection plus
    Personal Ops-only metadata. This is generated fresh rather than via a file.
    Currently-paused habits are pulled out of their section and listed separately, so
    the planner knows not to schedule around them without losing track that they exist.
    """
    rows = db.query(
        "SELECT section, name, days, cue, paused_until FROM habits "
        "WHERE tracked = 1 ORDER BY position, id"
    )
    if not rows:
        return ""
    today = date.today()
    # Group by section (first-appearance order) so each header appears once even if a
    # habit's position sorts it apart from its section-mates.
    sections: dict[str, list[str]] = {}
    paused: list[str] = []
    for r in rows:
        pu_raw = r["paused_until"] if "paused_until" in r.keys() else ""
        paused_until = date.fromisoformat(pu_raw) if pu_raw else None
        if paused_until is not None and paused_until >= today:
            paused.append(f"- {r['name']} (paused until {paused_until.isoformat()})")
            continue
        days = [int(d) for d in r["days"].split(",") if d != ""]
        tag = f" [{','.join(_ABBR[d] for d in sorted(days))}]" if days else ""
        cue = f" — cue: {r['cue']}" if r["cue"] else ""
        sections.setdefault(r["section"], []).append(f"- {r['name']}{tag}{cue}")
    out = ["## Habits (definitions synchronized from Habitify)"]
    for section, items in sections.items():
        out.append(f"\n### {section}")
        out.extend(items)
    if paused:
        out.append("\n### Paused (don't schedule around these)")
        out.extend(paused)
    return "\n".join(out)


def _matches(template_name: str, logged: str, aliases: list[str] | None = None) -> bool:
    templates = [template_name, *(aliases or [])]
    l_words = {w for w in re.split(r"\W+", logged.lower()) if len(w) >= 3}
    return any(
        bool({w for w in re.split(r"\W+", template.lower()) if len(w) >= 3} & l_words)
        for template in templates
    )


def _logged_on(logs: Logs, d: date) -> list[str]:
    path = logs._jsonl_path(d)
    if not path.exists():
        return []
    result = []
    for line in path.read_text().splitlines():
        try:
            e = json.loads(line)
            if e.get("tag") == "habit":
                result.append(e["content"].strip().lower())
        except Exception:
            pass
    return result


def load_habit_logs(logs: Logs, days: int = 400) -> dict[str, list[str]]:
    """All habit-log contents per day from SQLite in one query.

    Pass the result as `logged_by_day` to compute_streak / recent_chain /
    missed_last_due_day to batch many habits' lookbacks into a single read instead
    of one file open per day per habit.
    """
    return load_habit_logs_from_db(logs.db, days)


def load_habit_logs_from_db(
    db, days: int = 400, today: date | None = None
) -> dict[str, list[str]]:
    """load_habit_logs against a bare Database — so read-only callers (the MCP
    server) that have no Logs instance share the exact same projection.
    `today` pins the window's end (defaults to date.today())."""
    end = today or date.today()
    start = end - timedelta(days=days)
    by_day: dict[str, list[str]] = {}
    for r in db.entries_for_range(start, end):
        if r["tag"] == "habit":
            by_day.setdefault(r["date"], []).append(r["content"].strip().lower())
    tables = {
        row["name"]
        for row in db.query("SELECT name FROM sqlite_master WHERE type = 'table'")
    }
    if "habitify_completions" in tables:
        for row in db.query(
            "SELECT date, habit FROM habitify_completions "
            "WHERE date >= ? AND date <= ?",
            (start.isoformat(), end.isoformat()),
        ):
            values = by_day.setdefault(row["date"], [])
            habit = row["habit"].strip().lower()
            if habit not in values:
                values.append(habit)
    return by_day


def _logged_for(
    logs: Logs | None, d: date, logged_by_day: dict[str, list[str]] | None
) -> list[str]:
    if logged_by_day is not None:
        return logged_by_day.get(d.isoformat(), [])
    if logs is None:
        raise ValueError("pass either logs or a precomputed logged_by_day")
    return _logged_on(logs, d)


def _is_due(
    d: date,
    due_weekdays: list[int] | None,
    paused: tuple[date, date] | None = None,
) -> bool:
    """A day counts toward a habit only if it's not Shabbat, isn't inside an active
    pause window, and is a scheduled weekday. `paused` is an inclusive (from, until)
    date range — without a lower bound, "paused until next week" would also silently
    exempt every day since the dawn of time, wiping out unrelated history. A paused
    day is treated exactly like Shabbat elsewhere in this module: skipped if not
    done, a bonus if done anyway — so a habit on hold for vacation neither nags nor
    breaks its streak."""
    if d.weekday() == SHABBAT:
        return False
    if paused is not None and paused[0] <= d <= paused[1]:
        return False
    return due_weekdays is None or d.weekday() in due_weekdays


def compute_streak(
    logs: Logs | None,
    habit_name: str,
    lookback: int = 365,
    due_weekdays: list[int] | None = None,
    logged_by_day: dict[str, list[str]] | None = None,
    today: date | None = None,
    paused: tuple[date, date] | None = None,
    aliases: list[str] | None = None,
) -> tuple[int, int]:
    """Return (current_streak, longest_streak).

    `due_weekdays` (0=Mon..6=Sun) lists the scheduled days; None = every non-Shabbat day.
    Non-due days (Shabbat, or unscheduled weekdays) are *bonus*: doing the habit on one
    extends the streak, but skipping it never breaks the streak. A single missed due day
    is forgiven (never miss twice); only two consecutive missed due days break the run.
    `today` pins the reference date (useful for testing; defaults to date.today()).
    """
    if today is None:
        today = date.today()
    current = 0
    longest = 0
    run = 0
    in_current = True
    consecutive_misses = 0

    for i in range(lookback):
        d = today - timedelta(days=i)
        done = any(
            _matches(habit_name, h, aliases)
            for h in _logged_for(logs, d, logged_by_day)
        )
        # Non-due days are *bonus*: quiet ones are transparent, done ones extend the run.
        if not _is_due(d, due_weekdays, paused) and not done:
            continue
        if done:
            run += 1
            consecutive_misses = 0
            if in_current:
                current = run
        else:
            consecutive_misses += 1
            if consecutive_misses >= 2:
                if in_current:
                    in_current = False
                longest = max(longest, run)
                run = 0
                consecutive_misses = 0

    return current, max(longest, run)


def recent_chain(
    logs: Logs,
    habit_name: str,
    due_weekdays: list[int] | None = None,
    n: int = 14,
    lookback: int = 400,
    logged_by_day: dict[str, list[str]] | None = None,
    today: date | None = None,
    paused: tuple[date, date] | None = None,
    aliases: list[str] | None = None,
) -> list[bool]:
    """Done/not-done for the last `n` DUE days, oldest→newest — the 'don't break the
    chain' visual. Off/Shabbat/paused days are skipped so the chain is pure hits and misses."""
    if today is None:
        today = date.today()
    chain: list[bool] = []
    for i in range(lookback):
        if len(chain) >= n:
            break
        d = today - timedelta(days=i)
        if not _is_due(d, due_weekdays, paused):
            continue
        chain.append(
            any(
                _matches(habit_name, h, aliases)
                for h in _logged_for(logs, d, logged_by_day)
            )
        )
    chain.reverse()
    return chain


def struggling_habits(
    logs: Logs,
    window: int = 14,
    threshold: float = 0.5,
    logged_by_day: dict[str, list[str]] | None = None,
    min_due_days: int = 10,
) -> list[dict]:
    """Tracked habits whose completion over the last `window` due days is below
    `threshold` — the 'these need a strategy' set. Reads the habits table directly.

    Meant to catch a habit that's *consistently* missed, not one with a couple of
    off days: under 50% of 14 due days is 8+ misses, and a habit with fewer than
    `min_due_days` due days of history is too new to judge.

    Excludes habits never once done (longest streak 0): those are not-yet-started,
    not failing. Returns worst-first dicts with the stats the strategy call needs.
    """
    if logged_by_day is None:
        logged_by_day = load_habit_logs(logs)
    today = date.today()
    rows = logs.db.query(
        "SELECT name, days, cue, identity, paused_from, paused_until FROM habits "
        "WHERE tracked = 1"
    )
    out = []
    for r in rows:
        due = [int(d) for d in r["days"].split(",") if d != ""] or None
        pf_raw = r["paused_from"] if "paused_from" in r.keys() else ""
        pu_raw = r["paused_until"] if "paused_until" in r.keys() else ""
        if pu_raw and date.fromisoformat(pu_raw) >= today:
            # Currently on hold — a paused habit shouldn't read as "struggling",
            # even while the window still has to reach back past the pause start
            # to find its last `window` due days.
            continue
        paused = (
            (date.fromisoformat(pf_raw), date.fromisoformat(pu_raw))
            if pf_raw and pu_raw
            else None
        )
        first_done = next(
            (
                d
                for d in sorted(logged_by_day)
                if any(_matches(r["name"], h) for h in logged_by_day[d])
            ),
            None,
        )
        if first_done is None:  # never started — not failing, just unbegun
            continue
        # Count due days only from the first completion on: without this bound a
        # habit started 5 days ago (done 5/5) scored 5/14 against 9 days it
        # didn't exist yet. A habit shrunk via rename starts fresh the same way.
        chain = recent_chain(
            logs,
            r["name"],
            due,
            n=window,
            lookback=(today - date.fromisoformat(first_done)).days + 1,
            logged_by_day=logged_by_day,
            paused=paused,
        )
        if len(chain) < min_due_days:
            continue
        rate = sum(chain) / len(chain)
        if rate >= threshold:
            continue
        cur, longest = compute_streak(
            logs,
            r["name"],
            due_weekdays=due,
            logged_by_day=logged_by_day,
            paused=paused,
        )
        if longest == 0:  # never started — not a failing habit, just an unbegun one
            continue
        out.append(
            {
                "name": r["name"],
                "done": sum(chain),
                "of": len(chain),
                "rate": round(rate, 2),
                "current_streak": cur,
                "best_streak": longest,
                "cue": r["cue"] or "",
                "identity": r["identity"] or "",
            }
        )
    out.sort(key=lambda x: x["rate"])
    return out


ANCHOR_SECTION = "Anchors"


def anchor_flow_state(
    logs: Logs,
    window: int = 7,
    chronic_window: int = 3,
    threshold: float = 0.5,
    logged_by_day: dict[str, list[str]] | None = None,
    today: date | None = None,
) -> dict:
    """The deterministic flow-vs-lost read the reflection response gates on.

    Reads the tracked habits in the 'Anchors' section only — the streaks the user
    actually leans on (Anki, Shacharit, Yerushalmi, strength, etc.), not the whole
    habit list. Returns {"mode": "flow"|"lost", "anchor": str|None, "chronic": bool}.

    "lost" fires when the average completion rate across those anchors over the last
    `window` due days drops below `threshold` (the same bar struggling_habits() uses).
    "anchor" names the worst-performing one — the candidate for a single handrail.
    "chronic" is True when that same anchor was missed on every one of its last
    `chronic_window` due days: the depletion-loop signal. A handrail that hasn't moved
    the anchor in that many mornings isn't going to move it on this one either — the
    caller should stop prescribing and reflect the pattern instead.

    No tracked Anchors habits, or none with due-day history yet, reads as "flow" —
    there's nothing to steer.
    """
    if logged_by_day is None:
        logged_by_day = load_habit_logs(logs)
    rows = logs.db.query(
        "SELECT name, days FROM habits WHERE tracked = 1 AND section = ?",
        (ANCHOR_SECTION,),
    )
    stats = []
    for r in rows:
        due = [int(d) for d in r["days"].split(",") if d != ""] or None
        chain = recent_chain(
            logs, r["name"], due, n=window, logged_by_day=logged_by_day, today=today
        )
        if chain:
            stats.append((r["name"], due, sum(chain) / len(chain)))

    if not stats:
        return {"mode": "flow", "anchor": None, "chronic": False}

    avg_rate = sum(rate for _, _, rate in stats) / len(stats)
    if avg_rate >= threshold:
        return {"mode": "flow", "anchor": None, "chronic": False}

    worst_name, worst_due, _ = min(stats, key=lambda s: s[2])
    chronic_chain = recent_chain(
        logs,
        worst_name,
        worst_due,
        n=chronic_window,
        logged_by_day=logged_by_day,
        today=today,
    )
    chronic = len(chronic_chain) == chronic_window and not any(chronic_chain)
    return {"mode": "lost", "anchor": worst_name, "chronic": chronic}


def missed_last_due_day(
    logs: Logs,
    habit_name: str,
    due_weekdays: list[int] | None = None,
    lookback: int = 400,
    logged_by_day: dict[str, list[str]] | None = None,
    today: date | None = None,
    paused: tuple[date, date] | None = None,
    aliases: list[str] | None = None,
) -> bool:
    """True if the most recent prior due day was missed — the 'never miss twice' trigger."""
    if today is None:
        today = date.today()
    for i in range(1, lookback):
        d = today - timedelta(days=i)
        if not _is_due(d, due_weekdays, paused):
            continue
        return not any(
            _matches(habit_name, h, aliases)
            for h in _logged_for(logs, d, logged_by_day)
        )
    return False
