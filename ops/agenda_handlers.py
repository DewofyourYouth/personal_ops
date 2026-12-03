"""Agenda feature — Telegram handlers for the daily proposal + agenda flow.

A feature class: constructed with the bot and the domain services it needs;
its handlers are methods; the proposal conversation state (`_pending`) is
instance state rather than a module global. Imports only leaf modules, so it
never depends on bot.py.

Note: `morning_plan` (the scheduled job) stays in bot.py and calls
`send_proposal` here. Friday candle notifications are scheduled separately.
"""

import asyncio
import html

import time_of_day
from datetime import date

from agenda import Agenda
from bot_constants import STATUS_ICONS
from gcal import GCal
from logs import Logs
from media import send_sticker
from planner import Planner, day_type
from tasks import TaskError, TaskWriter
from telegram import Bot, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes
from tg_common import encourage, safe_answer


def _repeat_mark(item: dict) -> str:
    """ " 🔁" on a repeating task (finishing it brings the next one), and its
    time-of-day nudge (" 🌙 bedtime", " ⏰ 15:00")."""
    marks = " 🔁" if item.get("repeat") else ""
    if item.get("at"):
        marks += f" {time_of_day.describe(item['at'])}"
    return marks


class AgendaHandlers:
    def __init__(
        self,
        bot: Bot,
        agenda: Agenda,
        gcal: GCal,
        planner: Planner,
        logs: Logs,
        allowed_user: int,
        *,
        generation_enabled: bool = True,
    ) -> None:
        self.generation_enabled = generation_enabled
        self.bot = bot
        self.agenda = agenda
        self.gcal = gcal
        self.planner = planner
        self.logs = logs
        self.allowed_user = allowed_user
        self.tasks = TaskWriter(logs)
        self._pending: dict = {}  # chat_id -> {"items", "selected", ("editing")}

    def register(self, app: Application) -> None:
        app.add_handler(CommandHandler("plan", self.cmd_plan))
        app.add_handler(CommandHandler("p", self.cmd_plan))
        app.add_handler(CommandHandler("agenda", self.cmd_agenda))
        app.add_handler(CommandHandler("a", self.cmd_agenda))
        app.add_handler(
            CallbackQueryHandler(self.handle_agenda_callback, pattern="^ag_")
        )
        app.add_handler(
            CallbackQueryHandler(self.handle_proposal_callback, pattern="^pt_")
        )

    # --- Proposal UI helpers ---

    @staticmethod
    def _proposal_keyboard(
        items: list[str], selected: set[int]
    ) -> InlineKeyboardMarkup:
        rows = []
        for i, item in enumerate(items):
            mark = "✅" if i in selected else "⬜"
            label = item if len(item) <= 32 else item[:29] + "…"
            rows.append(
                [
                    InlineKeyboardButton(
                        f"{mark} {i + 1}. {label}", callback_data=f"pt_t:{i}"
                    ),
                    InlineKeyboardButton("✏️", callback_data=f"pt_e:{i}"),
                ]
            )
        rows.append(
            [
                InlineKeyboardButton("Confirm", callback_data="pt_ok"),
                InlineKeyboardButton("Accept All", callback_data="pt_all"),
                InlineKeyboardButton("Cancel", callback_data="pt_no"),
            ]
        )
        return InlineKeyboardMarkup(rows)

    @staticmethod
    def _proposal_text(items: list[str], selected: set[int]) -> str:
        lines = [f"📋 <b>Proposed agenda ({html.escape(day_type())}):</b>\n"]
        for i, item in enumerate(items):
            mark = "✅" if i in selected else "⬜"
            lines.append(f"{mark} {i + 1}. {html.escape(item)}")
        lines.append("\n<i>Tap items to toggle, then Confirm.</i>")
        return "\n".join(lines)

    @staticmethod
    def _item_buttons(n: int, task_id: int) -> list[InlineKeyboardButton]:
        """Done / Missed / ⏭ not today (defer to tomorrow, counted)."""
        return [
            InlineKeyboardButton(f"✅ {n} Done", callback_data=f"ag_done:{task_id}"),
            InlineKeyboardButton(
                f"❌ {n} Missed", callback_data=f"ag_missed:{task_id}"
            ),
            InlineKeyboardButton(f"⏭ {n}", callback_data=f"ag_defer:{task_id}"),
        ]

    @staticmethod
    def _agenda_message(open_items: list) -> tuple[str, InlineKeyboardMarkup]:
        lines = ["📋 <b>Open items:</b>\n"]
        rows = []
        for i, item in enumerate(open_items, 1):
            lines.append(f"{i}. {html.escape(item['text'])}{_repeat_mark(item)}")
            rows.append(AgendaHandlers._item_buttons(i, item["id"]))
        return "\n".join(lines), InlineKeyboardMarkup(rows)

    @staticmethod
    def _status_message(items: list) -> str:
        lines = ["Agenda Status:\n"]
        for i, item in enumerate(items, 1):
            lines.append(
                f"{i}. {html.escape(STATUS_ICONS[item['status']])} {html.escape(item['text'])}"
            )
        return "\n".join(lines)

    def status_text(self) -> str | None:
        """The agenda section for the /status snapshot: every item with its status
        icon, or None when there's no agenda yet. Owned here so the rendering stays
        beside the rest of the agenda UI."""
        items = self.agenda.get_status()
        if not items:
            return None
        return self._status_message(items)

    def status_items(self) -> list:
        """Today's agenda items with their status, for callers that render their own
        layout (e.g. the /status rich-message snapshot) rather than the text above."""
        return self.agenda.get_status()

    # --- Commands ---

    async def cmd_plan(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if update.effective_user.id != self.allowed_user:
            return
        if not self.generation_enabled:
            await update.message.reply_text("Agenda generation is disabled.")
            return
        await update.message.reply_text("Generating today's agenda…")
        await self.send_proposal(update.effective_chat.id)

    async def cmd_agenda(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if update.effective_user.id != self.allowed_user:
            return
        open_items = self.agenda.get_open()
        if not open_items:
            await update.message.reply_text(
                "No open agenda items."
                + (" Use /plan to generate one." if self.generation_enabled else "")
            )
            return
        text, keyboard = self._agenda_message(open_items)
        await update.message.reply_text(text, parse_mode="HTML", reply_markup=keyboard)

    # --- Callbacks ---

    async def handle_agenda_callback(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ):
        query = update.callback_query
        action, item_id = query.data.split(":")[0], int(query.data.split(":")[1])
        match action:
            case "ag_defer":
                try:
                    task = self.tasks.defer(item_id, source="telegram")
                except TaskError:
                    await safe_answer(query, "That list is out of date — send /agenda.")
                    return
                pushed = f" (pushed {task.deferrals}×)" if task.deferrals > 1 else ""
                await safe_answer(query, f"Moved to tomorrow{pushed}.")
            case _:
                status = "done" if action == "ag_done" else "missed"
                if not self.agenda.mark_status(item_id, status):
                    await safe_answer(query, "That list is out of date — send /agenda.")
                    return
                await safe_answer(
                    query, encourage() if status == "done" else "Marked missed."
                )

        open_items = self.agenda.get_open()
        if not open_items:
            # The sticker marks the real milestone — clearing the whole agenda —
            # not every individual tap (that got spammy).
            await send_sticker(self.bot, update.effective_chat.id, "done")
            await query.edit_message_text("✅ All items resolved.")
            return
        text, keyboard = self._agenda_message(open_items)
        await query.edit_message_text(text, parse_mode="HTML", reply_markup=keyboard)

    async def handle_proposal_callback(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ):
        query = update.callback_query
        if not self.generation_enabled:
            await safe_answer(query, "Agenda generation is disabled.")
            return
        await safe_answer(query)

        chat_id = update.effective_chat.id
        if chat_id not in self._pending:
            await query.edit_message_text(
                "No pending proposal — use /plan to generate one."
            )
            return

        state = self._pending[chat_id]
        items, selected = state["items"], state["selected"]
        data = query.data

        if data.startswith("pt_t:"):
            idx = int(data.split(":")[1])
            selected.symmetric_difference_update({idx})
            await query.edit_message_text(
                self._proposal_text(items, selected),
                parse_mode="HTML",
                reply_markup=self._proposal_keyboard(items, selected),
            )

        elif data == "pt_all":
            accepted = list(items)
            self.commit_proposal(accepted, [])
            del self._pending[chat_id]
            await query.edit_message_text(
                f"✅ Accepted all {len(accepted)} items. Agenda set."
            )

        elif data == "pt_ok":
            accepted = [items[i] for i in sorted(selected)]
            rejected = [items[i] for i in range(len(items)) if i not in selected]
            self.commit_proposal(accepted, rejected)
            del self._pending[chat_id]
            if accepted:
                lines = "\n".join(f"• {html.escape(t)}" for t in accepted)
                await query.edit_message_text(
                    f"✅ Agenda set ({len(accepted)} items):\n{lines}",
                    parse_mode="HTML",
                )
            else:
                # No minimum: rejecting everything is a valid, respected outcome.
                await query.edit_message_text("👍 No agenda items today — all set.")

        elif data.startswith("pt_e:"):
            idx = int(data.split(":")[1])
            state["editing"] = idx
            await safe_answer(query, f"Send new text for item {idx + 1}:")
            await query.message.reply_text(f"✏️ Send new text for item {idx + 1}:")

        elif data == "pt_no":
            del self._pending[chat_id]
            await query.edit_message_text("Proposal discarded.")

    async def try_handle_proposal_edit(self, update: Update) -> bool:
        """If the user is mid-edit of a proposed item, apply their reply and
        re-render. Called by the central message dispatcher; returns True if it
        consumed the message."""
        if not self.generation_enabled:
            return False
        chat_id = update.effective_chat.id
        if chat_id in self._pending and "editing" in self._pending[chat_id]:
            text = update.message.text.strip()
            idx = self._pending[chat_id].pop("editing")
            self._pending[chat_id]["items"][idx] = text
            state = self._pending[chat_id]
            await update.message.reply_text(
                self._proposal_text(state["items"], state["selected"]),
                parse_mode="HTML",
                reply_markup=self._proposal_keyboard(state["items"], state["selected"]),
            )
            return True
        return False

    # --- Commit ---

    def commit_agenda(self, texts: list[str], source: str = "llm") -> None:
        items = self.agenda.accept_items(texts, source=source)
        self.agenda.write_to_markdown(items)

    def commit_proposal(
        self, accepted: list[str], rejected: list[str], source: str = "llm"
    ) -> None:
        """Commit a proposal decision: add accepted items and remove rejected ones
        (so unchecking truly rejects). Rejections are logged as signal — a temporary
        `agenda_reject` tag until the interventions table lands."""
        new_items = self.agenda.reconcile(accepted, rejected, source=source)
        for text in rejected:
            self.logs.write("agenda_reject", text)
        if new_items:
            self.agenda.write_to_markdown(new_items)

    # --- Due tasks (independent of agenda generation) ---

    async def deliver_due(self, chat_id: int) -> None:
        """Morning job: send today's open agenda (tasks due today, plus overdue
        ones marked with their old date) with Done/Missed buttons. Runs whether
        or not agenda generation is on: a task due "tomorrow" must surface
        tomorrow either way. Silent when nothing is open."""
        items = self.agenda.get_open()
        if not items:
            return
        lines = ["📋 <b>Due today:</b>\n"]
        rows = []
        for n, item in enumerate(items, 1):
            late = ""
            if item["late"]:
                late = f" <i>(was due {date.fromisoformat(item['due']):%a %-d %b})</i>"
            lines.append(f"{n}. {html.escape(item['text'])}{_repeat_mark(item)}{late}")
            rows.append(self._item_buttons(n, item["id"]))
        await self.bot.send_message(
            chat_id=chat_id,
            text="\n".join(lines),
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(rows),
        )

    # --- Proposal generation ---

    async def send_proposal(self, chat_id: int) -> None:
        # Shared boundary: stale scheduler calls must be silent and must not
        # call the LLM/calendar or write agenda data.
        if not self.generation_enabled:
            return
        calendar_events = ""
        try:
            events = await asyncio.to_thread(self.gcal.get_today_events)
            calendar_events = self.gcal.format_events(events)
        except Exception:
            pass  # calendar is optional — plan without it if unavailable

        try:
            items = await self.agenda.generate(self.planner, calendar_events)
        except Exception as e:
            await self.bot.send_message(
                chat_id=chat_id, text=f"Agenda generation failed: {e}"
            )
            return

        if not items:
            await self.bot.send_message(
                chat_id=chat_id, text="No agenda items returned — try again."
            )
            return

        # Collapse semantic duplicates the exact-match guard can't catch: items that
        # restate each other, or restate something already open (e.g. a queued item the
        # LLM re-proposed in different words). Existing open items are passed as context
        # so their duplicates drop out of the proposal entirely.
        existing_open = [it["text"] for it in self.agenda.get_open()]
        items = await self.planner.dedupe(existing_open, items)
        if not items:
            await self.bot.send_message(
                chat_id=chat_id,
                text="Nothing new to propose — today's agenda already covers it.",
            )
            return

        selected = set(range(len(items)))
        self._pending[chat_id] = {"items": items, "selected": selected}

        # Fired here (the shared path) so both the scheduled morning plan and a manual
        # /plan show the sticker, right before the proposal lands.
        await send_sticker(self.bot, chat_id, "plan")
        await self.bot.send_message(
            chat_id=chat_id,
            text=self._proposal_text(items, selected),
            parse_mode="HTML",
            reply_markup=self._proposal_keyboard(items, selected),
        )
