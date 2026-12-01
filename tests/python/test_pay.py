"""Tests for pay extraction from job posts."""

import pytest

from lead_monitor.filters.pay import day_rate, describe_pay, extract_pay, shift_hours

PRICE_WORK = "price work (оплата за обсяг виконаної роботи)"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # the pay is shown exactly as written in the post
        ("£27.50 per hour", "£27.50 per hour"),
        ("9hrs paid\nContract rate £25/h", "£25/h"),
        ("Fire Door Installers\n£250 per day", "£250 per day"),
        ("£220/day CIS", "£220/day"),
        ("£ 200 a day, start Monday", "£ 200 a day"),
        ("rate £25-£28 ph", "£25-£28 ph"),
        ("Price work £12 per m2", "£12 per m2, price work"),
        ("Pay: £1000 per week", "£1000 per week"),
        ("rate negotiable doe", "не вказана"),
        ("27.50 per hour, 10 hour days", "27.50 per hour"),
        ("Pay rate £180", "£180"),
        ("💰 £60,000–£70,000 + Potential Bonus", "£60,000–£70,000"),
        ("£45k per annum", "£45k per annum"),
    ],
)
def test_describe_pay(text: str, expected: str) -> None:
    assert describe_pay(text) == expected


def test_price_work_without_a_price() -> None:
    assert describe_pay("Fire stoppers needed in London, price work") == PRICE_WORK
    assert describe_pay("Fire stopper, pricework, Stratford") == PRICE_WORK
    assert describe_pay("Fire stopper needed, £220 a day") == "£220 a day"


def test_phone_numbers_and_postcodes_are_not_pay() -> None:
    text = "Call Keano 07545 209 197, site SE10 0AA, 3 x Blue CSCS, 2+ years"
    assert extract_pay(text) == []


def test_several_rates() -> None:
    pays = extract_pay("Fire stoppers £25ph, supervisors £280 per day")
    assert [p.label() for p in pays] == ["£25/год", "£280/день"]
    assert describe_pay("Fire stoppers £25ph, supervisors £280 per day") == "£25ph, £280 per day"


def test_shift_hours() -> None:
    assert shift_hours("9hrs paid") == 9
    assert shift_hours("8 hours shifts") == 8
    assert shift_hours("2 hours notice") is None
    assert shift_hours("3 hours away") is None
    assert shift_hours("nothing") is None


def test_pound_sign_after_number() -> None:
    assert describe_pay("Need a cscs cleaner\n140£ per day, we pay cis") == "140£ per day"
    assert describe_pay("25£/h") == "25£/h"


def test_day_rate_for_the_pay_minimum() -> None:
    assert day_rate("Fire stopper £25 per hour") == 200
    assert day_rate("£17/h, 10 hour days") == 170
    assert day_rate("£220 a day CIS") == 220
    assert day_rate("£1000 per week") == 200
    assert day_rate("Pay £60") == 60  # no unit: a day rate
    assert day_rate("£70 per day") == 70
    assert day_rate("£20-£25 ph") == 200  # the top of the range
    assert day_rate("£12 per m2") is None  # price work: nothing about the day
    assert day_rate("Fire stoppers, price work") is None  # no price: still a lead
    assert day_rate("Good rates, call me") is None


def test_salaries_with_thousands_are_not_read_as_small_amounts() -> None:
    # real post (01.12.2026): was shown as "£60, £70"
    text = "Quantity Surveyor Essex / London / South East £60,000–£70,000 + Potential Bonus"
    assert round(day_rate(text)) == 269
    assert extract_pay("£45k per annum")[0].amount == 45000
    assert extract_pay("Fire stopper £27,50 per hour")[0].amount == 27.5  # decimal comma
    assert extract_pay("£1,200 per week")[0].amount == 1200
