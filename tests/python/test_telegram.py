"""Tests for Telegram formatting and delivery (no network: the bot is a fake)."""

import asyncio
import re
import time
from datetime import UTC, datetime
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from aiogram import Bot, Dispatcher
from aiogram.exceptions import TelegramBadRequest

from lead_monitor.core.models import ExtensionAlert, FacebookPost
from lead_monitor.core.state import MonitorState
from lead_monitor.filters.keywords import KeywordFile, KeywordMatch
from lead_monitor.notifications import telegram as telegram_module
from lead_monitor.notifications.formatting import (
    MAX_TEXT_CHARS,
    format_alert,
    format_lead,
    format_report,
    format_status,
    lead_button_text,
    lead_title,
)
from lead_monitor.notifications.telegram import TelegramService
from lead_monitor.storage.database import Database

CHAT_ID = 111

LEAD = {
    "id": 1,
    "group_id": "g1",
    "group_name": "Fire <Stoppers> & Co",
    "author_name": "Ivan",
    "author_profile_url": "https://www.facebook.com/profile.php?id=7&x=1",
    "post_url": "https://www.facebook.com/groups/g1/posts/9/",
    "text": "Need <b>fire stoppers</b> & sprayers",
    "matched_keywords": ["fire stop*"],
}


# --- formatting --------------------------------------------------------------------------


def test_lead_message_is_html_escaped() -> None:
    text = format_lead(LEAD)
    assert "Fire &lt;Stoppers&gt; &amp; Co" in text
    assert "Need &lt;b&gt;fire stoppers&lt;/b&gt; &amp; sprayers" in text
    assert '<a href="https://www.facebook.com/profile.php?id=7&amp;x=1">Ivan</a>' in text
    assert lead_button_text(LEAD) == "🔗 Відкрити допис"


def test_message_has_separate_lines() -> None:
    lead = {
        **LEAD,
        "text": "MKA require 2 fire stoppers for a project in Greenwich.\nStart date - ASAP.\n£27.50 per hour",
        "posted_at": "2026-11-24T13:40:00+00:00",
    }
    now = datetime(2026, 11, 24, 17, 40, tzinfo=UTC)
    lines = format_lead(lead, location=["Greenwich"], now=now).split("\n")
    assert lines[0] == "🔥 <b>MKA require 2 fire stoppers for a project in Greenwich.</b>"
    assert lines[2:5] == [
        "💷 <b>Оплата:</b> £27.50 per hour",
        "📍 <b>Місце:</b> Greenwich",
        "📞 <b>Контакт:</b> не вказано — напишіть автору",
    ]
    published = lines.index("🕒 <b>Опубліковано:</b> 4 год тому (24.11 13:40)")
    assert lines[published + 1].startswith("🔎 <b>Знайдено:</b> ")
    assert "ℹ️ <b>Додатково:</b>" in lines and "• Start date - ASAP" in lines
    assert "👥 <b>Група:</b> Fire &lt;Stoppers&gt; &amp; Co" in lines
    assert "<blockquote expandable>MKA require" in "\n".join(lines)
    assert lines[-1].endswith("</blockquote>")


def test_title_from_short_first_line() -> None:
    assert lead_title("Linsco Recruitment\nFire Door Installers required in Watford") == (
        "Linsco Recruitment — Fire Door Installers required in Watford"
    )
    assert lead_title("x" * 200).endswith("…")
    assert lead_title("   ") == "Вакансія"


def test_anonymous_lead_and_unknown_date() -> None:
    text = format_lead({**LEAD, "author_name": None, "author_profile_url": None, "matched_keywords": []})
    assert "👤 <b>Автор:</b> Анонімно" in text
    assert "🕒 <b>Опубліковано:</b> невідомо (Facebook не показав)" in text
    assert "🔎 <b>Знайдено:</b> " in text  # always there
    assert "📞 <b>Контакт:</b> не вказано — напишіть автору" in text


def test_fallback_link_is_explained() -> None:
    lead = {**LEAD, "post_url": "https://www.facebook.com/groups/g1/?flm_post=abc"}
    assert "Посилання на сам допис не знайдено" in format_lead(lead)
    assert lead_button_text(lead) == "🔗 Відкрити групу"


def test_long_text_is_truncated() -> None:
    text = format_lead({**LEAD, "text": "x" * (MAX_TEXT_CHARS + 500)})
    assert len(text) < 4096
    assert text.endswith("…</blockquote>")


def test_alert_text() -> None:
    alert = ExtensionAlert(kind="checkpoint", message="Facebook checkpoint", stopped=True)
    assert format_alert(alert) == "⛔ Facebook checkpoint\n<i>Моніторинг зупинено.</i>"
    manual = ExtensionAlert(kind="stopped", message="Stopped by user", stopped=True)
    assert format_alert(manual) == "⏹ Stopped by user"


def test_status_text() -> None:
    state = MonitorState(paused=True)
    stats = {"total": 10, "leads": 3, "duplicates": 1, "groups": 2}
    text = format_status(state, stats, (0, 0))
    assert "пауза" in text and "10 дописів, 3 лідів" in text and "вимкнено" in text
    state = MonitorState(extension_running=True, last_seen=time.time() - 30)
    assert "працює" in format_status(state, stats, (5, 1))
    assert "30 с тому" in format_status(state, stats, (5, 1))
    hour = time.localtime().tm_hour
    night = MonitorState(extension_running=True, night_start_hour=hour, night_end_hour=(hour + 1) % 24)
    assert f"нічна пауза до {(hour + 1) % 24:02d}:00" in format_status(night, stats, (5, 1))


# --- delivery ------------------------------------------------------------------------------


class FakeBot:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self.fail_with: Exception | None = None
        self.reject_html = False  # Telegram rejects formatted (HTML) messages only

    async def send_message(self, chat_id: int, text: str, reply_markup: Any = None, **kwargs: Any) -> Any:
        if self.fail_with is not None:
            raise self.fail_with
        if self.reject_html and kwargs.get("parse_mode", "HTML") is not None:
            raise TelegramBadRequest(method=None, message="Bad Request: message is too long")
        self.sent.append({"chat_id": chat_id, "text": text, "markup": reply_markup, **kwargs})
        return SimpleNamespace(message_id=1000 + len(self.sent))


@pytest.fixture
def service(tmp_path: Path) -> Iterator[tuple[TelegramService, FakeBot, Database]]:
    db = Database(tmp_path / "monitor.db")
    bot = FakeBot()
    svc = TelegramService(bot, CHAT_ID, db, MonitorState(), KeywordFile(tmp_path / "kw.txt"), send_interval=0)
    yield svc, bot, db
    db.close()


def add_lead(db: Database, n: int, is_lead: bool = True) -> None:
    post = FacebookPost(
        group_id="g1",
        post_url=f"https://www.facebook.com/groups/g1/posts/{n}/",
        author_name=f"A{n}",
        text=f"lead text {n}",
    )
    stored = db.add_post(post, KeywordMatch(is_lead=is_lead, matched=["kw"] if is_lead else []))
    if is_lead:  # as the scam checker does right after saving
        db.set_scam_result(stored.id, "pending", [], [])


def test_pending_leads_are_sent_once_in_order(service) -> None:
    svc, bot, db = service
    add_lead(db, 1)
    add_lead(db, 2, is_lead=False)
    add_lead(db, 3)
    assert asyncio.run(svc.deliver_once()) == 2
    assert ["lead text 1" in m["text"] for m in bot.sent] == [True, False]
    assert "lead text 3" in bot.sent[1]["text"]
    assert all(m["chat_id"] == CHAT_ID for m in bot.sent)
    assert bot.sent[0]["markup"].inline_keyboard[0][0].url.endswith("/posts/1/")
    # Already delivered -> nothing on the next round.
    assert asyncio.run(svc.deliver_once()) == 0
    assert db.pending_leads() == []


def test_network_error_keeps_leads_for_later(service) -> None:
    svc, bot, db = service
    add_lead(db, 1)
    bot.fail_with = ConnectionError("no internet")
    assert asyncio.run(svc.deliver_once()) == 0
    assert svc.last_round_failed
    assert len(db.pending_leads()) == 1

    bot.fail_with = None  # internet is back
    assert asyncio.run(svc.deliver_once()) == 1
    assert not svc.last_round_failed


def test_rejected_lead_is_sent_as_a_plain_message_not_lost(service) -> None:
    svc, bot, db = service
    add_lead(db, 1)
    bot.reject_html = True
    assert asyncio.run(svc.deliver_once()) == 1
    assert db.pending_leads() == []
    assert "lead text 1" in bot.sent[0]["text"]
    assert "https://www.facebook.com/groups/g1/posts/1/" in bot.sent[0]["text"]


def test_long_post_fits_telegram_limit() -> None:
    long_lead = {**LEAD, "text": ("Fire stoppers & fitters needed <now> in London. " * 200)}
    message = format_lead(long_lead)
    assert len(message) <= 4096
    assert message.rstrip().endswith("…</blockquote>")
    assert "&am…" not in message and "&a…" not in message  # an HTML entity is never cut


def test_rejected_message_is_skipped_not_retried_forever(service) -> None:
    svc, bot, db = service
    add_lead(db, 1)
    bot.fail_with = TelegramBadRequest(method=None, message="Bad Request: can't parse entities")
    asyncio.run(svc.deliver_once())
    assert db.pending_leads() == []


def test_alerts_go_before_leads(service) -> None:
    svc, bot, db = service
    add_lead(db, 1)

    async def scenario() -> None:
        await svc.notify_alert(ExtensionAlert(kind="checkpoint", message="Checkpoint!", stopped=True))
        await svc.deliver_once()

    asyncio.run(scenario())
    assert bot.sent[0]["text"].startswith("⛔ Checkpoint!")
    assert "lead text 1" in bot.sent[1]["text"]


def test_debug_notes_never_reach_the_chat(service) -> None:
    svc, bot, _db = service

    async def scenario() -> None:
        await svc.notify_alert(ExtensionAlert(kind="debug", message='клік по кнопці "See more" відкрив /reel/1'))
        await svc.deliver_once()

    asyncio.run(scenario())
    assert bot.sent == []


def test_admin_bot_gets_alerts_but_never_leads(tmp_path: Path) -> None:
    db = Database(tmp_path / "monitor.db")
    bot = FakeBot()
    admin = TelegramService(
        bot, 222, db, MonitorState(), KeywordFile(tmp_path / "kw.txt"), send_interval=0, role="admin",
    )
    add_lead(db, 1)

    async def scenario() -> None:
        await admin.notify_alert(ExtensionAlert(kind="no_feed", message="не видно стрічки постів"))
        await admin.deliver_once()

    asyncio.run(scenario())
    assert [m["chat_id"] for m in bot.sent] == [222]
    assert "не видно стрічки" in bot.sent[0]["text"]
    assert len(db.pending_leads()) == 1  # left for the customer's bot
    db.close()


def test_without_chat_id_nothing_is_sent_and_leads_wait(tmp_path: Path) -> None:
    db = Database(tmp_path / "monitor.db")
    bot = FakeBot()
    svc = TelegramService(bot, None, db, MonitorState(), KeywordFile(tmp_path / "kw.txt"), send_interval=0)
    add_lead(db, 1)
    assert asyncio.run(svc.deliver_once()) == 0
    assert bot.sent == [] and len(db.pending_leads()) == 1
    db.close()


def test_silence_alert_and_recovery(service, monkeypatch: pytest.MonkeyPatch) -> None:
    svc, bot, _db = service
    state = svc.state
    state.extension_running = True
    state.last_seen = time.time() - telegram_module.SILENCE_ALERT_SECONDS - 60

    async def scenario() -> None:
        await svc.check_silence()
        await svc.check_silence()  # reported only once
        await svc.deliver_once()
        state.touch()  # the extension is back
        await svc.check_silence()
        await svc.deliver_once()

    asyncio.run(scenario())
    assert len(bot.sent) == 2
    assert "не виходить на зв'язок" in bot.sent[0]["text"]
    assert "знову на зв'язку" in bot.sent[1]["text"]


def test_no_silence_alert_when_monitoring_is_stopped(service) -> None:
    svc, bot, _db = service
    svc.state.extension_running = False
    svc.state.last_seen = time.time() - 10_000
    asyncio.run(svc.check_silence())
    asyncio.run(svc.deliver_once())
    assert bot.sent == []


def test_real_bot_object_can_be_created() -> None:
    """Catches wrong aiogram arguments (no network: the bot is only constructed)."""
    bot = telegram_module.create_bot("123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi")
    assert bot.default.parse_mode == "HTML"
    asyncio.run(bot.session.close())


def test_lead_message_shows_pay() -> None:
    lead = {**LEAD, "text": "Fire stopper required in Moorgate\n9hrs paid\nContract rate £25/h"}
    assert "💷 <b>Оплата:</b> £25/h" in format_lead(lead)  # exactly as in the post
    no_pay = {**LEAD, "text": "Fire stopper required in Moorgate, rate negotiable"}
    assert "💷 <b>Оплата:</b> Оплата не вказана" not in format_lead(no_pay)
    assert "💷 <b>Оплата:</b> не вказана" in format_lead(no_pay)


def test_message_shows_how_fast_the_post_was_found() -> None:
    now = datetime(2026, 11, 24, 19, 10, tzinfo=UTC)
    lead = {**LEAD, "posted_at": "2026-11-24T19:03:00+00:00", "saved_at": "2026-11-24T19:05:10+00:00"}
    text = format_lead(lead, now=now)
    assert "🕒 <b>Опубліковано:</b> 7 хв тому (24.11 19:03)" in text
    assert "🔎 <b>Знайдено:</b> 24.11 19:05 (через 2 хв після публікації)" in text
    old = {**LEAD, "posted_at": "2026-11-20T10:00:00+00:00", "saved_at": "2026-11-24T19:05:10+00:00"}
    assert "🔎 <b>Знайдено:</b> 24.11 19:05\n" in format_lead(old, now=now)  # no "after", still the time
    unknown = {**LEAD, "saved_at": "2026-11-24T19:05:10+00:00"}
    assert "🔎 <b>Знайдено:</b> 24.11 19:05" in format_lead(unknown, now=now)


def test_hidden_time_is_bounded_by_the_previous_check() -> None:
    # real case (01.12.2026): Facebook showed no time, the bot wrote only "невідомо"
    now = datetime(2026, 12, 1, 17, 53, tzinfo=UTC)
    lead = {**LEAD, "posted_at": None, "posted_after": "2026-12-01T17:45:00+00:00",
            "saved_at": "2026-12-01T17:52:10+00:00"}
    text = format_lead(lead, now=now)
    assert "🕒 <b>Опубліковано:</b> 01.12 між 17:45 і 17:52 (точний час Facebook не показав)" in text
    assert "🔎 <b>Знайдено:</b> 01.12 17:52 (не пізніше ніж через 7 хв після публікації)" in text
    real = {**lead, "posted_at": "2026-12-01T17:50:00+00:00"}  # the real time wins
    assert "через 2 хв після публікації" in format_lead(real, now=now)


def test_admin_bot_gets_a_copy_of_every_lead_after_the_customer(tmp_path: Path) -> None:
    db = Database(tmp_path / "monitor.db")
    keywords = KeywordFile(tmp_path / "kw.txt")
    customer_bot, admin_bot = FakeBot(), FakeBot()
    customer = TelegramService(customer_bot, CHAT_ID, db, MonitorState(), keywords, send_interval=0)
    admin = TelegramService(admin_bot, 222, db, MonitorState(), keywords, send_interval=0, role="admin")
    customer.copy_leads_to = admin
    add_lead(db, 1)
    add_lead(db, 2)

    async def scenario() -> None:
        await admin.deliver_once()  # nothing sent to the customer yet: no copies
        assert admin_bot.sent == []
        await customer.deliver_once()
        admin_bot.fail_with = ConnectionError("no internet")
        await admin.deliver_once()  # the copies wait, nothing lost
        assert admin.last_round_failed and admin_bot.sent == []
        admin_bot.fail_with = None
        await admin.deliver_once()

    asyncio.run(scenario())
    assert [m["text"] for m in admin_bot.sent] == [m["text"] for m in customer_bot.sent]  # the same messages
    assert ["lead text 1" in admin_bot.sent[0]["text"], "lead text 2" in admin_bot.sent[1]["text"]] == [True, True]
    assert all(m["chat_id"] == 222 for m in admin_bot.sent)
    assert admin_bot.sent[0]["markup"].inline_keyboard[0][0].url.endswith("/posts/1/")
    assert db.pending_leads() == []  # the copy never makes a lead pending again
    db.close()


def test_without_the_copy_setting_the_admin_bot_gets_no_leads(tmp_path: Path) -> None:
    db = Database(tmp_path / "monitor.db")
    keywords = KeywordFile(tmp_path / "kw.txt")
    customer_bot, admin_bot = FakeBot(), FakeBot()
    customer = TelegramService(customer_bot, CHAT_ID, db, MonitorState(), keywords, send_interval=0)
    admin = TelegramService(admin_bot, 222, db, MonitorState(), keywords, send_interval=0, role="admin")
    add_lead(db, 1)

    async def scenario() -> None:
        await customer.deliver_once()
        await admin.deliver_once()

    asyncio.run(scenario())
    assert len(customer_bot.sent) == 1 and admin_bot.sent == []
    db.close()


# --- buttons ---------------------------------------------------------------------------------


def buttons(lead: dict[str, Any], **kwargs: Any) -> list[list[Any]]:
    return telegram_module._lead_markup(lead, **kwargs).inline_keyboard


def test_lead_buttons() -> None:
    lead = {**LEAD, "text": "Fire stopper needed, jobs@mka-ltd.com, call +44 (0) 7700 900194"}
    links, (phone, report) = buttons(lead, with_report=True)
    assert [b.text for b in links] == ["🔗 Відкрити допис", "👤 Автор"]
    assert phone.copy_text.text == "+44 (0) 7700 900194"
    assert report.callback_data == "report:1:menu"
    assert len(buttons(lead)) == 2
    anonymous = {**LEAD, "author_profile_url": None, "text": "dm me"}
    assert [len(row) for row in buttons(anonymous)] == [1]


def feed(svc: TelegramService, chat_id: int, **event: Any) -> list[Any]:
    """Runs a real aiogram update through the router; returns the requests the bot made."""
    requests: list[Any] = []

    class RecordingBot(Bot):
        async def __call__(self, method: Any, request_timeout: int | None = None) -> Any:
            requests.append(method)
            return True

    chat = {"id": chat_id, "type": "private"}
    user = {"id": 5, "is_bot": False, "first_name": "V"}
    message = {"message_id": 1, "date": 0, "chat": chat, "from": user, "text": event.get("text", "x")}
    if "reply_to" in event:
        message["reply_to_message"] = {"message_id": 2, "date": 0, "chat": chat, "text": event["reply_to"]}
    if "data" in event:
        update = {"callback_query": {"id": "1", "from": user, "chat_instance": "1", "data": event["data"], "message": message}}
    else:
        update = {"message": message}

    async def scenario() -> None:
        bot = RecordingBot("123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi")
        dispatcher = Dispatcher()
        dispatcher.include_router(svc.router())
        await dispatcher.feed_raw_update(bot, {"update_id": 1, **update})
        await bot.session.close()

    asyncio.run(scenario())
    return requests


def test_menu_buttons_work_like_commands(service) -> None:
    svc, _bot, _db = service
    [answer] = feed(svc, CHAT_ID, text="📊 Статус")
    assert "📊 <b>Статус</b>" in answer.text and answer.reply_markup is telegram_module.MENU
    feed(svc, CHAT_ID, text="⏸ Пауза")
    assert svc.state.paused
    feed(svc, CHAT_ID, text="▶️ Старт")
    assert not svc.state.paused
    assert feed(svc, 999, text="⏸ Пауза") == [] and not svc.state.paused  # a stranger


def test_profile_texts_fit_telegram_limits_and_failures_are_harmless(service) -> None:
    svc, _bot, _db = service
    assert len(telegram_module.BOT_DESCRIPTION) <= 512
    assert len(telegram_module.BOT_SHORT_DESCRIPTION) <= 120
    asyncio.run(svc.setup_profile())  # the fake bot has no such methods: only a warning


def test_problem_report_goes_to_the_admin_bot(service, tmp_path: Path) -> None:
    svc, bot, db = service
    admin_bot = FakeBot()
    admin = TelegramService(admin_bot, 222, db, MonitorState(), svc.keywords, send_interval=0, role="admin")
    add_lead(db, 1)
    lead = db.get_lead(1)
    assert len(svc._markup(lead).inline_keyboard) == 1  # no admin bot: nobody to report to
    svc.report_to = admin
    assert svc._markup(lead).inline_keyboard[-1][-1].callback_data == "report:1:menu"
    assert len(admin._markup(lead).inline_keyboard) == 1  # the admin's copy: links only

    _answer, opened = feed(svc, CHAT_ID, data="report:1:menu")
    assert [b.text for row in opened.reply_markup.inline_keyboard for b in row] == [
        "Це не вакансія", "Довгий пошук (понад 5 хв)", "Помилка зі скамом", "✍️ Інше", "← Назад",
    ]
    answer, closed = feed(svc, CHAT_ID, data="report:1:notjob")
    assert "Надіслано" in answer.text and closed.reply_markup == svc._markup(lead)

    *_rest, question = feed(svc, CHAT_ID, data="report:1:other")
    assert question.text == telegram_module.REPORT_QUESTION.format(1)
    feed(svc, CHAT_ID, reply_to=question.text, text="оплата <інша>")
    feed(svc, CHAT_ID, text="просто текст")  # not a reply: nothing is sent
    feed(svc, 999, data="report:1:notjob")  # strangers
    feed(svc, 999, reply_to=question.text, text="spam")
    assert feed(svc, CHAT_ID, data="report:77:notjob")[0].text == "Ця кнопка вже не працює"

    asyncio.run(admin.deliver_once())
    assert len(admin_bot.sent) == 2 and bot.sent == []
    first, second = (m["text"] for m in admin_bot.sent)
    assert "Проблема з лідом #1" in first and "Це не вакансія" in first and "/posts/1/" in first
    assert "Опубліковано" in first and "Знайдено" in first
    assert "оплата &lt;інша&gt;" in second


def test_report_fits_telegram_limit() -> None:
    lead = {**LEAD, "text": "&" * 5000, "scam_level": "red", "scam_red": ["&" * 900]}
    assert len(re.sub(r"&\w+;", "&", format_report(lead, "&" * 5000))) < 4096
