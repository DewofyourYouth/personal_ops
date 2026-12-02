"""latency.py — where the time goes between a message and its reply (Phase 5).

A message handler opens a trace; code along the way wraps its slow steps in
`stage("name")`. The stages land in the `latency_samples` table, one row per
stage plus a `total`, and `/latency` summarizes them. The point is to measure
before changing anything: the spec asks for before/after numbers.

The current trace lives in a ContextVar, so stages deep in the call chain
(llm.transcribe_with_language_detection, run in a worker thread via
asyncio.to_thread, which copies the context) record into the right trace
without passing it around. Outside a trace, `stage()` is a no-op.

Stage names in use:
  voice: download.get_file, download, transcribe.whisper_first, transcribe.speechmatics,
         transcribe.whisper_second, affect, echo, classify, write, total
  text:  classify, write, total
"""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from statistics import quantiles
from typing import Any

from location import current_tz

_CREATE = """
CREATE TABLE IF NOT EXISTS latency_samples (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    ts       TEXT NOT NULL,
    trace_id TEXT NOT NULL,
    kind     TEXT NOT NULL,
    stage    TEXT NOT NULL,
    ms       REAL NOT NULL,
    meta     TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_latency_ts ON latency_samples(ts);
"""


@dataclass
class Trace:
    kind: str
    started: float = field(default_factory=time.perf_counter)
    stages: list[tuple[str, float]] = field(default_factory=list)
    meta: dict[str, Any] = field(default_factory=dict)
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])


_current: ContextVar[Trace | None] = ContextVar("latency_trace", default=None)


def current() -> Trace | None:
    return _current.get()


def start(kind: str) -> Trace:
    """Open a trace for this message. Call finish() when the reply is out."""
    trace = Trace(kind)
    _current.set(trace)
    return trace


@contextmanager
def stage(name: str) -> Iterator[None]:
    """Time the block into the current trace (no-op without one). Recorded even
    if the block raises, so a slow failure still shows up."""
    trace = _current.get()
    if trace is None:
        yield
        return
    t0 = time.perf_counter()
    try:
        yield
    finally:
        trace.stages.append((name, (time.perf_counter() - t0) * 1000))


def note(**meta: Any) -> None:
    """Attach facts to the current trace (language, audio seconds, …)."""
    trace = _current.get()
    if trace is not None:
        trace.meta.update(meta)


def finish(db, trace: Trace) -> None:
    """Store the trace's stages plus `total`, and close it. Never raises:
    measuring must not break the message it measures."""
    if _current.get() is trace:
        _current.set(None)
    total = (time.perf_counter() - trace.started) * 1000
    ts = datetime.now(current_tz()).isoformat(timespec="seconds")
    meta = json.dumps(trace.meta, ensure_ascii=False, default=str)
    rows = [*trace.stages, ("total", total)]
    try:
        db.ensure_schema(_CREATE)
        conn = db._conn()
        conn.executemany(
            "INSERT INTO latency_samples (ts, trace_id, kind, stage, ms, meta) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            [(ts, trace.id, trace.kind, name, round(ms, 1), meta) for name, ms in rows],
        )
        conn.commit()
    except Exception:
        import logging

        logging.getLogger(__name__).exception("latency: failed to store trace")


def summary(db, days: int = 7) -> dict[str, dict[str, dict[str, float]]]:
    """{kind: {stage: {n, p50, p90, max}}} in ms over the last `days`."""
    db.ensure_schema(_CREATE)
    since = (datetime.now(current_tz()) - timedelta(days=days)).isoformat()
    by: dict[str, dict[str, list[float]]] = {}
    for r in db.query(
        "SELECT kind, stage, ms FROM latency_samples WHERE ts >= ?", (since,)
    ):
        by.setdefault(r["kind"], {}).setdefault(r["stage"], []).append(r["ms"])
    out: dict[str, dict[str, dict[str, float]]] = {}
    for kind, stages in by.items():
        out[kind] = {}
        for name, values in stages.items():
            values.sort()
            if len(values) >= 2:
                q = quantiles(values, n=10, method="inclusive")
                p50, p90 = q[4], q[8]
            else:
                p50 = p90 = values[0]
            out[kind][name] = {
                "n": len(values),
                "p50": round(p50),
                "p90": round(p90),
                "max": round(values[-1]),
            }
    return out


def format_summary(data: dict, days: int) -> str:
    if not data:
        return f"No latency samples in the last {days} days yet."
    lines = [f"⏱ Latency, last {days} days (ms: median / p90 / max, n)"]
    for kind in sorted(data):
        lines.append(f"\n{kind}")
        stages = data[kind]
        # Slowest first, total last.
        for name in sorted(
            (s for s in stages if s != "total"), key=lambda s: -stages[s]["p50"]
        ):
            s = stages[name]
            lines.append(f"  {name}: {s['p50']} / {s['p90']} / {s['max']} (n={s['n']})")
        if "total" in stages:
            s = stages["total"]
            lines.append(f"  TOTAL: {s['p50']} / {s['p90']} / {s['max']} (n={s['n']})")
    return "\n".join(lines)
