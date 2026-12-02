"""Daily review of unsure classifications (Phase 5b confidence gate).

A confident classification is logged and that's it. An unsure one (the
classifier's vote below the confidence threshold) is logged too — with its best
guess, no tap needed — and its entry carries `extra.review = {guess,
confidence}`. Instead of a category picker per message, the unsure entries are
gathered into one review message each evening:

    🏷 3 unsure tags to check
    1. #note — "call about the boiler"
    2. #insight — "slept badly after late coffee"
    …
    [✅ 1 #note] [🏷 1]
    [✅ 2 #insight] [🏷 2]
    [✅ All as guessed]

✅ confirms the guess (a `confirm` label_event, the same training data a
picker tap gives); 🏷 sends that entry's category picker, handled by
ReclassifyHandlers as before. An entry stays pending until it has any
label_event — from this review, a Reclassify tap in the chat, or a Claude
correction — so nothing is reviewed twice, and a missed evening rolls over.

Callback data: `rv:ok:<entry_id>`, `rv:pick:<entry_id>`, `rv:all:<max_entry_id>`.
"""

from __future__ import annotations

import html
import json

from telegram import InlineKeyboardButton, Update
from telegram.ext import Application, CallbackQueryHandler, ContextTypes

from reclassify_handlers import ReclassifyHandlers, picker_keyboard
from tg_common import inline_keyboard_markup, safe_answer

MAX_ITEMS = 20


def pending_review(db, up_to_id: int | None = None) -> list[dict]:
    """Unsure entries nobody has confirmed or corrected yet, oldest first.
    Reads the effective view, so a retracted entry drops out and a corrected
    one shows its current tag."""
    rows = db.query(
        "SELECT * FROM entries_effective e "
        "WHERE e.extra LIKE '%\"review\"%' "
        "AND NOT EXISTS (SELECT 1 FROM label_events l WHERE l.ref_entry_id = e.id) "
        + ("AND e.id <= ? " if up_to_id is not None else "")
        + "ORDER BY e.id",
        (up_to_id,) if up_to_id is not None else (),
    )
    out = []
    for r in rows:
        try:
            extra = json.loads(r["extra"] or "{}")
        except ValueError:
            continue
        if isinstance(extra.get("review"), dict):
            out.append(dict(r))
    return out[:MAX_ITEMS]


def _preview(text: str, n: int = 70) -> str:
    text = " ".join(text.split())
    return text[:n] + ("…" if len(text) > n else "")


def render(items: list[dict]):
    """The review message text and keyboard for these pending entries."""
    lines = [
        f"🏷 <b>{len(items)} unsure tag{'s' if len(items) != 1 else ''} to check</b>"
    ]
    rows = []
    for n, e in enumerate(items, 1):
        lines.append(
            f"{n}. <b>#{html.escape(e['tag'])}</b> — “{html.escape(_preview(e['content']))}”"
        )
        rows.append(
            [
                InlineKeyboardButton(
                    f"✅ {n} #{e['tag']}", callback_data=f"rv:ok:{e['id']}"
                ),
                InlineKeyboardButton(f"🏷 {n}", callback_data=f"rv:pick:{e['id']}"),
            ]
        )
    rows.append(
        [
            InlineKeyboardButton(
                "✅ All as guessed", callback_data=f"rv:all:{items[-1]['id']}"
            )
        ]
    )
    return "\n".join(lines), inline_keyboard_markup(rows)


class ReviewHandlers:
    def __init__(self, bot, logs, reclassify: ReclassifyHandlers, allowed_user: int):
        self.bot = bot
        self.logs = logs
        self.reclassify = reclassify
        self.allowed_user = allowed_user

    def register(self, app: Application) -> None:
        app.add_handler(CallbackQueryHandler(self.handle_callback, pattern="^rv:"))

    async def send_review(self, chat_id: int) -> bool:
        """The evening batch. Silent when nothing is pending. Returns whether
        a message was sent."""
        items = pending_review(self.logs.db)
        if not items:
            return False
        text, keyboard = render(items)
        await self.bot.send_message(
            chat_id=chat_id, text=text, parse_mode="HTML", reply_markup=keyboard
        )
        return True

    def _confirm(self, entry: dict) -> str:
        """Confirm the current tag; schedules a #task's due date like a
        picker confirm would. Returns the due note ('' if none)."""
        self.reclassify.apply_confirm(entry["id"], entry["tag"])
        return self.reclassify._schedule_if_task(entry["id"], entry["tag"])

    async def handle_callback(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        query = update.callback_query
        assert query is not None and query.data is not None
        await safe_answer(query)
        if query.from_user.id != self.allowed_user:
            return
        _, action, raw_id = query.data.split(":")
        ref = int(raw_id)
        # The message's own items: everything pending up to its highest id.
        max_id = max(
            (
                int(b.callback_data.split(":")[2])
                for row in (
                    query.message.reply_markup.inline_keyboard
                    if query.message and query.message.reply_markup
                    else []
                )
                for b in row
                if (b.callback_data or "").startswith("rv:")
            ),
            default=ref,
        )
        match action:
            case "ok":
                entry = self.logs.db.entry_by_id(ref)
                if entry is not None:
                    self._confirm(dict(entry))
            case "all":
                for entry in pending_review(self.logs.db, up_to_id=ref):
                    self._confirm(entry)
            case "pick":
                entry = self.logs.db.entry_by_id(ref)
                if entry is not None and query.message is not None:
                    await self.bot.send_message(
                        chat_id=query.message.chat_id,
                        text=f"🏷 “{html.escape(_preview(entry['content'], 120))}”\nPick the right category:",
                        parse_mode="HTML",
                        reply_markup=picker_keyboard(entry["id"], entry["tag"]),
                    )
                return  # the batch updates once the picker records a label
        remaining = pending_review(self.logs.db, up_to_id=max_id)
        if not remaining:
            await query.edit_message_text("✅ Review done — all tags checked.")
            return
        text, keyboard = render(remaining)
        await query.edit_message_text(text, parse_mode="HTML", reply_markup=keyboard)
