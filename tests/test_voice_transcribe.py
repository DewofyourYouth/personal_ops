"""Regression guard for the voice-intake event-loop stall.

transcribe_with_language_detection() is synchronous and makes a multi-second
Whisper network round-trip (up to two passes for Arabic/Hebrew). The whole bot
runs on one asyncio loop (PTB polling + the scheduler), so if the call runs
inline on the loop it freezes everything until it returns. handle_voice must
off-load it to a worker thread (asyncio.to_thread). We assert that by checking
the function executes on a different thread with no running event loop — the
inline-call bug would instead run it on the main thread with the loop running.
"""

import asyncio
import sys
import threading
import types
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "ops"))
import text_router
from text_router import TextRouter


def _make_router():
    services = types.SimpleNamespace(
        logs=MagicMock(),
        agenda=MagicMock(),
        queue=MagicMock(),
        backlog=MagicMock(),
        reminders=MagicMock(),
        gcal=MagicMock(),
        weekly_goals=MagicMock(),
        planner=MagicMock(),
        hypotheses=MagicMock(),
        food_registry=MagicMock(),
    )
    return TextRouter(
        bot=AsyncMock(), services=services, shabbat=MagicMock(), allowed_user=123
    )


@pytest.mark.asyncio
async def test_voice_transcription_runs_off_event_loop(monkeypatch):
    router = _make_router()
    main_thread = threading.get_ident()
    calls = {}

    def fake_transcribe(path):
        calls["thread"] = threading.get_ident()
        try:
            asyncio.get_running_loop()
            calls["on_loop"] = True
        except RuntimeError:
            calls["on_loop"] = False
        return {
            "text": "hello world",
            "detected_language": "en",
            "was_second_pass": False,
        }

    monkeypatch.setattr(
        text_router, "transcribe_with_language_detection", fake_transcribe
    )
    monkeypatch.setattr(text_router, "send_sticker", AsyncMock())

    update = MagicMock()
    update.effective_user.id = 123
    update.effective_chat.id = 555
    update.message.voice.get_file = AsyncMock(return_value=AsyncMock())
    update.message.reply_text = AsyncMock()
    router.process_text = AsyncMock()

    await router.handle_voice(update, context=MagicMock())

    assert calls["on_loop"] is False  # did NOT run on the event loop
    assert calls["thread"] != main_thread  # ran on a worker thread
    router.process_text.assert_awaited()


def _voice_update(chat_id=555):
    update = MagicMock()
    update.effective_user.id = 123
    update.effective_chat.id = chat_id
    update.message.voice.get_file = AsyncMock(return_value=AsyncMock())
    update.message.reply_text = AsyncMock()
    return update


@pytest.mark.asyncio
async def test_voice_note_is_logged_immediately_without_confirm(monkeypatch):
    """Log first, correct after: no OK/Edit buttons, no parked transcript; the
    text goes straight to process_text, the same path an OK tap used."""
    monkeypatch.setattr(
        text_router,
        "transcribe_with_language_detection",
        lambda path: {"text": "tomorrow bring the cups", "detected_language": "en"},
    )
    router = _make_router()
    router.grocery = None
    router.process_text = AsyncMock()
    update = _voice_update()

    await router.handle_voice(update, context=MagicMock())

    echo = update.message.reply_text.await_args
    assert echo.args[0] == '🎙 "tomorrow bring the cups"'
    assert "reply_markup" not in echo.kwargs
    assert 555 not in router._awaiting_voice_edit
    args, kwargs = router.process_text.await_args
    assert args[0] == "tomorrow bring the cups"
    assert kwargs["chat_id"] == 555


@pytest.mark.asyncio
async def test_voice_affect_features_ride_along_and_grocery_wins(monkeypatch):
    monkeypatch.setattr(
        text_router,
        "transcribe_with_language_detection",
        lambda path: {"text": "grocery milk", "detected_language": "en"},
    )
    router = _make_router()
    router._pending_affect[555] = {"pitch_var": 1.0}
    router.grocery = MagicMock()
    router.grocery.handle_voice_text = AsyncMock(return_value=True)
    router.process_text = AsyncMock()
    import affect

    monkeypatch.setattr(affect, "extract_affect", lambda path, n: {"pitch_var": 2.0})

    await router.handle_voice(_voice_update(), context=MagicMock())
    router.grocery.handle_voice_text.assert_awaited()
    router.process_text.assert_not_awaited()

    router.grocery.handle_voice_text = AsyncMock(return_value=False)
    await router.handle_voice(_voice_update(), context=MagicMock())
    assert router.process_text.await_args.kwargs["extra"] == {
        "affect_features": {"pitch_var": 2.0}
    }
