"""Blocked / waiting-on tasks — Telegram side (tasks plan, commit 3).

A feature class like AgendaHandlers: /waiting lists the tasks that are
waiting on someone or something, with 🔓 Unblock and ⏰ +3d buttons; the
09:00 job (`nudge_blocked`) sends the same buttons for each task whose nudge
date has come. All writes go through tasks.TaskWriter.

/projects lists projects with their one next action, stalled ones first
(see ops/projects.py).

/inbox triages captured items one at a time; /review (and the Sunday
08:30 job) sends the weekly review with Today / Someday / Drop buttons on
overdue and undated tasks (see ops/inbox.py, ops/weekly_review.py).

Time-of-day nudges (commit 8): `send_timed`, called every minute with the
reminders check, sends each open task whose `at` time has come (🌙 bedtime or
⏰ HH:MM) with ✅ Done / ❌ Missed / ⏭ Tomorrow buttons (`tt_` callbacks).

Blocking itself is a text command (`waiting N on <who>`, handled by the text
router) or the MCP `block_task` tool.
"""

import html
from collections.abc import Callable
from datetime import date, datetime, time

import time_of_day

import weekly_review
from inbox import Inbox, inbox_items
from projects import ProjectStore
from tasks import (
    DEFAULT_NUDGE_DAYS,
    Task,
    TaskError,
    TaskStore,
    TaskWriter,
    nudges_due,
    timed_due,
)
from telegram import Bot, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes
from tg_common import safe_answer


REVIEW_BATCH = 8  # decisions per message; deciding one shows the next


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
        self.inbox = Inbox(logs)

    def register(self, app: Application) -> None:
        app.add_handler(CommandHandler("waiting", self.cmd_waiting))
        app.add_handler(CommandHandler("projects", self.cmd_projects))
        app.add_handler(CommandHandler("content", self.cmd_content))
        app.add_handler(CommandHandler("inbox", self.cmd_inbox))
        app.add_handler(CommandHandler("review", self.cmd_review))
        app.add_handler(CallbackQueryHandler(self.handle_inbox, pattern="^ib_"))
        app.add_handler(CallbackQueryHandler(self.handle_review, pattern="^wr_"))
        app.add_handler(CallbackQueryHandler(self.handle_callback, pattern="^tb_"))
        app.add_handler(CallbackQueryHandler(self.handle_timed, pattern="^tt_"))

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

    def projects_text(self) -> str:
        projects = [
            p
            for p in ProjectStore(self.logs.db).all()
            if p.status in ("active", "someday") and p.kind == "project"
        ]
        if not projects:
            return (
                "No projects yet. Start one with:\n"
                "new project <name> → <first next action>"
            )
        projects.sort(key=lambda p: (not p.stalled, p.status != "active", p.name))
        lines = ["📂 <b>Projects</b>", ""]
        for p in projects:
            name = html.escape(p.name)
            na = p.next_action
            if p.status == "someday":
                lines.append(f"💤 {name}")
            elif p.stalled:
                last = f" (last: {html.escape(na.title)}, {na.status})" if na else ""
                lines.append(f"⚠️ <b>{name}</b>: needs a next action{last}")
            elif na and na.blocked:
                lines.append(
                    f"⏳ {name} → {html.escape(na.title)} "
                    f"(waiting on {html.escape(na.waiting_on or '?')})"
                )
            elif na:
                lines.append(f"▶️ {name} → {html.escape(na.title)}")
        lines += [
            "",
            "<i>next &lt;project&gt;: &lt;action&gt; sets the next action</i>",
        ]
        return "\n".join(lines)

    def content_text(self) -> str:
        """Writing in progress, furthest along first: drafts, outlines, then
        ideas; each with its next action and how many notes it has."""
        pieces = [
            p
            for p in ProjectStore(self.logs.db).all()
            if p.kind == "content" and p.status in ("active", "someday")
        ]
        if not pieces:
            return "No content yet. Start a piece with:\nnew post <title>"
        order = {"draft": 0, "outline": 1, "idea": 2}
        pieces.sort(
            key=lambda p: (p.status != "active", order.get(p.stage or "", 3), p.name)
        )
        icons = {"draft": "✍️", "outline": "🗂", "idea": "💡"}
        lines = ["📝 <b>Content</b>", ""]
        for p in pieces:
            icon = "💤" if p.status == "someday" else icons.get(p.stage or "", "•")
            site = f" <i>({html.escape(p.site)})</i>" if p.site else ""
            notes = f" · {len(p.notes)} notes" if p.notes else ""
            lines.append(
                f"{icon} <b>{html.escape(p.name)}</b>{site} — {p.stage}{notes}"
            )
            na = p.next_action
            if p.stalled:
                lines.append("   ⚠️ needs a next action")
            elif na and na.status == "open":
                lines.append(f"   ▶️ {html.escape(na.title)}")
        lines += [
            "",
            "<i>post &lt;name&gt;: outline | draft | published &lt;url&gt; · "
            "post &lt;name&gt;: note &lt;text&gt; · next &lt;name&gt;: &lt;action&gt;</i>",
        ]
        return "\n".join(lines)

    async def cmd_content(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if update.effective_user.id != self.allowed_user:
            return
        await update.message.reply_text(self.content_text(), parse_mode="HTML")

    async def cmd_projects(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if update.effective_user.id != self.allowed_user:
            return
        await update.message.reply_text(self.projects_text(), parse_mode="HTML")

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

    # --- time-of-day nudges ---

    async def send_timed(
        self,
        chat_id: int,
        now: datetime,
        bedtime: time,
        sent: set[str],
        remember: Callable[[str], None],
    ) -> None:
        """Send each task whose time-of-day nudge is due now and isn't in
        `sent` (the day's already-sent markers); `remember` records each
        marker as soon as its message is out, so a failure later in the loop
        can't make it go out again."""
        for task in timed_due(TaskStore(self.logs.db).all(), now, bedtime):
            marker = f"at:{task.id}"
            if marker in sent:
                continue
            label = "🌙 Bedtime" if task.at == time_of_day.BEDTIME else f"⏰ {task.at}"
            await self.bot.send_message(
                chat_id=chat_id,
                text=f"{label}: <b>{html.escape(task.title)}</b>",
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup(
                    [
                        [
                            InlineKeyboardButton(
                                "✅ Done", callback_data=f"tt_done:{task.entry_id}"
                            ),
                            InlineKeyboardButton(
                                "❌ Missed", callback_data=f"tt_missed:{task.entry_id}"
                            ),
                            InlineKeyboardButton(
                                "⏭ Tomorrow", callback_data=f"tt_defer:{task.entry_id}"
                            ),
                        ]
                    ]
                ),
            )
            remember(marker)

    async def handle_timed(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        query = update.callback_query
        action, _, raw_id = query.data.partition(":")
        try:
            if self.tasks.get(int(raw_id)).status != "open":
                raise TaskError("already handled")  # a second tap
            match action:
                case "tt_done" | "tt_missed":
                    status = action.removeprefix("tt_")
                    task = self.tasks.set_status(int(raw_id), status, source="telegram")
                    icon = "✅" if status == "done" else "❌"
                    result = f"{icon} {html.escape(task.title)}: {status}."
                case _:
                    task = self.tasks.defer(int(raw_id), source="telegram")
                    result = f"⏭ {html.escape(task.title)}: tomorrow."
        except (TaskError, ValueError):
            await safe_answer(query, "Already handled — see /agenda.")
            return
        if task.repeat_next:
            result += " 🔁 Next one is scheduled."
        await safe_answer(query)
        await query.edit_message_text(result, parse_mode="HTML")

    # --- inbox ---

    def _inbox_message(self) -> tuple[str, InlineKeyboardMarkup | None]:
        items = inbox_items(self.logs.db)
        if not items:
            return "📥 Inbox empty.", None
        item = items[0]
        eid = item["entry_id"]
        text = (
            f"📥 <b>Inbox</b> (1 of {len(items)}, captured {item['date']})\n\n"
            f"{html.escape(item['text'])}"
        )
        keyboard = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("📋 Task", callback_data=f"ib_task:{eid}"),
                    InlineKeyboardButton(
                        "💤 Someday", callback_data=f"ib_someday:{eid}"
                    ),
                ],
                [
                    InlineKeyboardButton("📝 Note", callback_data=f"ib_note:{eid}"),
                    InlineKeyboardButton("🗑 Drop", callback_data=f"ib_drop:{eid}"),
                ],
            ]
        )
        return text, keyboard

    async def cmd_inbox(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if update.effective_user.id != self.allowed_user:
            return
        text, keyboard = self._inbox_message()
        await update.message.reply_text(text, parse_mode="HTML", reply_markup=keyboard)

    async def handle_inbox(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        query = update.callback_query
        action, _, raw_id = query.data.partition(":")
        disposition = action.removeprefix("ib_")
        try:
            result = self.inbox.triage(
                int(raw_id),
                disposition,
                reason="dropped in inbox triage",
                source="telegram",
            )
        except (TaskError, ValueError):
            await safe_answer(query, "Already triaged — showing the next one.")
        else:
            await safe_answer(
                query, f"Now {result}." if disposition != "drop" else "Dropped."
            )
        text, keyboard = self._inbox_message()
        await query.edit_message_text(text, parse_mode="HTML", reply_markup=keyboard)

    # --- weekly review ---

    def review_summary(self) -> str:
        r = weekly_review.build(self.logs.db, self.logs.log_dir, self.tasks.today())
        need = r["needs_a_decision"]
        lines = [
            f"🗓 <b>Weekly review</b> ({r['week']['start']} → {r['week']['end']})",
            "",
            f"✅ Done: {r['wins']['done']['count']}"
            + (
                f" ({r['wins']['closed_with_next_step']} with a next step)"
                if r["wins"]["closed_with_next_step"]
                else ""
            ),
            f"🗑 Let go: {r['let_go']['dropped']['count']} dropped, "
            f"{r['let_go']['missed']['count']} missed",
            "",
            "<b>Needs a decision</b>",
            f"📥 Inbox: {need['inbox']['count']}"
            + (" — /inbox" if need["inbox"]["count"] else ""),
        ]
        if need["stalled_projects"]:
            names = ", ".join(html.escape(p["name"]) for p in need["stalled_projects"])
            lines.append(
                f"⚠️ Stalled projects: {names} — <i>next &lt;project&gt;: &lt;action&gt;</i>"
            )
        for t in need["pushed_again_and_again"]["items"]:
            lines.append(f"🔁 Pushed {t['deferrals']}×: {html.escape(t['text'])}")
        lines.append(
            f"📅 Overdue: {need['overdue']['count']} · undated: {need['undated']['count']} (below)"
        )
        if r["waiting"]["count"]:
            lines.append(f"⏳ Waiting: {r['waiting']['count']} — /waiting")
        if r["legacy_backlog"]:
            lines.append(f"📦 Old backlog: {len(r['legacy_backlog'])} — /backlog")
        return "\n".join(lines)

    def _decisions(self) -> list[Task]:
        today = self.tasks.today().isoformat()
        open_ = [
            t
            for t in TaskStore(self.logs.db).all()
            if t.status == "open" and not t.blocked
        ]
        overdue = sorted(
            (t for t in open_ if t.due and t.due < today), key=lambda t: t.due or ""
        )
        undated = sorted((t for t in open_ if t.due is None), key=lambda t: t.created)
        return overdue + undated

    def _decision_message(self) -> tuple[str, InlineKeyboardMarkup | None]:
        tasks = self._decisions()
        if not tasks:
            return "✅ Nothing overdue or undated.", None
        shown = tasks[:REVIEW_BATCH]
        lines = [f"📅 <b>Overdue & undated</b> ({len(tasks)}; oldest first)", ""]
        rows = []
        for n, t in enumerate(shown, 1):
            when = f"due {t.due}" if t.due else f"since {t.created}"
            lines.append(f"{n}. {html.escape(t.title)} <i>({when})</i>")
            rows.append(
                [
                    InlineKeyboardButton(
                        f"📅 {n} Today", callback_data=f"wr_today:{t.entry_id}"
                    ),
                    InlineKeyboardButton(
                        f"💤 {n}", callback_data=f"wr_someday:{t.entry_id}"
                    ),
                    InlineKeyboardButton(
                        f"🗑 {n}", callback_data=f"wr_drop:{t.entry_id}"
                    ),
                ]
            )
        lines += [
            "",
            "<i>Or: push N to &lt;day&gt; · waiting N on &lt;who&gt; in /agenda</i>",
        ]
        return "\n".join(lines), InlineKeyboardMarkup(rows)

    async def send_review(self, chat_id: int) -> None:
        await self.bot.send_message(
            chat_id=chat_id, text=self.review_summary(), parse_mode="HTML"
        )
        text, keyboard = self._decision_message()
        await self.bot.send_message(
            chat_id=chat_id, text=text, parse_mode="HTML", reply_markup=keyboard
        )

    async def cmd_review(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if update.effective_user.id != self.allowed_user:
            return
        await self.send_review(update.effective_chat.id)

    async def handle_review(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        query = update.callback_query
        action, _, raw_id = query.data.partition(":")
        try:
            tid = int(raw_id)
            match action:
                case "wr_today":
                    self.tasks.reschedule(tid, self.tasks.today(), source="telegram")
                    await safe_answer(query, "On today's agenda.")
                case "wr_someday":
                    self.tasks.set_status(tid, "someday", source="telegram")
                    await safe_answer(query, "Someday.")
                case _:
                    self.tasks.drop(
                        tid, "let go in the weekly review", source="telegram"
                    )
                    await safe_answer(query, "Dropped.")
        except (TaskError, ValueError):
            await safe_answer(query, "Already decided.")
        text, keyboard = self._decision_message()
        await query.edit_message_text(text, parse_mode="HTML", reply_markup=keyboard)
