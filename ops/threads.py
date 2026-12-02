"""threads.py — conversation threads and id-based corrections (Phase 5c).

After the bot logs something, the chat has an open *thread*: the user's
message(s), the bot's replies, and the numbered entries that came out of it.
A follow-up like "2 should be a task" or "no, it was 60 minutes" is a
correction to that thread, not a new log.

How a correction is applied — the model never rewrites the log:

1. The model gets the thread's turns and the current entries as structured
   data (`[{n, tag, content}]`) and returns only operations:
   `correct(n, tag?, content?)` or `retract(n)` (llm.propose_corrections).
2. Code validates each operation (n in range, tag in the taxonomy, something
   actually changes) and applies it as an append-only entry_event. Entries no
   operation names can't change. The reply echoes only what changed.

Which thread a message targets: a swipe-reply (`reply_to_message`) to a bot
message targets the entries that message reported (`bot_messages`). Otherwise
the chat's open thread, if it is recent (THREAD_TIMEOUT) and the message reads
like a correction (a cheap regex gate, so ordinary logs never pay for a model
call). A message that turns out not to be a correction closes the thread and
is logged normally.

Multi-item messages: `split_items` validates a proposed split so that every
item is literally a piece of the original text — the model can choose where
to cut, not reword. The items are then frozen: corrections address them by
number and can't re-split.

Deterministic core: no Telegram imports; the model call is injected.
"""

from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from location import current_tz
from tags import TAGS

THREAD_TIMEOUT = timedelta(minutes=15)
MAX_TURNS = 12
CORRECTABLE_TAGS = tuple(t.name for t in TAGS if t.name not in ("habit",))

_CREATE = """
CREATE TABLE IF NOT EXISTS bot_messages (
    chat_id    INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    entry_ids  TEXT NOT NULL,
    ts         TEXT NOT NULL,
    PRIMARY KEY (chat_id, message_id)
);
CREATE TABLE IF NOT EXISTS threads (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id   INTEGER NOT NULL,
    opened_ts TEXT NOT NULL,
    last_ts   TEXT NOT NULL,
    entry_ids TEXT NOT NULL,
    turns     TEXT NOT NULL,
    closed    INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_threads_chat ON threads(chat_id, closed);
"""

# Reads like a correction of what was just logged. Deliberately broad: a false
# positive costs one model call that answers "not a correction"; a false
# negative logs the correction as a new entry.
_CORRECTION_GATE = re.compile(
    r"^\s*(?:"
    r"no\b|nope\b|actually\b|wait\b|oops\b|wrong\b|not\s+a\b|"
    r"change\b|make\s+(?:it|that|this|the|#?\d)|"
    r"(?:that|it|this)(?:'s|\s+is|\s+was|\s+should)\b|"
    r"(?:#|no\.?\s*|number\s+|item\s+|entry\s+)?\d{1,2}\s*(?:is|was|should|=|:|->|→|isn'?t|to\b|as\b)|"
    r"(?:the\s+)?(?:first|second|third|fourth|fifth|last)\s+(?:one|item|entry)\b|"
    r"delete\b|remove\b|scratch\b|undo\b|retract\b|drop\b|"
    r"should\s+(?:be|have)\b|tag\s+(?:it|that|this|\d)|"
    r"(?:it|that)\s+was\s+(?:a|an)\b"
    r")",
    re.IGNORECASE,
)


def looks_like_correction(text: str) -> bool:
    return bool(_CORRECTION_GATE.match(text or ""))


def _now() -> datetime:
    return datetime.now(current_tz())


@dataclass
class Thread:
    id: int
    chat_id: int
    entry_ids: list[int]
    turns: list[dict[str, str]]
    last_ts: str


class ThreadStore:
    """bot_messages + threads tables (bookkeeping, not part of the log)."""

    def __init__(self, db) -> None:
        self.db = db
        db.ensure_schema(_CREATE)

    def remember_message(
        self, chat_id: int, message_id: int, entry_ids: list[int]
    ) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO bot_messages (chat_id, message_id, entry_ids, ts) "
            "VALUES (?, ?, ?, ?)",
            (
                chat_id,
                message_id,
                json.dumps(entry_ids),
                _now().isoformat(timespec="seconds"),
            ),
        )

    def entries_for_message(self, chat_id: int, message_id: int) -> list[int] | None:
        rows = self.db.query(
            "SELECT entry_ids FROM bot_messages WHERE chat_id = ? AND message_id = ?",
            (chat_id, message_id),
        )
        return json.loads(rows[0]["entry_ids"]) if rows else None

    def open_thread(
        self, chat_id: int, entry_ids: list[int], turns: list[dict]
    ) -> Thread:
        """Close any open thread for the chat and start a new one."""
        self.close(chat_id)
        now = _now().isoformat(timespec="seconds")
        self.db.execute(
            "INSERT INTO threads (chat_id, opened_ts, last_ts, entry_ids, turns) "
            "VALUES (?, ?, ?, ?, ?)",
            (chat_id, now, now, json.dumps(entry_ids), json.dumps(turns[-MAX_TURNS:])),
        )
        thread = self.current(chat_id)
        assert thread is not None  # just inserted
        return thread

    def current(self, chat_id: int) -> Thread | None:
        """The chat's open thread, or None if there is none or it timed out."""
        rows = self.db.query(
            "SELECT * FROM threads WHERE chat_id = ? AND closed = 0 ORDER BY id DESC LIMIT 1",
            (chat_id,),
        )
        if not rows:
            return None
        r = rows[0]
        if datetime.fromisoformat(r["last_ts"]) < _now() - THREAD_TIMEOUT:
            self.close(chat_id)
            return None
        return Thread(
            r["id"],
            r["chat_id"],
            json.loads(r["entry_ids"]),
            json.loads(r["turns"]),
            r["last_ts"],
        )

    def add_turns(self, thread: Thread, turns: list[dict]) -> None:
        thread.turns = (thread.turns + turns)[-MAX_TURNS:]
        self.db.execute(
            "UPDATE threads SET turns = ?, last_ts = ? WHERE id = ?",
            (json.dumps(thread.turns), _now().isoformat(timespec="seconds"), thread.id),
        )

    def close(self, chat_id: int) -> None:
        self.db.execute(
            "UPDATE threads SET closed = 1 WHERE chat_id = ? AND closed = 0", (chat_id,)
        )


# --- Operations ---


class OperationError(ValueError):
    pass


def numbered_entries(db, entry_ids: list[int]) -> list[dict[str, Any]]:
    """The thread's entries as the model sees them: [{n, tag, content}], with
    corrections applied. A retracted entry keeps its number (so numbers never
    shift) and is marked retracted."""
    out = []
    for n, entry_id in enumerate(entry_ids, 1):
        row = db.entry_by_id(entry_id)
        if row is None:
            out.append({"n": n, "retracted": True})
        else:
            out.append({"n": n, "tag": row["tag"], "content": row["content"]})
    return out


def validate_operations(raw: Any, entries: list[dict]) -> list[dict]:
    """Check the model's operations against the thread. Returns normalized ops;
    raises OperationError naming what was wrong. An empty list = no correction."""
    if not isinstance(raw, list):
        raise OperationError("operations must be a list")
    by_n = {e["n"]: e for e in entries}
    ops = []
    for op in raw:
        if not isinstance(op, dict) or op.get("op") not in ("correct", "retract"):
            raise OperationError(f"unknown operation {op!r}")
        n = op.get("item")
        if not isinstance(n, int) or n not in by_n:
            raise OperationError(f"item {n!r} is not one of {sorted(by_n)}")
        current = by_n[n]
        if op["op"] == "retract":
            if not current.get("retracted"):
                ops.append({"op": "retract", "item": n})
            continue
        fields: dict[str, str] = {}
        tag = op.get("tag")
        if tag is not None:
            tag = str(tag).strip().lstrip("#").lower()
            if tag not in CORRECTABLE_TAGS:
                raise OperationError(f"tag {tag!r} is not a known tag")
            if tag != current.get("tag"):
                fields["tag"] = tag
        content = op.get("content")
        if content is not None:
            content = str(content).strip()
            if content and content != current.get("content"):
                fields["content"] = content
        if fields or current.get("retracted"):
            ops.append({"op": "correct", "item": n, **fields})
    return ops


def apply_operations(
    logs, entry_ids: list[int], ops: list[dict], entries: list[dict]
) -> list[str]:
    """Apply validated ops as entry_events (plus a label_event for a tag
    change, as training data). Returns one echo line per change."""
    by_n = {e["n"]: e for e in entries}
    lines = []
    for op in ops:
        n, entry_id, before = op["item"], entry_ids[op["item"] - 1], by_n[op["item"]]
        if op["op"] == "retract":
            logs.retract_entry(entry_id, "user correction in chat", source="telegram")
            lines.append(f"🗑 {n}: retracted")
            continue
        fields = {k: op[k] for k in ("tag", "content") if k in op}
        if before.get("retracted"):
            raw = logs.db.raw_entry_by_id(entry_id)
            before = {"tag": raw["tag"], "content": raw["content"]}
        logs.correct_entry(
            entry_id, fields or {"tag": before["tag"]}, "user correction in chat"
        )
        if "tag" in fields:
            logs.log_label_event(
                entry_id, "reclassify", before["tag"], fields["tag"], source="user_text"
            )
        parts = []
        if "tag" in fields:
            parts.append(f"#{before['tag']} → #{fields['tag']}")
        if "content" in fields:
            parts.append(f"“{fields['content']}”")
        lines.append(f"✏️ {n}: " + (", ".join(parts) or "restored"))
    return lines


ProposeFn = Callable[[list[dict], list[dict], str], Awaitable[list | None]]


async def try_correct(
    store: ThreadStore,
    logs,
    propose: ProposeFn,
    chat_id: int,
    text: str,
    reply_to_message_id: int | None = None,
) -> list[str] | None:
    """If `text` corrects a recent thread (or the bot message it replies to),
    apply the operations and return the echo lines. None = not a correction:
    the caller logs the message normally (and the open thread is closed)."""
    thread = store.current(chat_id)
    entry_ids: list[int] | None = None
    if reply_to_message_id is not None:
        entry_ids = store.entries_for_message(chat_id, reply_to_message_id)
    if entry_ids is None:
        if thread is None or not looks_like_correction(text):
            store.close(chat_id)
            return None
        entry_ids = thread.entry_ids
    turns = thread.turns if thread and thread.entry_ids == entry_ids else []
    entries = numbered_entries(logs.db, entry_ids)
    try:
        raw = await propose(turns, entries, text)
        ops = validate_operations(raw or [], entries)
    except Exception:
        ops = []
    if not ops:
        store.close(chat_id)
        return None
    lines = apply_operations(logs, entry_ids, ops, entries)
    if thread and thread.entry_ids == entry_ids:
        store.add_turns(
            thread,
            [{"role": "user", "text": text}, {"role": "bot", "text": "\n".join(lines)}],
        )
    return lines


# --- Multi-item split ---

_BULLET = re.compile(r"^\s*(?:[-*•]|\d{1,2}[.)])\s+")


def split_lines(text: str) -> list[str]:
    """Deterministic split: one item per non-empty line, bullets/numbers
    stripped. Returns [] unless there are at least two."""
    items = [_BULLET.sub("", line).strip() for line in text.splitlines()]
    items = [i for i in items if i]
    return items if len(items) >= 2 else []


def might_hold_several(text: str) -> bool:
    """Worth asking the model to split: two or more sentences and enough words.
    Short messages never pay for the call."""
    sentences = [s for s in re.split(r"[.!?]+(?:\s|$)", text.strip()) if s.strip()]
    return len(sentences) >= 2 and len(text.split()) >= 15


def _norm(s: str) -> str:
    return " ".join(s.lower().split())


def validate_split(text: str, items: Any) -> list[str]:
    """Accept a proposed split only if every item is literally a piece of the
    text (whitespace/case aside), in order, without overlap, 2–8 of them, and
    together they cover at least 80% of it (so a split can't quietly drop
    content; the rest is connectives like "and also"). Anything else → []:
    keep the message whole."""
    if not isinstance(items, list) or not 2 <= len(items) <= 8:
        return []
    source = _norm(text)
    pos = 0
    out = []
    for item in items:
        if not isinstance(item, str) or not item.strip():
            return []
        piece = _norm(item).strip(" .,;")
        at = source.find(piece, pos)
        if not piece or at < 0:
            return []
        pos = at + len(piece)
        out.append(item.strip().strip(",;").strip())
    if sum(len(_norm(i)) for i in out) < 0.8 * len(source):
        return []
    return out
