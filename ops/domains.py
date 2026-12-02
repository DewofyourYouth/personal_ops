"""domains.py — the user's own domains and their daily series (MCP Phase 4).

A domain is an area of life the user chose to track (health, religious, Arabic,
work…). Each has 1–3 metrics, and each metric says exactly where its numbers
come from. The definitions live in `ops/domains.json`, written by the user;
nothing here invents or infers one. Three kinds of source, all deterministic:

- `{"metric": "<key>", "aggregation": "latest|max|min|mean|sum"}` — a reading in
  the metrics table (weight, steps, mood…), collapsed to one value per day.
  Days without a reading are omitted.
- `{"tag": "<tag>", "contains": "<optional text>"}` — how many entries with that
  tag (corrections applied) were logged each day. Days without one count 0.
- `{"habit": "<Habitify habit name>"}` — 1 on days the habit was done, else 0,
  from the same local habit log get_state uses (Telegram habit entries plus the
  synced Habitify completions), matched with the habit's aliases.

No MCP, Telegram or LLM imports: OpsQueries (reads) and OpsWrites (guardrail
validation) both use it.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from statistics import fmean
from typing import Any, Literal

from habit_tracker import _matches, load_habit_logs_from_db

DOMAINS_FILE = Path(__file__).parent / "domains.json"

Aggregation = Literal["latest", "max", "min", "mean", "sum"]
AGGREGATIONS: tuple[str, ...] = ("latest", "max", "min", "mean", "sum")
SourceKind = Literal["metric", "tag", "habit"]

MAX_METRICS_PER_DOMAIN = 3
_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,39}$")

# Default units for metric keys that were historically logged with an empty unit.
DEFAULT_UNITS = {"weight": "kg", "steps": "steps", "sleep": "h"}


class DomainConfigError(ValueError):
    """domains.json is malformed. The message names the domain/metric and the
    field, so the user can fix the file."""


@dataclass(frozen=True)
class MetricDef:
    domain: str
    name: str
    description: str
    unit: str
    kind: SourceKind
    key: str  # metrics.key, the tag, or the habit name
    aggregation: Aggregation = "latest"  # metric kind only
    contains: str = ""  # tag kind only: case-insensitive substring filter
    better: Literal["up", "down", ""] = ""  # optional: which direction is good
    # Optional: a change smaller than this (in the metric's unit) is "flat".
    flat_within: float | None = None

    @property
    def ref(self) -> str:
        return f"{self.domain}/{self.name}"

    def source_text(self) -> str:
        match self.kind:
            case "metric":
                return f"metrics table, key={self.key!r}, {self.aggregation} per day"
            case "tag":
                text = f" containing {self.contains!r}" if self.contains else ""
                return f"count of #{self.key} entries{text} per day"
            case "habit":
                return f"habit {self.key!r} done that day (1) or not (0)"

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "metric": self.name,
            "description": self.description,
            "unit": self.unit,
            "source": self.source_text(),
        }
        if self.better:
            out["better"] = self.better
        if self.flat_within is not None:
            out["flat_within"] = self.flat_within
        return out


@dataclass(frozen=True)
class Domain:
    name: str
    description: str
    metrics: tuple[MetricDef, ...]

    def metric(self, name: str) -> MetricDef | None:
        return next((m for m in self.metrics if m.name == name), None)


def _metric_def(domain: str, raw: Any) -> MetricDef:
    where = f"domain {domain!r}"
    if not isinstance(raw, dict):
        raise DomainConfigError(f"{where}: each metric must be an object.")
    name = raw.get("name", "")
    if not isinstance(name, str) or not _NAME_RE.match(name):
        raise DomainConfigError(
            f"{where}: metric name {name!r} must be lowercase letters, digits or _."
        )
    where = f"{domain}/{name}"
    source = raw.get("source")
    if not isinstance(source, dict):
        raise DomainConfigError(f"{where}: 'source' must be an object.")
    kinds = [k for k in ("metric", "tag", "habit") if k in source]
    if len(kinds) != 1:
        raise DomainConfigError(
            f"{where}: source needs exactly one of 'metric', 'tag' or 'habit'."
        )
    kind: SourceKind = kinds[0]  # type: ignore[assignment]
    key = source[kind]
    if not isinstance(key, str) or not key.strip():
        raise DomainConfigError(f"{where}: source.{kind} must be a non-empty string.")
    aggregation = source.get("aggregation", "latest")
    if kind == "metric" and aggregation not in AGGREGATIONS:
        raise DomainConfigError(
            f"{where}: aggregation must be one of {', '.join(AGGREGATIONS)}."
        )
    better = raw.get("better", "")
    if better not in ("up", "down", ""):
        raise DomainConfigError(f"{where}: better must be 'up', 'down' or omitted.")
    flat_within = raw.get("flat_within")
    if flat_within is not None and (
        isinstance(flat_within, bool)
        or not isinstance(flat_within, (int, float))
        or flat_within < 0
    ):
        raise DomainConfigError(f"{where}: flat_within must be a number ≥ 0.")
    unit = raw.get("unit")
    if unit is None:
        unit = {"tag": "entries", "habit": "done"}.get(kind) or DEFAULT_UNITS.get(
            key, ""
        )
    return MetricDef(
        domain=domain,
        name=name,
        description=str(raw.get("description", "")),
        unit=str(unit),
        kind=kind,
        key=key.strip().lstrip("#") if kind == "tag" else key.strip(),
        aggregation=aggregation if kind == "metric" else "sum",
        contains=str(source.get("contains", "")) if kind == "tag" else "",
        better=better,
        flat_within=float(flat_within) if flat_within is not None else None,
    )


def parse_domains(data: Any) -> dict[str, Domain]:
    """Validate the parsed JSON of domains.json. Raises DomainConfigError."""
    if not isinstance(data, dict) or not isinstance(data.get("domains"), list):
        raise DomainConfigError('domains.json must be {"domains": [ ... ]}.')
    out: dict[str, Domain] = {}
    for raw in data["domains"]:
        name = raw.get("name", "") if isinstance(raw, dict) else ""
        if not isinstance(name, str) or not _NAME_RE.match(name):
            raise DomainConfigError(
                f"domain name {name!r} must be lowercase letters, digits or _."
            )
        if name in out:
            raise DomainConfigError(f"domain {name!r} is defined twice.")
        metrics = raw.get("metrics")
        if not isinstance(metrics, list) or not (
            1 <= len(metrics) <= MAX_METRICS_PER_DOMAIN
        ):
            raise DomainConfigError(
                f"domain {name!r} needs 1–{MAX_METRICS_PER_DOMAIN} metrics."
            )
        defs = tuple(_metric_def(name, m) for m in metrics)
        if len({m.name for m in defs}) != len(defs):
            raise DomainConfigError(f"domain {name!r} has two metrics with one name.")
        out[name] = Domain(name, str(raw.get("description", "")), defs)
    return out


def load_domains(path: str | Path | None = None) -> dict[str, Domain]:
    """Read and validate domains.json (OPS_DOMAINS_FILE overrides the path)."""
    p = Path(path or os.getenv("OPS_DOMAINS_FILE") or DOMAINS_FILE)
    try:
        data = json.loads(p.read_text())
    except FileNotFoundError:
        raise DomainConfigError(f"No domains file at {p}.") from None
    except json.JSONDecodeError as exc:
        raise DomainConfigError(f"{p} is not valid JSON: {exc}") from None
    return parse_domains(data)


# --- Daily series ---


def _to_number(value: Any) -> float | None:
    try:
        n = float(value)
    except (TypeError, ValueError):
        return None
    return n if n == n else None  # drop NaN


def aggregate(values: list[float], how: Aggregation) -> float:
    match how:
        case "latest":
            return values[-1]
        case "max":
            return max(values)
        case "min":
            return min(values)
        case "mean":
            return fmean(values)
        case "sum":
            return sum(values)


def _days(start: date, end: date) -> list[date]:
    return [start + timedelta(days=i) for i in range((end - start).days + 1)]


@dataclass
class Series:
    """One value per day, oldest first. `values` maps ISO date → value; for
    metric sources, days without a reading are absent (not zero)."""

    metric: MetricDef
    values: dict[str, float]
    zero_filled: bool
    notes: dict[str, Any]


def daily_series(
    db,
    m: MetricDef,
    start: date,
    end: date,
    exclude: set[date] = frozenset(),  # type: ignore[assignment]
    aggregation: Aggregation | None = None,
) -> Series:
    """The per-day series for one metric over [start, end], skipping `exclude`."""
    kept_days = [d for d in _days(start, end) if d not in exclude]
    kept = {d.isoformat() for d in kept_days}
    match m.kind:
        case "metric":
            how: Aggregation = aggregation or m.aggregation
            rows = db.query(
                "SELECT date, value FROM metrics WHERE key = ? AND date >= ? "
                "AND date <= ? ORDER BY date, ts",
                (m.key, start.isoformat(), end.isoformat()),
            )
            by_day: dict[str, list[float]] = {}
            skipped = 0
            for r in rows:
                if r["date"] not in kept:
                    continue
                n = _to_number(r["value"])
                if n is None:
                    skipped += 1
                    continue
                by_day.setdefault(r["date"], []).append(n)
            values = {d: round(aggregate(v, how), 2) for d, v in by_day.items()}
            notes = {
                "aggregation_within_day": how,
                "readings_used": sum(len(v) for v in by_day.values()),
                "readings_skipped_unparseable": skipped,
            }
            return Series(m, values, False, notes)
        case "tag":
            counts = dict.fromkeys(sorted(kept), 0.0)
            needle = m.contains.lower()
            for r in db.entries_for_range(start, end):
                if r["date"] in counts and r["tag"] == m.key:
                    if not needle or needle in r["content"].lower():
                        counts[r["date"]] += 1
            return Series(m, counts, True, {"entries": "corrections applied"})
        case "habit":
            aliases = _habit_aliases(db, m.key)
            logged = load_habit_logs_from_db(db, days=(end - start).days, today=end)
            done = {
                d: float(any(_matches(m.key, x, aliases) for x in logged.get(d, [])))
                for d in sorted(kept)
            }
            return Series(
                m,
                done,
                True,
                {
                    "habit_source": "local habit log (Telegram + synced Habitify)",
                    "aliases": aliases,
                },
            )


def _habit_aliases(db, name: str) -> list[str]:
    tables = {
        r["name"] for r in db.query("SELECT name FROM sqlite_master WHERE type='table'")
    }
    if "habits" not in tables or "habit_aliases" not in tables:
        return []
    return [
        r["alias"]
        for r in db.query(
            "SELECT a.alias FROM habit_aliases a JOIN habits h ON h.id = a.habit_id "
            "WHERE lower(trim(h.name)) = lower(?)",
            (name.strip(),),
        )
    ]


def last_touched(db, m: MetricDef, end: date, lookback_days: int = 365) -> str | None:
    """The most recent date (≤ end) with real data: a reading, or a nonzero
    count / done habit. None if nothing in the lookback."""
    s = daily_series(db, m, end - timedelta(days=lookback_days - 1), end)
    days = [d for d, v in s.values.items() if not s.zero_filled or v > 0]
    return max(days) if days else None
