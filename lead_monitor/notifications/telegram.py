"""Telegram bots: deliver leads and alerts, answer /status /pause /resume (also as buttons).

Two roles, each a TelegramService with its own bot token and chat:
- the customer's bot ("leads"): new leads; also alerts when there is no admin bot;
- the admin (tech support) bot ("admin"): errors, "extension is silent", start / stop, and a copy
  of every lead once the customer's bot has sent it (copy_leads_to).
Under a lead the customer can report a problem: it goes to the admin bot (report_to).
Both answer /status /pause /resume; the pause is shared (one MonitorState).

Leads are delivered from the database (posts with notified_at IS NULL), so nothing is lost
when Telegram is unreachable, and messages are spaced to respect Telegram rate limits.
"""

import asyncio
import logging
import re
from collections import deque
from collections.abc import Awaitable, Callable
from typing import Any

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    BotCommand,
    CallbackQuery,
    CopyTextButton,
    ForceReply,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
)

from lead_monitor.core.models import ExtensionAlert
from lead_monitor.core.state import MonitorState
from lead_monitor.filters.job_details import find_phone
from lead_monitor.filters.keywords import KeywordFile
from lead_monitor.notifications.formatting import (
    ADMIN_HELP_TEXT,
    BOT_COMMANDS,
    BOT_DESCRIPTION,
    BOT_SHORT_DESCRIPTION,
    HELP_TEXT,
    MENU_PAUSE,
    MENU_RESUME,
    MENU_STATUS,
    format_alert,
    format_lead,
    format_report,
    REPORT_REASONS,
    format_status,
    lead_button_text,
)
from lead_monitor.storage.database import Database, StoredPost

log = logging.getLogger(__name__)

SEND_INTERVAL_SECONDS = 1.1  # Telegram: about 1 message per second per chat
DELIVERY_POLL_SECONDS = 30  # also retry pending leads periodically (e.g. after a network error)
NETWORK_ERROR_PAUSE_SECONDS = 30
SILENCE_ALERT_SECONDS = 10 * 60  # extension silent this long while monitoring -> alert
SILENCE_CHECK_SECONDS = 60


REPORT_PREFIX = "report:"  # callback data: "report:<lead id>:<menu | back | other | a key of REPORT_REASONS>"
# The question about "other" carries the lead number: the reply works even after a restart.
REPORT_QUESTION = "✍️ Опишіть проблему з лідом #{} відповіддю на це повідомлення."
REPORT_QUESTION_RE = re.compile(r"Опишіть проблему з лідом #(\d+)")

MENU = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text=MENU_RESUME), KeyboardButton(text=MENU_PAUSE)],
        [KeyboardButton(text=MENU_STATUS)],
    ],
    resize_keyboard=True,
    is_persistent=True,
)


def _lead_markup(lead: dict[str, Any], with_report: bool = False) -> InlineKeyboardMarkup:
    """Buttons under a lead: the post and its author, the phone number to copy, a problem report."""
    buttons = [InlineKeyboardButton(text=lead_button_text(lead), url=lead["post_url"], style="primary")]
    if lead.get("author_profile_url"):
        buttons.append(InlineKeyboardButton(text="👤 Автор", url=lead["author_profile_url"]))
    if phone := find_phone(lead["text"]):
        buttons.append(InlineKeyboardButton(text="📋 Копіювати номер", copy_text=CopyTextButton(text=phone)))
    if with_report:
        buttons.append(InlineKeyboardButton(text="🛠 Проблема", callback_data=f"{REPORT_PREFIX}{lead['id']}:menu"))
    return InlineKeyboardMarkup(inline_keyboard=_pairs(buttons))


def _pairs(buttons: list[InlineKeyboardButton]) -> list[list[InlineKeyboardButton]]:
    """Two buttons in a row, one opposite the other."""
    return [buttons[i:i + 2] for i in range(0, len(buttons), 2)]


def _report_markup(post_id: int) -> InlineKeyboardMarkup:
    """Shown instead of the lead's buttons after "report a problem": what is wrong."""
    choices = [*REPORT_REASONS.items(), ("other", "✍️ Інше"), ("back", "← Назад")]
    buttons = [InlineKeyboardButton(text=t, callback_data=f"{REPORT_PREFIX}{post_id}:{key}") for key, t in choices]
    return InlineKeyboardMarkup(inline_keyboard=_pairs(buttons))


def create_bot(token: str) -> Bot:
    return Bot(
        token,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML, link_preview_is_disabled=True),
    )


class TelegramService:
    def __init__(
        self,
        bot: Any,  # aiogram Bot (or a fake with async send_message in tests)
        chat_id: int | None,
        database: Database,
        state: MonitorState,
        keywords: KeywordFile,
        send_interval: float = SEND_INTERVAL_SECONDS,
        role: str = "leads",  # "leads" (customer's bot) or "admin" (tech support bot)
    ) -> None:
        self.role = role
        self.bot = bot
        self.chat_id = chat_id
        self.database = database
        self.state = state
        self.keywords = keywords
        self.send_interval = send_interval
        self._alerts: asyncio.Queue[str] = asyncio.Queue()
        self._edits: set[int] = set()  # lead ids whose message must be updated (scam verdict)
        self._wake = asyncio.Event()
        self.last_round_failed = False  # True if the last delivery round hit a network error
        # Customer's bot: every lead it sent is copied to this service (the admin bot), if set.
        self.copy_leads_to: TelegramService | None = None
        # Customer's bot: complaints about leads go to this service (the admin bot), if set.
        self.report_to: TelegramService | None = None
        self._copies: deque[dict[str, Any]] = deque()  # admin bot: copies of sent leads, in order
        self._copy_message_ids: dict[int, int] = {}  # admin bot: lead id -> its message in this chat

    # --- inputs from the pipeline / server ---------------------------------------------

    async def notify_lead(self, lead: StoredPost) -> None:
        """Lead handler for the pipeline: the lead is already in the database, just wake up."""
        self._wake.set()

    async def notify_verdict(self, post_id: int) -> None:
        """Scam check finished: the lead message (if already sent) gets edited."""
        self._edits.add(post_id)
        self._wake.set()

    async def notify_alert(self, alert: ExtensionAlert) -> None:
        if alert.kind == "debug":
            return  # a note for the server log only, never for the chat
        await self.queue_text(format_alert(alert))

    async def queue_text(self, text: str) -> None:
        await self._alerts.put(text)
        self._wake.set()

    async def queue_lead_copy(self, lead: dict[str, Any]) -> None:
        """A lead the customer's bot has just sent: the same message goes to this chat too."""
        self._copies.append(lead)
        self._wake.set()

    # --- delivery ---------------------------------------------------------------------------

    async def deliver_once(self) -> int:
        """Sends queued alerts, then pending leads. Returns how many messages were sent."""
        self.last_round_failed = False
        if self.chat_id is None:
            return 0
        sent = 0
        while not self._alerts.empty():
            text = self._alerts.get_nowait()
            if not await self._send(text):
                await self._alerts.put(text)  # keep it for the next round
                self.last_round_failed = True
                return sent
            sent += 1

        while self._copies:
            # Read again: the verdict may have come since the customer's message was sent.
            copy = await asyncio.to_thread(self.database.get_lead, self._copies[0]["id"]) or self._copies[0]
            ok, message = await self._post_lead(copy)
            if ok is None:  # network problem: keep the copy (and the order) for the next round
                self.last_round_failed = True
                return sent
            self._copies.popleft()
            sent += int(ok)
            if ok:
                self._copy_message_ids[copy["id"]] = message.message_id

        if self.role != "leads":
            return sent + await self._deliver_edits()  # no leads of its own, only the copies above

        leads = await asyncio.to_thread(self.database.pending_leads)
        for lead in leads:
            result = await self._send_lead(lead)
            if result is None:  # network problem: retry later
                self.last_round_failed = True
                return sent
            sent += 1
        return sent + await self._deliver_edits()

    async def _deliver_edits(self) -> int:
        """Puts new verdicts into the messages already sent to this chat."""
        sent = 0
        for post_id in sorted(self._edits):
            lead = await asyncio.to_thread(self.database.get_lead, post_id)
            message_id = lead and (
                lead.get("telegram_message_id") if self.role == "leads" else self._copy_message_ids.get(post_id)
            )
            if not message_id:
                self._edits.discard(post_id)  # not sent yet: it will be sent with the verdict
                continue
            if await self._edit_lead(lead, message_id) is None:
                self.last_round_failed = True
                return sent
            self._edits.discard(post_id)
            sent += 1
        return sent

    def _format(self, lead: dict[str, Any]) -> str:
        location = self.keywords.get().found_in_group(lead["text"], "location")
        return format_lead(lead, location=location)

    def _markup(self, lead: dict[str, Any]) -> InlineKeyboardMarkup:
        return _lead_markup(lead, with_report=self._can_report)

    @property
    def _can_report(self) -> bool:
        return self.report_to is not None and self.report_to.chat_id is not None

    async def _edit_lead(self, lead: dict[str, Any], message_id: int) -> bool | None:
        try:
            result = await self._call(
                lambda: self.bot.edit_message_text(
                    text=self._format(lead),
                    chat_id=self.chat_id,
                    message_id=message_id,
                    reply_markup=self._markup(lead),
                )
            )
        except TelegramBadRequest as err:
            # e.g. "message is not modified" or the message was deleted — nothing to retry.
            log.info("Lead #%d message not edited: %s", lead["id"], err)
            return False
        return None if result is None else True

    async def _post_lead(self, lead: dict[str, Any]) -> tuple[bool | None, Any]:
        """Sends the lead message to this chat; a plain short one if Telegram rejects the formatted one.

        Returns (True, message) when sent, (None, None) on a network problem (retry later),
        (False, None) when Telegram rejected both messages (retrying will not help).
        """
        markup = self._markup(lead)
        try:
            message = await self._call(
                lambda: self.bot.send_message(self.chat_id, self._format(lead), reply_markup=markup)
            )
        except TelegramBadRequest as err:
            # The formatted message is broken: send a plain short one instead, so the lead is not lost.
            log.error("Telegram rejected lead #%d: %s — sending a plain message", lead["id"], err)
            plain = f"🔥 Новий офер (скорочено)\n\n{lead['text'][:1500]}\n\n{lead['post_url']}"
            try:
                message = await self._call(lambda: self.bot.send_message(self.chat_id, plain, parse_mode=None))
            except TelegramBadRequest as err2:
                log.error("Telegram rejected the plain message for lead #%d too: %s", lead["id"], err2)
                return False, None
        return (None, None) if message is None else (True, message)

    async def _send_lead(self, lead: dict[str, Any]) -> bool | None:
        ok, message = await self._post_lead(lead)
        if ok is None:
            return None
        await asyncio.to_thread(self.database.mark_notified, lead["id"], message.message_id if ok else None)
        if ok:
            log.info("Lead #%d sent to Telegram", lead["id"])
            if self.copy_leads_to is not None:
                await self.copy_leads_to.queue_lead_copy(lead)
        return ok

    async def _send(self, text: str) -> bool:
        try:
            return await self._call(lambda: self.bot.send_message(self.chat_id, text)) is not None
        except TelegramBadRequest as err:
            log.error("Telegram rejected a message: %s", err)
            return True  # drop it

    async def _call(self, request: Callable[[], Awaitable[Any]]) -> Any | None:
        """Runs a Telegram request with rate limiting. None = temporary failure."""
        for _attempt in range(3):
            try:
                result = await request()
                await asyncio.sleep(self.send_interval)
                return result
            except TelegramRetryAfter as err:
                log.warning("Telegram asks to wait %s s", err.retry_after)
                await asyncio.sleep(err.retry_after + 1)
            except TelegramBadRequest:
                raise
            except TelegramForbiddenError:
                log.error("The bot was blocked or cannot write to chat %s — press Start in the bot", self.chat_id)
                return None
            except Exception as err:  # network errors, Telegram down
                log.warning("Telegram is unreachable: %s", err)
                return None
        return None

    @property
    def chat_id_setting(self) -> str:
        return "ADMIN_CHAT_ID" if self.role == "admin" else "TELEGRAM_CHAT_ID"

    async def run_delivery(self) -> None:
        if self.chat_id is None:
            log.warning("%s is not set — nothing is sent by this bot. Send /start to it.", self.chat_id_setting)
        while True:
            self._wake.clear()
            await self.deliver_once()
            if self.last_round_failed:
                await asyncio.sleep(NETWORK_ERROR_PAUSE_SECONDS)
                continue
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=DELIVERY_POLL_SECONDS)
            except TimeoutError:
                pass

    # --- "extension is silent" watch -------------------------------------------------------

    async def check_silence(self) -> None:
        state = self.state
        silent = state.seconds_since_seen()
        if state.silence_reported and silent is not None and silent < SILENCE_CHECK_SECONDS * 2:
            state.silence_reported = False
            await self.queue_text("✅ Розширення знову на зв'язку, моніторинг триває.")
        elif (
            state.extension_running
            and not state.silence_reported
            and silent is not None
            and silent > SILENCE_ALERT_SECONDS
        ):
            state.silence_reported = True
            await self.queue_text(
                f"⚠️ Розширення не виходить на зв'язок {int(silent // 60)} хв.\n"
                "Перевірте, що Chrome відкритий, а ПК не спить."
            )

    async def run_silence_watch(self) -> None:
        while True:
            await asyncio.sleep(SILENCE_CHECK_SECONDS)
            await self.check_silence()

    # --- problem reports and the bot's profile ------------------------------------------------------------

    async def report_lead(self, lead: dict[str, Any], reason: str) -> None:
        """Sends the customer's complaint to the tech support bot."""
        log.info("Lead #%d: the customer reports a problem", lead["id"])
        await self.report_to.queue_text(format_report(lead, reason))

    async def _on_report_button(self, query: CallbackQuery) -> None:
        """Opens / closes the list of problems, or sends the chosen one."""
        post_id, _, choice = query.data.removeprefix(REPORT_PREFIX).partition(":")
        lead = await asyncio.to_thread(self.database.get_lead, int(post_id)) if post_id.isdecimal() else None
        if lead is None or choice not in {"menu", "back", "other", *REPORT_REASONS}:
            await query.answer("Ця кнопка вже не працює")
            return
        chat_id = query.message.chat.id
        markup = _report_markup(lead["id"]) if choice == "menu" else self._markup(lead)
        if choice in REPORT_REASONS:
            await self.report_lead(lead, REPORT_REASONS[choice])
            await query.answer("🛠 Надіслано в техпідтримку. Дякую!")
        else:
            await query.answer()
        try:
            await query.bot.edit_message_reply_markup(
                chat_id=chat_id, message_id=query.message.message_id, reply_markup=markup
            )
        except TelegramBadRequest as err:  # e.g. pressed twice: "message is not modified"
            log.info("Lead #%d buttons not changed: %s", lead["id"], err)
        if choice == "other":
            await query.bot.send_message(
                chat_id,
                REPORT_QUESTION.format(lead["id"]),
                reply_markup=ForceReply(input_field_placeholder="Що не так з дописом?"),
            )

    async def setup_profile(self) -> None:
        """The "/" menu and the texts of the bot's profile. Cosmetic: a failure is only logged."""
        try:
            await self.bot.set_my_commands(
                [BotCommand(command=name, description=text) for name, text in BOT_COMMANDS.items()]
            )
            if self.role == "leads":
                await self.bot.set_my_description(BOT_DESCRIPTION)
                await self.bot.set_my_short_description(BOT_SHORT_DESCRIPTION)
        except Exception as err:
            log.warning("Bot menu / description not updated: %s", err)

    # --- commands -----------------------------------------------------------------------------

    def _authorized(self, message: Any) -> bool:
        if self.chat_id is not None and message.chat.id == self.chat_id:
            return True
        log.warning("Ignored a message from unknown chat %s (%s bot)", message.chat.id, self.role)
        return False

    def router(self) -> Router:
        router = Router(name=f"lead_monitor_{self.role}")
        help_text = ADMIN_HELP_TEXT if self.role == "admin" else HELP_TEXT

        @router.message(CommandStart())
        @router.message(Command("help"))
        async def on_start(message: Message) -> None:
            if self.chat_id is None:
                await message.answer(
                    f"Ваш chat ID: <code>{message.chat.id}</code>\n"
                    f"Впишіть його в .env як {self.chat_id_setting} і перезапустіть програму."
                )
                return
            if self._authorized(message):
                await message.answer(help_text, reply_markup=MENU)

        @router.callback_query(F.data.startswith(REPORT_PREFIX))
        async def on_report(query: CallbackQuery) -> None:
            if not self._can_report or query.message is None or not self._authorized(query.message):
                await query.answer()
                return
            await self._on_report_button(query)

        @router.message(F.reply_to_message.text.regexp(REPORT_QUESTION_RE, mode="search").as_("question"), F.text)
        async def on_report_text(message: Message, question: re.Match[str]) -> None:
            if not self._can_report or not self._authorized(message):
                return
            lead = await asyncio.to_thread(self.database.get_lead, int(question.group(1)))
            if lead is not None:
                await self.report_lead(lead, message.text)
                await message.answer("🛠 Надіслано в техпідтримку. Дякую!", reply_markup=MENU)

        @router.message(Command("status"))
        @router.message(F.text == MENU_STATUS)
        async def on_status(message: Message) -> None:
            if not self._authorized(message):
                return
            stats = await asyncio.to_thread(self.database.stats)
            keyword_filter = self.keywords.get()
            await message.answer(
                format_status(self.state, stats, (len(keyword_filter.include), len(keyword_filter.exclude))),
                reply_markup=MENU,
            )

        @router.message(Command("pause"))
        @router.message(F.text == MENU_PAUSE)
        async def on_pause(message: Message) -> None:
            if not self._authorized(message):
                return
            self.state.paused = True
            log.info("Monitoring paused from Telegram (%s bot)", self.role)
            await message.answer(
                "⏸ <b>Пауза</b>\nНових лідів не буде, доки не натиснете «▶️ Старт».", reply_markup=MENU
            )

        @router.message(Command("resume"))
        @router.message(F.text == MENU_RESUME)
        async def on_resume(message: Message) -> None:
            if not self._authorized(message):
                return
            self.state.paused = False
            log.info("Monitoring resumed from Telegram (%s bot)", self.role)
            await message.answer("▶️ <b>Моніторинг працює</b>\nНові ліди приходитимуть сюди.", reply_markup=MENU)

        return router

    async def run_polling(self) -> None:
        await self.setup_profile()
        dispatcher = Dispatcher()
        dispatcher.include_router(self.router())
        await dispatcher.start_polling(self.bot, handle_signals=False, close_bot_session=False)
