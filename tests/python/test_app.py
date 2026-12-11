"""Tests for the app supervisor (restart pauses)."""

from types import SimpleNamespace

from lead_monitor.app import MAX_RESTART_DELAY_SECONDS, RESTART_DELAY_SECONDS, _admin_token, restart_delay
from lead_monitor.core.config import Settings


def test_backoff_grows_and_is_capped() -> None:
    error = RuntimeError("boom")
    delays = [restart_delay(attempt, error) for attempt in range(1, 10)]
    assert delays[0] == RESTART_DELAY_SECONDS
    assert delays[1] == RESTART_DELAY_SECONDS * 2
    assert delays == sorted(delays)
    assert delays[-1] == MAX_RESTART_DELAY_SECONDS


def test_telegram_retry_after_is_respected() -> None:
    """Restarting sooner than Telegram asks only extends the flood ban."""
    flood = SimpleNamespace(retry_after=600)
    assert restart_delay(1, flood) >= 605
    small = SimpleNamespace(retry_after=10)
    assert restart_delay(1, small) == RESTART_DELAY_SECONDS


def test_admin_bot_is_used_only_when_it_is_a_separate_bot() -> None:
    def settings(**kwargs: object) -> Settings:
        return Settings(_env_file=None, telegram_bot_token="111:customer", **kwargs)

    assert _admin_token(settings()) is None
    assert _admin_token(settings(admin_bot_token="")) is None
    assert _admin_token(settings(admin_bot_token="222:admin")) == "222:admin"
    assert _admin_token(settings(admin_bot_token="111:customer")) is None  # the same bot: refused


def test_lead_copies_to_the_admin_bot_are_on_by_default() -> None:
    def settings(**kwargs: object) -> Settings:
        return Settings(_env_file=None, telegram_bot_token="111:customer", **kwargs)

    assert settings().admin_copy_leads is True
    assert settings(admin_copy_leads="").admin_copy_leads is True
    assert settings(admin_copy_leads="false").admin_copy_leads is False
