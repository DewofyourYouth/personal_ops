"""Latency instrumentation (Phase 5): measure before changing anything.

Pins that a text message records its stages and a total, that a voice note's
trace isn't split into a second "text" trace when the transcript goes through
process_text, that a stage inside a worker thread (transcription runs via
asyncio.to_thread) lands in the right trace, and that measuring never breaks
the message it measures.
"""

import asyncio
import sys
import types
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "ops"))
import latency
import location
from agenda import Agenda
from agenda_queue import AgendaQueue
from logs import Logs
from text_router import TextRouter


def _router(tmp_path) -> TextRouter:
    location.init(str(tmp_path))
    services = types.SimpleNamespace(
        logs=Logs(str(tmp_path)),
        agenda=Agenda(str(tmp_path)),
        queue=AgendaQueue(str(tmp_path)),
        backlog=MagicMock(),
        reminders=MagicMock(),
        gcal=MagicMock(),
        weekly_goals=MagicMock(),
        planner=MagicMock(),
        hypotheses=MagicMock(),
        food_registry=MagicMock(),
    )
    return TextRouter(
        bot=AsyncMock(), services=services, shabbat=MagicMock(), allowed_user=1
    )


def _rows(logs):
    return logs.db.query(
        "SELECT kind, stage, trace_id FROM latency_samples ORDER BY id"
    )


@pytest.mark.asyncio
async def test_text_message_records_stages_and_total(tmp_path):
    router = _router(tmp_path)
    await router.process_text("note: measured", AsyncMock())

    rows = _rows(router.logs)
    assert {r["kind"] for r in rows} == {"text"}
    assert [r["stage"] for r in rows] == ["classify", "write", "total"]
    assert len({r["trace_id"] for r in rows}) == 1
    assert latency.current() is None  # closed


@pytest.mark.asyncio
async def test_voice_trace_is_not_split_by_process_text(tmp_path):
    router = _router(tmp_path)
    trace = latency.start("voice")
    await router.process_text("note: from a voice note", AsyncMock())
    latency.finish(router.logs.db, trace)

    rows = _rows(router.logs)
    assert {r["kind"] for r in rows} == {"voice"}
    assert [r["stage"] for r in rows][-1] == "total"


@pytest.mark.asyncio
async def test_stage_in_worker_thread_lands_in_the_trace(tmp_path):
    logs = Logs(str(tmp_path))
    trace = latency.start("voice")

    def transcribe():
        with latency.stage("transcribe.whisper_first"):
            pass
        latency.note(language="en")

    await asyncio.to_thread(transcribe)
    latency.finish(logs.db, trace)

    assert [r["stage"] for r in _rows(logs)] == ["transcribe.whisper_first", "total"]
    meta = logs.db.query("SELECT meta FROM latency_samples LIMIT 1")[0]["meta"]
    assert '"language": "en"' in meta


def test_stage_without_trace_is_a_noop_and_storage_errors_are_swallowed():
    with latency.stage("anything"):
        pass
    broken_db = MagicMock()
    broken_db.ensure_schema.side_effect = RuntimeError("disk full")
    latency.finish(broken_db, latency.start("text"))  # must not raise
    assert latency.current() is None


def test_summary_and_format(tmp_path):
    location.init(str(tmp_path))
    logs = Logs(str(tmp_path))
    for _ in range(3):
        trace = latency.start("text")
        with latency.stage("classify"):
            pass
        latency.finish(logs.db, trace)

    data = latency.summary(logs.db, days=7)
    assert data["text"]["classify"]["n"] == 3
    text = latency.format_summary(data, 7)
    assert "classify" in text and "TOTAL" in text
    assert "No latency samples" in latency.format_summary({}, 7)
