"""
db.py — SQLite database layer for personal_ops.

Replaces JSONL files as the primary read source. JSONL files continue to be
written in parallel for integrity debugging and human readability.

Schema:
  entries          — all log entries (tags: log, insight, habit, food, win, skip, etc.)
  metrics          — metric entries with key/value/unit (mood, energy, weight, steps, etc.)
  reminders        — scheduled reminders (daily, interval, once, weekly)

Agenda items (-agenda.json), reminders (reminders.json), backlog (backlog.json),
and baseline (baseline.json) remain as JSON files for now — they have their own
read/write logic and are small enough that SQLite doesn't add much there yet.
"""

import json
import sqlite3
import threading
from datetime import date

_CREATE_ENTRIES = """
CREATE TABLE IF NOT EXISTS entries (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    ts      TEXT NOT NULL,
    date    TEXT NOT NULL,
    tag     TEXT NOT NULL,
    content TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_entries_date ON entries(date);
CREATE INDEX IF NOT EXISTS idx_entries_tag  ON entries(tag);
"""

_CREATE_METRICS = """
CREATE TABLE IF NOT EXISTS metrics (
    id    INTEGER PRIMARY KEY AUTOINCREMENT,
    ts    TEXT NOT NULL,
    date  TEXT NOT NULL,
    key   TEXT NOT NULL,
    value TEXT NOT NULL,
    unit  TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_metrics_date ON metrics(date);
CREATE INDEX IF NOT EXISTS idx_metrics_key  ON metrics(key);
"""

_CREATE_REMINDERS = """
CREATE TABLE IF NOT EXISTS reminders (
    id               TEXT PRIMARY KEY,
    text             TEXT NOT NULL,
    type             TEXT NOT NULL,
    date             TEXT DEFAULT '',
    time             TEXT DEFAULT '',
    day              INTEGER DEFAULT NULL,
    interval_minutes INTEGER DEFAULT NULL,
    window_start     TEXT DEFAULT '08:00',
    window_end       TEXT DEFAULT '22:00',
    auto_log         INTEGER DEFAULT 0
);
"""


# Append-only correction/confirmation events. Originally classifier-only (a row
# is training data — "this text should be labelled X" — and an audit trail: the
# entry's label at the time of the tap is kept as from_label; the correction
# readers see is in entry_events). Generalized via the `call_site` column so other interpretive
# calls (e.g. agenda-item extraction) can log corrections into the same table
# without polluting the classifier's own retrain loop — every reader of this
# table must filter by call_site (see Database.label_events_after).
_CREATE_LABEL_EVENTS = """
CREATE TABLE IF NOT EXISTS label_events (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    ts           TEXT NOT NULL,
    ref_entry_id INTEGER NOT NULL,
    event_type   TEXT NOT NULL,
    from_label   TEXT NOT NULL,
    to_label     TEXT NOT NULL,
    source       TEXT NOT NULL DEFAULT 'user_tap'
);
CREATE INDEX IF NOT EXISTS idx_label_events_ref ON label_events(ref_entry_id);
"""

# One row per weekly active-learning pass: which label_events it consumed and
# the before/after eval metrics (JSON), so regressions are visible, not silent.
_CREATE_RETRAIN_RUNS = """
CREATE TABLE IF NOT EXISTS retrain_runs (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    ts                TEXT NOT NULL,
    events_through_id INTEGER NOT NULL,
    n_events          INTEGER NOT NULL,
    metrics           TEXT NOT NULL DEFAULT '{}'
);
"""

_CREATE_WEIGHT_CACHE = """
CREATE TABLE IF NOT EXISTS weight_cache (
    basis_date TEXT PRIMARY KEY,
    ts         TEXT NOT NULL,
    figures    TEXT,
    synopsis   TEXT
);
"""

_CREATE_FOOD_SUMMARY = """
CREATE TABLE IF NOT EXISTS food_summary (
    date        TEXT PRIMARY KEY,
    kcal        REAL NOT NULL,
    protein_g   REAL NOT NULL,
    fat_g       REAL NOT NULL,
    carbs_g     REAL NOT NULL,
    entry_count INTEGER NOT NULL DEFAULT 0
);
"""

# Append-only negations against a food entry — "didn't finish the X" / /undofood.
# The original entries row is never deleted or mutated; a negation records a
# fractional retraction (0 < fraction <= 1) as negative deltas, so daily/period
# totals can be computed net of negations while the original stays queryable.
_CREATE_FOOD_NEGATIONS = """
CREATE TABLE IF NOT EXISTS food_negations (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    ts            TEXT NOT NULL,
    ref_entry_id  INTEGER NOT NULL,
    fraction      REAL NOT NULL,
    kcal_delta    REAL NOT NULL,
    protein_delta REAL NOT NULL,
    fat_delta     REAL NOT NULL,
    carbs_delta   REAL NOT NULL,
    note          TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_food_negations_ref ON food_negations(ref_entry_id);
"""


# --- Phase 3: append-only writes (see docs/mcp.md, "Phase 3") ---
# Corrections and retractions of an entry. The entries row is never mutated:
# readers overlay these in id order (Database.effective_entries). `fields` is a
# JSON object of the corrected columns (tag and/or content); empty for a retract.
_CREATE_ENTRY_EVENTS = """
CREATE TABLE IF NOT EXISTS entry_events (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    uid          TEXT NOT NULL UNIQUE,
    ts           TEXT NOT NULL,
    ref_entry_id INTEGER NOT NULL,
    op           TEXT NOT NULL CHECK (op IN ('correct', 'retract')),
    fields       TEXT NOT NULL DEFAULT '{}',
    reason       TEXT NOT NULL,
    source       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_entry_events_ref ON entry_events(ref_entry_id);
"""

# A committed plan for a day. A later plan for the same date supersedes the
# earlier one (latest wins); nothing is edited in place.
_CREATE_PLANS = """
CREATE TABLE IF NOT EXISTS plans (
    id     INTEGER PRIMARY KEY AUTOINCREMENT,
    uid    TEXT NOT NULL UNIQUE,
    ts     TEXT NOT NULL,
    date   TEXT NOT NULL,
    items  TEXT NOT NULL,
    note   TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_plans_date ON plans(date);
"""

# A recorded departure from a plan ("skipped the gym, deferred the deck").
_CREATE_PLAN_OVERRIDES = """
CREATE TABLE IF NOT EXISTS plan_overrides (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    uid     TEXT NOT NULL UNIQUE,
    ts      TEXT NOT NULL,
    plan_id INTEGER NOT NULL,
    item    TEXT NOT NULL,
    action  TEXT NOT NULL,
    reason  TEXT NOT NULL,
    source  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_plan_overrides_plan ON plan_overrides(plan_id);
"""

# Everything that happens to a #task entry ("entry:<id>"): status changes,
# reschedules, and later ops (see ops/tasks.py, which folds them in order).
# `op` names the change and `fields` carries its data as JSON; `status` is only
# set by op='status' rows (the original, and still the default, kind of row).
_CREATE_TASK_EVENTS = """
CREATE TABLE IF NOT EXISTS task_events (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    uid      TEXT NOT NULL UNIQUE,
    ts       TEXT NOT NULL,
    task_ref TEXT NOT NULL,
    status   TEXT NOT NULL,
    note     TEXT NOT NULL DEFAULT '',
    source   TEXT NOT NULL,
    op       TEXT NOT NULL DEFAULT 'status',
    fields   TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_task_events_ref ON task_events(task_ref);
"""

# The user's guardrails (MCP Phase 4): add / amend / retire events, never edited.
# A guardrail's current rule is its latest event with a rule; `statement` is the
# user's own words, `rule` the JSON rule code checks (see ops/guardrails.py).
_CREATE_GUARDRAIL_EVENTS = """
CREATE TABLE IF NOT EXISTS guardrail_events (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    uid          TEXT NOT NULL UNIQUE,
    ts           TEXT NOT NULL,
    guardrail_id TEXT NOT NULL,
    op           TEXT NOT NULL CHECK (op IN ('add', 'amend', 'retire')),
    rule         TEXT,
    statement    TEXT NOT NULL DEFAULT '',
    reason       TEXT NOT NULL DEFAULT '',
    source       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_guardrail_events_gid ON guardrail_events(guardrail_id);
"""

# Projects (tasks plan, commit 5): create / next_action / status events,
# never edited. `fields` is JSON; see ops/projects.py for the fold.
_CREATE_PROJECT_EVENTS = """
CREATE TABLE IF NOT EXISTS project_events (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    uid        TEXT NOT NULL UNIQUE,
    ts         TEXT NOT NULL,
    project_id TEXT NOT NULL,
    op         TEXT NOT NULL,
    fields     TEXT NOT NULL DEFAULT '{}',
    source     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_project_events_pid ON project_events(project_id);
"""

# What every reader sees: entries with their entry_events applied. A retracted
# entry is gone (unless a later correction restored it); a corrected one carries
# the latest corrected tag and content, each field taken from the newest event
# that set it, and `corrected` = 1. Same rule as Database.effective_entries,
# which the MCP server uses on raw rows. The raw `entries` row is never changed.
# Dropped and recreated on every start so a changed definition takes effect.
_CREATE_ENTRIES_EFFECTIVE = """
DROP VIEW IF EXISTS entries_effective;
CREATE VIEW entries_effective AS
SELECT
    e.id, e.ts, e.date,
    COALESCE(
        (SELECT json_extract(v.fields, '$.tag') FROM entry_events v
          WHERE v.ref_entry_id = e.id AND v.op = 'correct'
            AND json_extract(v.fields, '$.tag') IS NOT NULL
          ORDER BY v.id DESC LIMIT 1),
        e.tag) AS tag,
    COALESCE(
        (SELECT json_extract(v.fields, '$.content') FROM entry_events v
          WHERE v.ref_entry_id = e.id AND v.op = 'correct'
            AND json_extract(v.fields, '$.content') IS NOT NULL
          ORDER BY v.id DESC LIMIT 1),
        e.content) AS content,
    e.extra, e.source, e.uid,
    EXISTS (SELECT 1 FROM entry_events v
             WHERE v.ref_entry_id = e.id AND v.op = 'correct') AS corrected
FROM entries e
WHERE COALESCE(
    (SELECT v.op FROM entry_events v WHERE v.ref_entry_id = e.id
      ORDER BY v.id DESC LIMIT 1),
    'correct') = 'correct';
"""

# JSONL tag → (table, columns) for the append-only event tables above. The
# JSONL line is written first (as for entries) and replayed by uid on startup.
EVENT_TABLES: dict[str, tuple[str, tuple[str, ...]]] = {
    "entry_event": (
        "entry_events",
        ("uid", "ts", "ref_entry_id", "op", "fields", "reason", "source"),
    ),
    "plan": ("plans", ("uid", "ts", "date", "items", "note", "source")),
    "plan_override": (
        "plan_overrides",
        ("uid", "ts", "plan_id", "item", "action", "reason", "source"),
    ),
    "task_event": (
        "task_events",
        ("uid", "ts", "task_ref", "status", "note", "source", "op", "fields"),
    ),
    "guardrail_event": (
        "guardrail_events",
        ("uid", "ts", "guardrail_id", "op", "rule", "statement", "reason", "source"),
    ),
    "project_event": (
        "project_events",
        ("uid", "ts", "project_id", "op", "fields", "source"),
    ),
}

# Columns added to an event table after JSONL lines were already written: a
# line without them replays with these values.
EVENT_DEFAULTS: dict[str, dict[str, str]] = {
    "task_event": {"op": "status", "fields": "{}"},
}


def metric_value_key(value) -> str:
    """Normalize a metric value for duplicate checks: numbers compare as numbers
    ("14241" == "14241.0" == 14241), anything else as its text."""
    try:
        return repr(float(value))
    except (TypeError, ValueError):
        return str(value)


class Database:
    def __init__(self, db_path: str, read_only: bool = False):
        """`read_only=True` opens the file with SQLite's `mode=ro` and skips schema
        creation/migrations — for readers in another process (the MCP server) that
        must never write. Read-only is enforced at the connection, not the file
        system: a WAL reader still needs write access to the `-shm` file, so the
        DB directory itself must stay writable (don't mount it `:ro` in Docker)."""
        self.path = db_path
        self.read_only = read_only
        self._local = threading.local()
        if not read_only:
            self._init()

    def _conn(self) -> sqlite3.Connection:
        if not hasattr(self._local, "conn") or self._local.conn is None:
            if self.read_only:
                # Any INSERT/UPDATE/DELETE/DDL on this connection raises
                # sqlite3.OperationalError("attempt to write a readonly database").
                conn = sqlite3.connect(
                    f"file:{self.path}?mode=ro",
                    uri=True,
                    check_same_thread=False,
                    timeout=30.0,
                )
                conn.row_factory = sqlite3.Row
                conn.execute("PRAGMA busy_timeout=30000")
                self._local.conn = conn
                return conn
            # WAL + a generous busy timeout so concurrent writers (bot handlers,
            # scheduled jobs, incoming metrics) wait for the lock instead of
            # failing with "database is locked" and silently dropping the write.
            conn = sqlite3.connect(self.path, check_same_thread=False, timeout=30.0)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=30000")
            conn.execute("PRAGMA synchronous=NORMAL")
            self._local.conn = conn
        return self._local.conn

    def _init(self):
        conn = self._conn()
        conn.executescript(_CREATE_ENTRIES)
        conn.executescript(_CREATE_METRICS)
        conn.executescript(_CREATE_REMINDERS)
        conn.executescript(_CREATE_LABEL_EVENTS)
        conn.executescript(_CREATE_RETRAIN_RUNS)
        conn.executescript(_CREATE_WEIGHT_CACHE)
        conn.executescript(_CREATE_FOOD_SUMMARY)
        conn.executescript(_CREATE_FOOD_NEGATIONS)
        conn.executescript(_CREATE_ENTRY_EVENTS)
        conn.executescript(_CREATE_PLANS)
        conn.executescript(_CREATE_PLAN_OVERRIDES)
        conn.executescript(_CREATE_TASK_EVENTS)
        conn.executescript(_CREATE_GUARDRAIL_EVENTS)
        conn.executescript(_CREATE_PROJECT_EVENTS)
        # Migration: entries.extra — optional JSON riding on the same row as the
        # entry it describes (e.g. a voice note's affect_features). ALTER has no
        # IF NOT EXISTS, so guard with the live column list.
        cols = {r[1] for r in conn.execute("PRAGMA table_info(entries)")}
        if "extra" not in cols:
            conn.execute(
                "ALTER TABLE entries ADD COLUMN extra TEXT NOT NULL DEFAULT ''"
            )
        # Migration: entries.source (who wrote it — 'telegram' for every row that
        # predates the column) and entries.uid (a stable id written to JSONL too,
        # so replay dedups new rows by uid instead of the lossy (ts, tag)).
        if "source" not in cols:
            conn.execute(
                "ALTER TABLE entries ADD COLUMN source TEXT NOT NULL DEFAULT 'telegram'"
            )
        if "uid" not in cols:
            conn.execute("ALTER TABLE entries ADD COLUMN uid TEXT")
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_entries_uid ON entries(uid) "
            "WHERE uid IS NOT NULL"
        )
        # Migration: label_events.call_site — generalizes the table beyond the
        # classifier (see _CREATE_LABEL_EVENTS). Existing rows are all classifier
        # events, hence the default.
        # Migration: metrics.source — which device a reading came from (e.g.
        # "iphone", "mi_fitness"). Two devices count the same steps, so their
        # readings are kept apart and a day takes the larger total, never the sum.
        cols = {r[1] for r in conn.execute("PRAGMA table_info(metrics)")}
        if "source" not in cols:
            conn.execute(
                "ALTER TABLE metrics ADD COLUMN source TEXT NOT NULL DEFAULT ''"
            )
        # Migration: task_events.op / .fields — the general task event shape
        # (ops/tasks.py). Rows from before it are status changes.
        cols = {r[1] for r in conn.execute("PRAGMA table_info(task_events)")}
        if "op" not in cols:
            conn.execute(
                "ALTER TABLE task_events ADD COLUMN op TEXT NOT NULL DEFAULT 'status'"
            )
        if "fields" not in cols:
            conn.execute(
                "ALTER TABLE task_events ADD COLUMN fields TEXT NOT NULL DEFAULT '{}'"
            )
        cols = {r[1] for r in conn.execute("PRAGMA table_info(label_events)")}
        if "call_site" not in cols:
            conn.execute(
                "ALTER TABLE label_events ADD COLUMN call_site TEXT NOT NULL "
                "DEFAULT 'classifier'"
            )
        conn.commit()
        # After the column migrations: the view selects extra/source/uid.
        conn.executescript(_CREATE_ENTRIES_EFFECTIVE)

    # --- Weight cache ---
    # Both the computed figures and the LLM synopsis are cached keyed on the latest
    # weigh-in date they were derived from: reused until a new weight is logged, then
    # recomputed. So nothing is recalculated on repeat /weight calls or digest runs, and
    # the cache invalidates itself the moment the underlying data changes.

    def max_weight_date(self) -> str | None:
        """The most recent date with a weight reading (cheap, index-backed)."""
        rows = self.query("SELECT MAX(date) AS d FROM metrics WHERE key = 'weight'")
        return rows[0]["d"] if rows and rows[0]["d"] else None

    def weight_cache_get(self, basis_date: str) -> sqlite3.Row | None:
        rows = self.query(
            "SELECT figures, synopsis FROM weight_cache WHERE basis_date = ?",
            (basis_date,),
        )
        return rows[0] if rows else None

    def cache_weight_figures(self, basis_date: str, ts: str, figures: str) -> None:
        self.execute(
            "INSERT INTO weight_cache (basis_date, ts, figures) VALUES (?, ?, ?) "
            "ON CONFLICT(basis_date) DO UPDATE SET ts = excluded.ts, figures = excluded.figures",
            (basis_date, ts, figures),
        )

    def cache_weight_synopsis(self, basis_date: str, ts: str, synopsis: str) -> None:
        self.execute(
            "INSERT INTO weight_cache (basis_date, ts, synopsis) VALUES (?, ?, ?) "
            "ON CONFLICT(basis_date) DO UPDATE SET ts = excluded.ts, synopsis = excluded.synopsis",
            (basis_date, ts, synopsis),
        )

    def latest_weight_synopsis(self) -> str | None:
        rows = self.query(
            "SELECT synopsis FROM weight_cache WHERE synopsis IS NOT NULL "
            "ORDER BY basis_date DESC LIMIT 1"
        )
        return rows[0]["synopsis"] if rows else None

    # --- Food summary ---
    # One row per day: end-of-day macro totals derived from food entries. Written
    # by the daily digest job so the data persists independently of the raw entries.

    def upsert_food_summary(
        self,
        date_str: str,
        kcal: float,
        protein_g: float,
        fat_g: float,
        carbs_g: float,
        entry_count: int,
    ) -> None:
        self.execute(
            """INSERT INTO food_summary (date, kcal, protein_g, fat_g, carbs_g, entry_count)
               VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT(date) DO UPDATE SET
                   kcal        = excluded.kcal,
                   protein_g   = excluded.protein_g,
                   fat_g       = excluded.fat_g,
                   carbs_g     = excluded.carbs_g,
                   entry_count = excluded.entry_count""",
            (date_str, kcal, protein_g, fat_g, carbs_g, entry_count),
        )

    def food_summary_for_range(self, start: date, end: date) -> list[sqlite3.Row]:
        return self.query(
            "SELECT * FROM food_summary WHERE date >= ? AND date <= ? ORDER BY date",
            (start.isoformat(), end.isoformat()),
        )

    # --- Food negations (append-only retractions) ---

    def insert_food_negation(
        self,
        ts: str,
        ref_entry_id: int,
        fraction: float,
        kcal_delta: float,
        protein_delta: float,
        fat_delta: float,
        carbs_delta: float,
        note: str = "",
    ) -> int:
        cur = self._conn().execute(
            """INSERT INTO food_negations
                   (ts, ref_entry_id, fraction, kcal_delta, protein_delta, fat_delta, carbs_delta, note)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                ts,
                ref_entry_id,
                fraction,
                kcal_delta,
                protein_delta,
                fat_delta,
                carbs_delta,
                note,
            ),
        )
        self._conn().commit()
        assert (
            cur.lastrowid is not None
        )  # guaranteed after an INSERT on an autoincrement table
        return cur.lastrowid

    def food_negations_for_entry_ids(self, entry_ids: list[int]) -> list[sqlite3.Row]:
        if not entry_ids:
            return []
        placeholders = ",".join("?" * len(entry_ids))
        return self.query(
            f"SELECT * FROM food_negations WHERE ref_entry_id IN ({placeholders})",
            tuple(entry_ids),
        )

    # --- Plugin-owned schema ---
    # Core doesn't know what plugins exist, so it can't own their tables. A plugin
    # creates and manages its own table(s) through this generic surface; the table
    # is guaranteed present exactly when its plugin is active.

    def ensure_schema(self, ddl: str) -> None:
        """Create a plugin's table(s) idempotently (`CREATE TABLE IF NOT EXISTS …`)."""
        conn = self._conn()
        conn.executescript(ddl)
        conn.commit()

    def execute(self, sql: str, params: tuple = ()) -> None:
        """Run a write (INSERT/UPDATE/DELETE) and commit."""
        conn = self._conn()
        conn.execute(sql, params)
        conn.commit()

    def query(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        """Run a read and return all rows."""
        return self._conn().execute(sql, params).fetchall()

    @property
    def _entries(self) -> str:
        """The relation entry readers select from: the `entries_effective` view
        (corrections applied, retractions hidden). Falls back to raw `entries`
        only for a read-only reader opened on a database that predates the view
        — a read-only connection can't create it."""
        if getattr(self, "_entries_src", None) is None:
            has_view = self.query(
                "SELECT 1 FROM sqlite_master WHERE type = 'view' "
                "AND name = 'entries_effective'"
            )
            if not has_view:
                return "entries"  # not cached: the bot may create it any moment
            self._entries_src = "entries_effective"
        return self._entries_src

    def insert_entry(
        self,
        ts: str,
        date_str: str,
        tag: str,
        content: str,
        extra_json: str = "",
        *,
        source: str = "telegram",
        uid: str | None = None,
    ) -> int:
        cur = self._conn().execute(
            "INSERT INTO entries (ts, date, tag, content, extra, source, uid) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (ts, date_str, tag, content, extra_json, source, uid),
        )
        self._conn().commit()
        assert (
            cur.lastrowid is not None
        )  # guaranteed after an INSERT on an autoincrement table
        return cur.lastrowid

    def entry_by_id(self, entry_id: int) -> sqlite3.Row | None:
        """The entry as readers see it (corrections applied). None if it doesn't
        exist or was retracted."""
        rows = self.query(f"SELECT * FROM {self._entries} WHERE id = ?", (entry_id,))
        return rows[0] if rows else None

    def raw_entry_by_id(self, entry_id: int) -> sqlite3.Row | None:
        """The entry exactly as first written, ignoring entry_events — for code
        that must see retracted entries too (e.g. restoring one)."""
        rows = self.query("SELECT * FROM entries WHERE id = ?", (entry_id,))
        return rows[0] if rows else None

    def latest_entry(self, exclude_tags: tuple[str, ...] = ()) -> sqlite3.Row | None:
        """The most recent entry, skipping the given tags — used by /fix to find
        the last message that actually went through classification."""
        placeholders = ",".join("?" * len(exclude_tags))
        where = f"WHERE tag NOT IN ({placeholders})" if exclude_tags else ""
        rows = self.query(
            f"SELECT * FROM {self._entries} {where} ORDER BY id DESC LIMIT 1",
            exclude_tags,
        )
        return rows[0] if rows else None

    # --- Label events (append-only classifier corrections/confirmations) ---

    def insert_label_event(
        self,
        ts: str,
        ref_entry_id: int,
        event_type: str,
        from_label: str,
        to_label: str,
        source: str = "user_tap",
        call_site: str = "classifier",
    ) -> int:
        cur = self._conn().execute(
            "INSERT INTO label_events "
            "(ts, ref_entry_id, event_type, from_label, to_label, source, call_site) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (ts, ref_entry_id, event_type, from_label, to_label, source, call_site),
        )
        self._conn().commit()
        assert (
            cur.lastrowid is not None
        )  # guaranteed after an INSERT on an autoincrement table
        return cur.lastrowid

    def label_events_after(
        self, after_id: int, call_site: str = "classifier"
    ) -> list[sqlite3.Row]:
        """Label events newer than `after_id` for one `call_site`, oldest first —
        the retrain loop's feed. Filtered by call_site so events from other
        interpretive calls (e.g. agenda-item extraction) never leak into the
        classifier's own accuracy accounting."""
        return self.query(
            "SELECT * FROM label_events WHERE id > ? AND call_site = ? ORDER BY id",
            (after_id, call_site),
        )

    # --- Retrain runs (weekly active-learning bookkeeping) ---

    def last_retrain_event_id(self) -> int:
        """The last label_events id a retrain run consumed (0 if never run)."""
        rows = self.query("SELECT MAX(events_through_id) AS m FROM retrain_runs")
        return rows[0]["m"] or 0

    def record_retrain_run(
        self, ts: str, events_through_id: int, n_events: int, metrics_json: str
    ) -> None:
        self.execute(
            "INSERT INTO retrain_runs (ts, events_through_id, n_events, metrics) "
            "VALUES (?, ?, ?, ?)",
            (ts, events_through_id, n_events, metrics_json),
        )

    def entries_by_tag(self, tag: str) -> list[sqlite3.Row]:
        """All entries with a given tag, chronological — for reviewing evolution over time."""
        return (
            self._conn()
            .execute(
                f"SELECT * FROM {self._entries} WHERE tag = ? ORDER BY ts",
                (tag,),
            )
            .fetchall()
        )

    def insert_metric(
        self,
        ts: str,
        date_str: str,
        key: str,
        value: str,
        unit: str = "",
        source: str = "",
    ):
        self._conn().execute(
            "INSERT INTO metrics (ts, date, key, value, unit, source) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (ts, date_str, key, value, unit, source),
        )
        self._conn().commit()

    def metric_exists(self, ts: str, key: str, value: float, source: str = "") -> bool:
        """Whether this exact reading (time, key, device, value) was already ingested.

        The value is part of the identity: the steps Shortcut sends a fixed
        end-of-day timestamp, so a later run that day carries the same ts with
        a higher running total. Treating that as a duplicate froze the day at
        whatever the first run saw (2026-12-03: stored 12,552, actual 14,241).
        """
        return (
            self._conn()
            .execute(
                "SELECT 1 FROM metrics WHERE ts = ? AND key = ? AND source = ? "
                "AND CAST(value AS REAL) = ? LIMIT 1",
                (ts, key, source, value),
            )
            .fetchone()
            is not None
        )

    def entries_for_date(self, d: date) -> list[sqlite3.Row]:
        return (
            self._conn()
            .execute(
                f"SELECT * FROM {self._entries} WHERE date = ? ORDER BY ts",
                (d.isoformat(),),
            )
            .fetchall()
        )

    def entries_for_range(self, start: date, end: date) -> list[sqlite3.Row]:
        return (
            self._conn()
            .execute(
                f"SELECT * FROM {self._entries} WHERE date >= ? AND date <= ? ORDER BY date, ts",
                (start.isoformat(), end.isoformat()),
            )
            .fetchall()
        )

    def metrics_for_range(self, start: date, end: date) -> list[sqlite3.Row]:
        return (
            self._conn()
            .execute(
                "SELECT * FROM metrics WHERE date >= ? AND date <= ? ORDER BY date, ts",
                (start.isoformat(), end.isoformat()),
            )
            .fetchall()
        )

    def metrics_max_per_day(
        self, start: date, end: date, key: str
    ) -> list[sqlite3.Row]:
        """Return the highest numeric value per day for a given metric key.

        Used for step counts where multiple readings per day exist and the
        highest value is the most complete (end-of-day total wins).
        """
        return (
            self._conn()
            .execute(
                """
            SELECT date, key, CAST(MAX(CAST(value AS REAL)) AS INTEGER) as value, unit
            FROM metrics
            WHERE date >= ? AND date <= ? AND key = ?
            GROUP BY date
            ORDER BY date
            """,
                (start.isoformat(), end.isoformat(), key),
            )
            .fetchall()
        )

    def existing_metric_keys(self) -> set[tuple[str, str, str, str]]:
        """Set of (ts, key, source, value) already in metrics — dedups JSONL recovery.

        Values are normalized with `metric_value_key` so "14241" and "14241.0"
        match. See `metric_exists` for why the value is part of the identity.
        """
        return {
            (r["ts"], r["key"], r["source"], metric_value_key(r["value"]))
            for r in self._conn().execute("SELECT ts, key, source, value FROM metrics")
        }

    def entry_by_uid(self, uid: str) -> sqlite3.Row | None:
        rows = self.query("SELECT * FROM entries WHERE uid = ?", (uid,))
        return rows[0] if rows else None

    def existing_entry_uids(self) -> set[str]:
        return {
            r["uid"]
            for r in self._conn().execute(
                "SELECT uid FROM entries WHERE uid IS NOT NULL"
            )
        }

    # --- Append-only event tables (entry_events, plans, plan_overrides, task_events) ---

    def insert_event(self, kind: str, record: dict) -> int:
        """Insert one event row. `kind` is an EVENT_TABLES key; `record` must
        carry every column listed there. Returns the row id."""
        table, cols = EVENT_TABLES[kind]
        record = EVENT_DEFAULTS.get(kind, {}) | record
        cur = self._conn().execute(
            f"INSERT INTO {table} ({', '.join(cols)}) "
            f"VALUES ({', '.join('?' * len(cols))})",
            tuple(record[c] for c in cols),
        )
        self._conn().commit()
        assert cur.lastrowid is not None  # INSERT on an autoincrement table
        return cur.lastrowid

    def event_by_uid(self, kind: str, uid: str) -> sqlite3.Row | None:
        table, _ = EVENT_TABLES[kind]
        rows = self.query(f"SELECT * FROM {table} WHERE uid = ?", (uid,))
        return rows[0] if rows else None

    def existing_event_uids(self, kind: str) -> set[str]:
        table, _ = EVENT_TABLES[kind]
        return {r["uid"] for r in self._conn().execute(f"SELECT uid FROM {table}")}

    def _has_table(self, name: str) -> bool:
        return bool(
            self.query(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
                (name,),
            )
        )

    def effective_entries(self, rows: list) -> list[dict]:
        """Overlay entry_events on raw entries rows: retracted entries are
        dropped, corrected ones carry the corrected tag/content (latest event
        wins) plus `corrected: True`. Order is preserved. Safe on a database
        that predates entry_events (a read-only reader can't migrate it)."""
        out = [dict(r) for r in rows]
        if not out or not self._has_table("entry_events"):
            return out
        ids = [r["id"] for r in out]
        events: dict[int, list] = {}
        for chunk_start in range(0, len(ids), 500):
            chunk = ids[chunk_start : chunk_start + 500]
            for ev in self.query(
                "SELECT ref_entry_id, op, fields FROM entry_events "
                f"WHERE ref_entry_id IN ({','.join('?' * len(chunk))}) ORDER BY id",
                tuple(chunk),
            ):
                events.setdefault(ev["ref_entry_id"], []).append(ev)
        result = []
        for row in out:
            retracted = False
            for ev in events.get(row["id"], []):
                if ev["op"] == "retract":
                    retracted = True
                    continue
                retracted = False  # a later correction un-retracts
                fields = json.loads(ev["fields"] or "{}")
                for key in ("tag", "content"):
                    if key in fields:
                        row[key] = fields[key]
                row["corrected"] = True
            if not retracted:
                result.append(row)
        return result

    def existing_entry_keys(self) -> set[tuple[str, str]]:
        """Set of (ts, tag) already in entries — used to dedup JSONL recovery."""
        return {
            (r["ts"], r["tag"])
            for r in self._conn().execute("SELECT ts, tag FROM entries")
        }

    # --- Reminders ---

    def get_reminders(self) -> list[sqlite3.Row]:
        return self._conn().execute("SELECT * FROM reminders ORDER BY rowid").fetchall()

    def add_reminder(self, r: dict) -> str:
        self._conn().execute(
            """INSERT OR REPLACE INTO reminders
               (id, text, type, date, time, day, interval_minutes, window_start, window_end, auto_log)
               VALUES (:id, :text, :type, :date, :time, :day, :interval_minutes, :window_start, :window_end, :auto_log)""",
            {
                "id": r["id"],
                "text": r["text"],
                "type": r["type"],
                "date": r.get("date", ""),
                "time": r.get("time", ""),
                "day": r.get("day"),
                "interval_minutes": r.get("interval_minutes"),
                "window_start": r.get("window_start", "08:00"),
                "window_end": r.get("window_end", "22:00"),
                "auto_log": int(r.get("auto_log", False)),
            },
        )
        self._conn().commit()
        return r["id"]

    def remove_reminder(self, reminder_id: str):
        self._conn().execute("DELETE FROM reminders WHERE id = ?", (reminder_id,))
        self._conn().commit()

    def save_reminders(self, reminders: list[dict]):
        """Replace all reminders atomically — used by due_now after firing once-reminders."""
        conn = self._conn()
        conn.execute("DELETE FROM reminders")
        for r in reminders:
            conn.execute(
                """INSERT INTO reminders
                   (id, text, type, date, time, day, interval_minutes, window_start, window_end, auto_log)
                   VALUES (:id, :text, :type, :date, :time, :day, :interval_minutes, :window_start, :window_end, :auto_log)""",
                {
                    "id": r["id"],
                    "text": r["text"],
                    "type": r["type"],
                    "date": r.get("date", ""),
                    "time": r.get("time", ""),
                    "day": r.get("day"),
                    "interval_minutes": r.get("interval_minutes"),
                    "window_start": r.get("window_start", "08:00"),
                    "window_end": r.get("window_end", "22:00"),
                    "auto_log": int(r.get("auto_log", False)),
                },
            )
        conn.commit()

    def earliest_entry_date(self) -> date | None:
        row = (
            self._conn()
            .execute(f"SELECT MIN(date) as d FROM {self._entries}")
            .fetchone()
        )
        return date.fromisoformat(row["d"]) if row and row["d"] else None

    def earliest_entry_date_with_tag(self, tag: str) -> date | None:
        row = (
            self._conn()
            .execute(
                f"SELECT MIN(date) as d FROM {self._entries} WHERE tag = ?", (tag,)
            )
            .fetchone()
        )
        return date.fromisoformat(row["d"]) if row and row["d"] else None
