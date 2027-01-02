"""The whole program in one process: extension API server + pipeline + Telegram bot.

Run: `python -m lead_monitor` (or scripts\\start_server.ps1). Stop: Ctrl+C.
"""

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable

from aiohttp import web

from lead_monitor.core.config import BASE_DIR, Settings, get_settings
from lead_monitor.core.log_setup import setup_logging
from lead_monitor.core.models import ExtensionAlert, FacebookPost
from lead_monitor.core.state import MonitorState
from lead_monitor.filters.keywords import KeywordFile
from lead_monitor.pipeline import PostProcessor, log_lead
from lead_monitor.scam.rules import ScamRules
from lead_monitor.scam.service import ScamChecker
from lead_monitor.server.extension_api import HOST, create_app, log_alert_sink, port_is_free
from lead_monitor.storage.database import Database

log = logging.getLogger(__name__)

RESTART_DELAY_SECONDS = 30
MAX_RESTART_DELAY_SECONDS = 15 * 60
STABLE_RUN_SECONDS = 10 * 60  # a task that ran this long counts as healthy again


def restart_delay(attempt: int, error: BaseException) -> float:
    """Exponential backoff (30 s, 60 s, 120 s ... 15 min); never shorter than Telegram's retry_after.

    Restarting sooner than Telegram asks only extends its flood ban.
    """
    delay = min(RESTART_DELAY_SECONDS * 2 ** max(0, attempt - 1), MAX_RESTART_DELAY_SECONDS)
    retry_after = getattr(error, "retry_after", None)
    if isinstance(retry_after, (int, float)):
        delay = max(delay, retry_after + 5)
    return delay


async def supervise(name: str, task: Callable[[], Awaitable[None]]) -> None:
    """Keeps a background task alive: logs a crash and restarts it with growing pauses."""
    attempt = 0
    while True:
        started = time.monotonic()
        try:
            await task()
            return
        except asyncio.CancelledError:
            raise
        except Exception as error:
            if time.monotonic() - started > STABLE_RUN_SECONDS:
                attempt = 0
            attempt += 1
            delay = restart_delay(attempt, error)
            log.error("%s failed (%s) — restarting in %d s", name, error, delay)
            log.debug("Details of the %s failure", name, exc_info=True)
            await asyncio.sleep(delay)


def _parse_chat_id(value: str | None, name: str = "TELEGRAM_CHAT_ID") -> int | None:
    if not value:
        return None
    try:
        return int(value)
    except ValueError:
        log.error("%s must be a number, got %r — this bot sends nothing", name, value)
        return None


def _admin_token(settings: Settings) -> str | None:
    """The admin bot token, if set and different from the customer's bot."""
    if settings.admin_bot_token is None:
        return None
    token = settings.admin_bot_token.get_secret_value()
    customer = settings.telegram_bot_token.get_secret_value() if settings.telegram_bot_token else None
    if token == customer:
        log.error("ADMIN_BOT_TOKEN is the customer's bot — create a separate bot in @BotFather. Ignored.")
        return None
    return token


async def run(settings: Settings) -> None:
    database = Database(settings.database_path)
    keywords = KeywordFile(settings.keywords_path)
    keywords.get()  # log the loaded keywords at startup
    state = MonitorState(
        night_start_hour=settings.night_pause_start_hour, night_end_hour=settings.night_pause_end_hour,
    )
    if state.night_start_hour is not None and state.night_end_hour is not None:
        log.info("Night pause: %02d:00-%02d:00 (server time)", state.night_start_hour, state.night_end_hour)
    log.info("Database: %s | %s", settings.database_path, database.stats())

    telegram = None
    admin = None
    bots = []
    if settings.telegram_bot_token is not None:
        from lead_monitor.notifications.telegram import TelegramService, create_bot

        bots.append(create_bot(settings.telegram_bot_token.get_secret_value()))
        telegram = TelegramService(bots[-1], _parse_chat_id(settings.telegram_chat_id), database, state, keywords)
    else:
        log.warning("TELEGRAM_BOT_TOKEN is not set — leads are only saved and logged")
    admin_token = _admin_token(settings)
    if admin_token is not None:
        from lead_monitor.notifications.telegram import TelegramService, create_bot

        bots.append(create_bot(admin_token))
        admin_chat = _parse_chat_id(settings.admin_chat_id, "ADMIN_CHAT_ID")
        admin = TelegramService(bots[-1], admin_chat, database, state, keywords, role="admin")
        log.info("Admin bot: errors and technical messages go there, the customer's chat gets leads only")
        if telegram is not None:
            telegram.report_to = admin
        if telegram is not None and settings.admin_copy_leads:
            telegram.copy_leads_to = admin
            log.info("Admin bot: also gets a copy of every lead (ADMIN_COPY_LEADS)")
    # Errors, "extension is silent", start / stop: to the admin bot, else to the customer's chat.
    alerts = admin or telegram

    scam_rules = ScamRules.load(BASE_DIR / "config" / "scam_rules.toml")
    # The admin bot's copies of leads get the verdict too, not only the customer's messages.
    verdict_handlers = [s.notify_verdict for s in (telegram, telegram and telegram.copy_leads_to) if s]
    scam = ScamChecker(database, scam_rules, verdict_handlers)
    # Order matters: the scam check runs first, so a ready verdict goes into the first message.
    handlers = [log_lead, scam.on_new_lead] + ([telegram.notify_lead] if telegram else [])
    processor = PostProcessor(
        database, keywords, handlers,
        max_age_hours=settings.lead_max_age_hours, min_day_rate=settings.min_day_rate,
    )

    async def posts_sink(posts: list[FacebookPost]) -> list[str]:
        state.last_posts_at = time.time()
        await processor.handle_posts(posts)
        return processor.needs_full_text(posts)

    async def alert_sink(alert: ExtensionAlert) -> None:
        await log_alert_sink(alert)
        if alert.kind == "started":
            state.extension_running = True
            state.silence_reported = False
        elif alert.stopped:
            state.extension_running = False
        if alerts:
            await alerts.notify_alert(alert)

    app = create_app(
        settings.extension_token.get_secret_value(),
        sink=posts_sink,
        alert_sink=alert_sink,
        state=state,
        scam_checker=scam,
    )
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    await web.TCPSite(runner, HOST, settings.extension_port).start()
    log.info("Extension server listening on http://%s:%d", HOST, settings.extension_port)

    tasks = [supervise("Scam check expiry", scam.run_expiry)]
    for service in (telegram, admin):
        if service is None:
            continue
        name = "Telegram" if service is telegram else "Admin bot"
        tasks += [
            supervise(f"{name} polling", service.run_polling),
            supervise(f"{name} delivery", service.run_delivery),
        ]
        log.info("%s started", name)
    if alerts:
        tasks.append(supervise("Silence watch", alerts.run_silence_watch))
    try:
        await asyncio.gather(*tasks)  # runs until Ctrl+C
    finally:
        await runner.cleanup()
        for bot in bots:
            await bot.session.close()
        database.close()
        log.info("Stopped")


def main() -> int:
    settings = get_settings()
    setup_logging(settings)
    if settings.extension_token is None:
        log.error("EXTENSION_TOKEN is not set in .env — refusing to start")
        return 1
    if not port_is_free(settings.extension_port):
        log.error(
            "Port %d is already in use — the program is probably already running in another "
            "terminal window. Close it first or keep using it.",
            settings.extension_port,
        )
        return 1
    try:
        asyncio.run(run(settings))
    except KeyboardInterrupt:
        log.info("Stopped by Ctrl+C")
    return 0
