"""Night pause of MonitorState: hours in the server's time zone."""

from datetime import datetime

import pytest

from lead_monitor.core.state import MonitorState


def at(hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 12, 5, hour, minute)


@pytest.mark.parametrize(
    ("hour", "minute", "night"),
    [(23, 59, False), (0, 0, True), (3, 30, True), (5, 59, True), (6, 0, False), (12, 0, False)],
)
def test_midnight_to_six(hour: int, minute: int, night: bool) -> None:
    state = MonitorState(night_start_hour=0, night_end_hour=6)
    assert state.is_night(at(hour, minute)) is night
    assert state.is_paused(at(hour, minute)) is night


def test_a_night_that_crosses_midnight() -> None:
    state = MonitorState(night_start_hour=23, night_end_hour=7)
    assert [state.is_night(at(h)) for h in (22, 23, 0, 6, 7)] == [False, True, True, True, False]


def test_no_night_pause_when_turned_off() -> None:
    assert not MonitorState().is_night(at(3))
    assert not MonitorState(night_start_hour=5, night_end_hour=5).is_night(at(5))


def test_pause_from_telegram_works_in_the_day_too() -> None:
    assert MonitorState(paused=True, night_start_hour=0, night_end_hour=6).is_paused(at(12))
