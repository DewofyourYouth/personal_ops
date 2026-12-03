"""Blocked / waiting-on tasks — Telegram side (tasks plan, commit 3).

A feature class like AgendaHandlers: /waiting lists the tasks that are
waiting on someone or something, with 🔓 Unblock and ⏰ +3d buttons; the
09:00 job (`nudge_blocked`) sends the same buttons for each task whose nudge
date has come. All writes go through tasks.TaskWriter.

Blocking itself is a text command (`waiting N on <who>`, handled by the text
router) or the MCP `block_task` tool.
"""

import html
from datetime import date

from tasks import DEFAULT_NUDGE_DAYS, Task, TaskError, TaskStore, TaskWriter, nudges_due
from telegram import Bot, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes
from tg_common import safe_answer


def _since(task: Task) -> str:
    if not task.blocked_since:
        return ""
    return f" since {date.fromisoformat(task.blocked_since):%a %-d %b}"


class TaskHandlers:
    def __init__(self, bot: Bot, logs, allowed_user: int) -> None:
        self.bot = bot
        self.logs = logs
        self.allowed_user = allowed_user
        self.tasks = TaskWriter(logs)

    def register(self, app: Application) -> None:
        app.add_handler(CommandHandler("waiting", self.cmd_waiting))
        app.add_handler(CallbackQueryHandler(self.handle_callback, pattern="^tb_"))

    def _blocked(self) -> list[Task]:
        return sorted(
            (t for t in TaskStore(self.logs.db).all() if t.blocked),
            key=lambda t: (t.blocked_since or "", t.entry_id),
        )

    @staticmethod
    def _buttons(n: int, task_id: int) -> list[InlineKeyboardButton]:
        return [
            InlineKeyboardButton(
                f"🔓 {n} Unblock", callback_data=f"tb_unblock:{task_id}"
            ),
            InlineKeyboardButton(
                f"⏰ {n} +{DEFAULT_NUDGE_DAYS}d", callback_data=f"tb_snooze:{task_id}"
            ),
        ]

    def _message(
        self, tasks: list[Task], heading: str
    ) -> tuple[str, InlineKeyboardMarkup]:
        lines = [heading, ""]
        rows = []
        for n, t in enumerate(tasks, 1):
            lines.append(
                f"{n}. {html.escape(t.title)} — waiting on "
                f"<b>{html.escape(t.waiting_on or '?')}</b>{_since(t)}"
            )
            rows.append(self._buttons(n, t.entry_id))
        return "\n".join(lines), InlineKeyboardMarkup(rows)

    async def cmd_waiting(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if update.effective_user.id != self.allowed_user:
            return
        tasks = self._blocked()
        if not tasks:
            await update.message.reply_text(
                "Nothing is waiting. Block a task with: waiting N on <who/what>"
            )
            return
        text, keyboard = self._message(tasks, "⏳ <b>Waiting on:</b>")
        await update.message.reply_text(text, parse_mode="HTML", reply_markup=keyboard)

    async def handle_callback(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        query = update.callback_query
        action, _, raw_id = query.data.partition(":")
        try:
            match action:
                case "tb_unblock":
                    task = self.tasks.unblock(int(raw_id), source="telegram")
                    await safe_answer(query, "Unblocked: top of today's agenda.")
                case _:
                    task = self.tasks.snooze_nudge(int(raw_id), source="telegram")
                    await safe_answer(
                        query,
                        f"I'll ask again on {date.fromisoformat(task.nudge_after):%a %-d %b}.",
                    )
        except (TaskError, ValueError):
            await safe_answer(query, "That list is out of date — send /waiting.")
            return
        tasks = self._blocked()
        if not tasks:
            await query.edit_message_text("✅ Nothing is waiting any more.")
            return
        text, keyboard = self._message(tasks, "⏳ <b>Waiting on:</b>")
        await query.edit_message_text(text, parse_mode="HTML", reply_markup=keyboard)

    async def nudge_blocked(self, chat_id: int) -> None:
        """09:00 job: one message listing the blocked tasks whose nudge date
        has come. Silent when there are none."""
        due = nudges_due(TaskStore(self.logs.db).all(), self.tasks.today())
        if not due:
            return
        text, keyboard = self._message(due, "⏳ <b>Still waiting?</b> Time to nudge:")
        await self.bot.send_message(
            chat_id=chat_id, text=text, parse_mode="HTML", reply_markup=keyboard
        )
