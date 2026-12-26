"""Tests for scam rules (pure functions)."""

from datetime import date

import pytest

from lead_monitor.core.config import BASE_DIR
from lead_monitor.core.models import ScamLevel
from lead_monitor.scam.rules import (
    ProfileSignals,
    ScamRules,
    Signs,
    author_signs,
    name_looks_generated,
    profile_signs,
    text_signs,
    verdict,
)

RULES = ScamRules.load(BASE_DIR / "config" / "scam_rules.toml")


def test_config_file_loads() -> None:
    assert RULES.red_for_scam == 2
    assert "upfront" in RULES.maybe_prepayment
    assert "upfront fee" in RULES.prepayment
    assert RULES.check_timeout_minutes == 60


def test_missing_config_gives_defaults(tmp_path) -> None:
    assert ScamRules.load(tmp_path / "nope.toml") == ScamRules()


def test_text_red_signs() -> None:
    signs = text_signs(
        "Fire stopper needed £70 per hour! Small upfront fee for CSCS. Contact only on Telegram, paid in USDT",
        RULES,
    )
    assert signs.red == [
        "Просять передоплату / внесок",
        "Зв'язок через Telegram",
        "Згадується криптовалюта",
        "Нереально висока оплата (£70/год)",
    ]


def test_text_normal_job_post() -> None:
    signs = text_signs("CSCS Fire Stopper required tomorrow in Greenwich £27.50 per hour, call Keano", RULES)
    assert signs.red == []
    assert signs.green == ["Реалістична оплата вказана"]


def test_call_or_whatsapp_is_not_a_red_sign() -> None:
    assert text_signs("Call or WhatsApp 07700 900000, £25ph", RULES).red == []


def test_generated_names() -> None:
    for name in ["John Smith88", "Xkrtzv Bmlq", "jOhNsMiTh Lee"]:
        assert name_looks_generated(name), name
    for name in ["Viktor VH", "DBS FIRE LTD", "Nicoleta Silav", "Іван Петренко", "Ó Briain", None]:
        assert not name_looks_generated(name), name


def test_anonymous_author() -> None:
    assert author_signs("Anonymous participant", None).red == ["Анонімний допис (автор прихований)"]
    assert author_signs("Ivan Petrenko", "https://www.facebook.com/ivan").red == []


def test_profile_signs() -> None:
    good = ProfileSignals(has_photo=True, friends=350, joined_year=2014, intro_items=3)
    signs = profile_signs(good, RULES, today=date(2026, 12, 26))
    assert signs.red == []
    assert len(signs.green) == 4

    bad = ProfileSignals(has_photo=False, friends=3, joined_year=2026, intro_items=0)
    assert len(profile_signs(bad, RULES, today=date(2026, 12, 26)).red) == 4

    assert profile_signs(ProfileSignals(status="unavailable"), RULES).red == ["Профіль недоступний або видалений"]
    assert profile_signs(ProfileSignals(is_page=True), RULES).green == ["Бізнес-сторінка (компанія)"]
    # locked profile: empty intro is not held against the author
    locked = ProfileSignals(is_locked=True, intro_items=0, has_photo=True)
    assert profile_signs(locked, RULES).red == []


def test_verdict_levels() -> None:
    assert verdict(Signs(red=["a", "b"]), RULES, True) is ScamLevel.RED
    assert verdict(Signs(red=["a"], green=["1", "2", "3", "4"]), RULES, True) is ScamLevel.YELLOW
    assert verdict(Signs(green=["1", "2", "3", "4"], trust=1), RULES, True) is ScamLevel.GREEN
    assert verdict(Signs(green=["1", "2", "3", "4"]), RULES, True) is ScamLevel.YELLOW  # all easy to fake
    assert verdict(Signs(green=["1", "2"], trust=1), RULES, True) is ScamLevel.YELLOW  # too little data
    assert verdict(Signs(green=["1", "2", "3", "4"], trust=1), RULES, False) is ScamLevel.YELLOW  # profile not checked


def test_real_profile_cristina_is_green() -> None:
    """1.5K friends, photo, lives in London + from + school, realistic pay (24.11.2026)."""
    profile = ProfileSignals(has_photo=True, friends=1500, intro_items=3)
    signs = text_signs("Need a cscs cleaner to start tomorrow in RG6\n140£ per day, we pay cis", RULES)
    signs = signs + author_signs("Cristina Iza", "https://www.facebook.com/profile.php?id=100075533280189")
    signs = signs + profile_signs(profile, RULES)
    assert signs.red == []
    assert verdict(signs, RULES, profile_checked=True) is ScamLevel.GREEN


def test_three_greens_needed() -> None:
    assert verdict(Signs(green=["a", "b", "c"], trust=1), RULES, True) is ScamLevel.GREEN
    assert verdict(Signs(green=["a", "b"], trust=1), RULES, True) is ScamLevel.YELLOW


def test_hidden_friends_but_many_followers_is_green() -> None:
    """Nicolae Ion: photo, 34K followers, friends hidden, lives in + from (05.12.2026)."""
    signs = profile_signs(ProfileSignals(has_photo=True, followers=34000, intro_items=2), RULES)
    assert signs.red == []
    assert "Багато підписників (34000)" in signs.green
    assert verdict(signs, RULES, profile_checked=True) is ScamLevel.GREEN
    # A known friend count wins over followers.
    few = profile_signs(ProfileSignals(friends=5, followers=34000), RULES)
    assert not any("підписник" in s for s in few.green)


GOOD = ProfileSignals(has_photo=True, friends=500, joined_year=2012, intro_items=3)


def check(text: str, profile: ProfileSignals = GOOD, name: str = "Ivan Petrenko") -> ScamLevel:
    signs = text_signs(text, RULES) + author_signs(name, "https://www.facebook.com/x")
    return verdict(signs + profile_signs(profile, RULES, today=date(2026, 12, 26)), RULES, profile_checked=True)


@pytest.mark.parametrize("text", [
    "Fire stopper London £25ph. No upfront fees, no deposit",
    "Fire stopper London £25ph. We never ask for a deposit",
    "Fire stopper London £25ph. Deposit not required",
    "Fire stopper London £25ph, we pay for your parking and travel",
    "Fire stopper London £25ph, we'll pay for your CSCS",
    "Fire stopper London £25ph, paid upfront every Friday",
    "Fire stopper London £25ph, WhatsApp only please",
    "Потрібен fire stopper, London, £25ph, без передоплати",
])
def test_normal_phrases_are_not_scam(text: str) -> None:
    assert text_signs(text, RULES).red == []
    assert check(text) is ScamLevel.GREEN


@pytest.mark.parametrize("text", [
    "Fire stopper London £25ph. Send £80 to secure your place",
    "Fire stopper London £25ph. You must pay £50 for your CSCS",
    "No experience needed\nRegistration fee £30",
    "No card? No problem, pay for your CSCS with us",
    "Registration fee is not refundable",
    "We need an upfront payment of £50",
    "Потрібен fire stopper, London, передоплата £50",
    "Fire stopper London £200/day paid in USDT",
    "Visa sponsorship, send a photo of your passport and bank details",
])
def test_scam_text_is_red_even_with_a_good_profile(text: str) -> None:
    assert check(text) is ScamLevel.RED


def test_old_real_account_outweighs_a_thin_profile() -> None:
    thin = ProfileSignals(has_photo=True, friends=8, intro_items=0)
    assert check("Fire stopper £25ph", thin) is ScamLevel.RED
    assert check("Fire stopper £25ph", thin.model_copy(update={"joined_year": 2010})) is ScamLevel.YELLOW


def test_business_page_can_be_green() -> None:
    page = ProfileSignals(is_page=True, has_photo=True, followers=5000)
    assert check("Fire stoppers needed", page, "DBS Fire Ltd") is ScamLevel.GREEN
    assert check("Fire stoppers £220 a day", ProfileSignals(is_page=True, has_photo=True)) is ScamLevel.YELLOW


def test_account_does_not_become_old_on_new_year() -> None:
    signals = ProfileSignals(joined_year=2026)
    assert profile_signs(signals, RULES, today=date(2027, 1, 2)).red
    assert not profile_signs(signals, RULES, today=date(2027, 7, 2)).red


def test_company_and_accented_names_are_normal() -> None:
    for name in ["Ion Brânză", "FireStopUK Ltd", "DBSFP LTD", "Fire 24"]:
        assert not name_looks_generated(name), name


def test_pay_signs() -> None:
    def reds(text: str) -> list[str]:
        return text_signs(text, RULES).red

    assert reds("£3000 per week") == ["Нереально висока оплата (£3,000/тиждень)"]
    assert text_signs("£5 per hour", RULES).green == []
    assert text_signs("Pay rate £180", RULES).green == ["Реалістична оплата вказана"]


def test_contacts() -> None:
    assert text_signs("Call 07545 209 197", RULES).green == ["Є телефон у дописі"]
    assert text_signs("Call 07012 345 678", RULES).red == ["Номер 070 — платна переадресація, не мобільний"]
    assert text_signs("jobs@mka-ltd.com", RULES).green == ["Є пошта компанії"]
    assert text_signs("jobs.mka@gmail.com", RULES).green == []


def test_name_without_a_link_is_not_anonymous() -> None:
    assert author_signs("Ivan Petrenko", None).red == []
