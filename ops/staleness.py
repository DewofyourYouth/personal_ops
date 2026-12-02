"""StalenessChecker — sends nudges when a tracked log tag hasn't been written.

Deterministic domain service; no Telegram concerns beyond `bot.send_message`.
`check_and_prompt` is the scheduled entry point for the rolling-threshold tracks;
everything else is pure data.

Per-track thresholds (hours) are loaded from a JSON config file:
    {"food": 6, "metric:sleep": 22}
Defaults are applied for any track not present in the file. A track prefixed
"metric:" (e.g. "metric:sleep") looks up its last entry in the metrics table
by key, not the entries table by tag — metrics (sleep, weight, steps, ...)
are logged via write_metric() and land under tag="metric" with the real name
in metrics.key, so a plain-tag lookup would never find them.

A track is "stale" when:
1. We are currently in a should-prompt window (waking hours, not a quiet day).
2. The last entry with that tag is older than the configured threshold.
3. We haven't already sent a staleness nudge for this track within the same window.

"checkin" is NOT one of these rolling-threshold tracks — a rolling "N hours since
last checkin" nag drifts (its own nudge resets the clock) and can fire more than
the 2x/day the user actually wants. It instead gets fixed daily slots (midday/
evening) via `checkin_due()`, called from bot.py at 2 specific cron times.
"""

import json
from datetime import datetime, timedelta
from pathlib import Path
from location import current_tz


_DDL = """
CREATE TABLE IF NOT EXISTS staleness_prompts (
    track            TEXT PRIMARY KEY,
    last_prompted_at TEXT
);
"""

_DEFAULT_CONFIG: dict[str, int] = {"food": 4}

_NUDGES: dict[str, str] = {
    "food": "🍽 Have you eaten? (food:)",
    "metric:sleep": "😴 No sleep logged — rough guess is fine: /sleep 7",
}

CHECKIN_NUDGE_TEXT = "👋 How are you doing? (checkin:)"


class StalenessChecker:
    def __init__(
        self, db, quiet_window, config_path: "Path | str | None" = None
    ) -> None:
        self._db = db
        self._qw = quiet_window
        self._config: dict[str, int] = dict(_DEFAULT_CONFIG)
        if config_path:
            p = Path(config_path)
            if p.exists():
                try:
                    self._config.update(json.loads(p.read_text()))
                except Exception:
                    pass
        db.ensure_schema(_DDL)

    def checkin_due(self, since: datetime) -> bool:
        """True if a checkin nudge should fire right now: we're in a prompt
        window, and no #checkin entry has landed since `since` (the start of
        the current morning/noon/evening slot) — so an early, proactive
        checkin suppresses the later scheduled nudge for that slot."""
        if not self._qw.should_prompt():
            return False
        last = self._last_entry_ts("checkin")
        return last is None or last < since

    def _last_entry_ts(self, track: str) -> "datetime | None":
        if track.startswith("metric:"):
            rows = self._db.query(
                "SELECT ts FROM metrics WHERE key = ? ORDER BY ts DESC LIMIT 1",
                (track.removeprefix("metric:"),),
            )
        else:
            rows = self._db.query(
                "SELECT ts FROM entries_effective WHERE tag = ? "
                "ORDER BY ts DESC LIMIT 1",
                (track,),
            )
        if not rows:
            return None
        try:
            return datetime.fromisoformat(rows[0]["ts"]).astimezone(current_tz())
        except Exception:
            return None

    def _last_prompted_ts(self, track: str) -> "datetime | None":
        rows = self._db.query(
            "SELECT last_prompted_at FROM staleness_prompts WHERE track = ?",
            (track,),
        )
        if not rows or not rows[0]["last_prompted_at"]:
            return None
        try:
            return datetime.fromisoformat(rows[0]["last_prompted_at"]).astimezone(
                current_tz()
            )
        except Exception:
            return None

    def _record_prompted(self, track: str, now: datetime) -> None:
        self._db.execute(
            "INSERT INTO staleness_prompts(track, last_prompted_at) VALUES(?, ?) "
            "ON CONFLICT(track) DO UPDATE SET last_prompted_at = excluded.last_prompted_at",
            (track, now.isoformat()),
        )

    def stale_tracks(self) -> list[str]:
        """Tracks past their staleness threshold right now. Empty if not in a prompt window."""
        if not self._qw.should_prompt():
            return []
        now = datetime.now(current_tz())
        stale = []
        for track, threshold_h in self._config.items():
            cutoff = now - timedelta(hours=threshold_h)
            last_entry = self._last_entry_ts(track)
            if last_entry is not None and last_entry >= cutoff:
                continue  # logged recently enough
            last_prompted = self._last_prompted_ts(track)
            if last_prompted is not None and last_prompted >= cutoff:
                continue  # already nudged within this window
            stale.append(track)
        return stale

    async def check_and_prompt(self, bot, chat_id: int) -> None:
        """Send nudge messages for stale tracks and record the prompt time."""
        tracks = self.stale_tracks()
        if not tracks:
            return
        now = datetime.now(current_tz())
        for track in tracks:
            self._record_prompted(track, now)
            msg = _NUDGES.get(
                track, f"📝 No {track} log in a while — anything to note?"
            )
            await bot.send_message(chat_id=chat_id, text=msg)
