"""Scam rules: pure functions that turn a post / profile into red and green signs.

Only verdicts and short human-readable signs are produced — no photos, no profile text.
"""

import re
import tomllib
import unicodedata
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from itertools import pairwise
from pathlib import Path

from pydantic import BaseModel, ConfigDict

from lead_monitor.core.models import ScamLevel
from lead_monitor.filters.job_details import find_contacts
from lead_monitor.filters.pay import extract_pay, pay_per_day

VOWELS = set("aeiouyаеєиіїоуюяёэы")
ANONYMOUS_RE = re.compile(r"\banonymous\b|анонім|аноним", re.I)


@dataclass(frozen=True)
class ScamRules:
    red_for_scam: int = 2
    green_min: int = 3  # 🟢 needs no red signs and at least this many green ones
    max_realistic_hourly: float = 45
    max_realistic_daily: float = 400
    min_friends: int = 20
    good_friends: int = 100
    new_account_years: int = 1
    old_account_years: int = 3
    cache_days: int = 7
    verdict_deadline_seconds: int = 120  # a verdict from the text if the profile is not opened by then
    check_timeout_minutes: int = 60
    prepayment: tuple[str, ...] = ("upfront fee", "admin fee", "registration fee", "передоплат")
    maybe_prepayment: tuple[str, ...] = ("upfront", "deposit")
    messenger_only: tuple[str, ...] = ("only telegram", "telegram only", "only on telegram")
    personal_data: tuple[str, ...] = ("bank details", "photo of your passport")
    bait: tuple[str, ...] = ("visa sponsorship", "easy money", "bit.ly/")
    crypto: tuple[str, ...] = ("crypto", "bitcoin", "usdt", "binance")

    @classmethod
    def load(cls, path: Path) -> "ScamRules":
        """Reads config/scam_rules.toml; missing file or keys -> defaults."""
        if not path.exists():
            return cls()
        data = tomllib.loads(path.read_text(encoding="utf-8-sig"))
        flat: dict[str, object] = {}
        for section in data.values():
            if isinstance(section, dict):
                flat.update(section)
        known = {k: (tuple(v) if isinstance(v, list) else v) for k, v in flat.items() if k in cls.__dataclass_fields__}
        return cls(**known)


@dataclass
class Signs:
    """Human-readable signs plus how much they mean for the verdict."""

    red: list[str] = field(default_factory=list)
    green: list[str] = field(default_factory=list)
    critical: int = 0  # red signs that mean scam on their own (asks for money, crypto)
    weak: int = 0  # red signs about a thin profile: a real, long-used account outweighs them
    trust: int = 0  # green signs that are hard to fake (old account, many friends / followers)

    def __add__(self, other: "Signs") -> "Signs":
        return Signs(
            self.red + other.red,
            self.green + other.green,
            self.critical + other.critical,
            self.weak + other.weak,
            self.trust + other.trust,
        )

    def add_critical(self, text: str) -> None:
        self.red.append(text)
        self.critical += 1

    def add_weak(self, text: str) -> None:
        self.red.append(text)
        self.weak += 1

    def add_trust(self, text: str) -> None:
        self.green.append(text)
        self.trust += 1


class ProfileSignals(BaseModel):
    """What the extension reads from the author's profile page (numbers and flags only)."""

    model_config = ConfigDict(extra="ignore")

    status: str = "ok"  # ok | unavailable | error
    has_photo: bool | None = None
    friends: int | None = None
    followers: int | None = None
    joined_year: int | None = None
    intro_items: int | None = None  # "Lives in", "Works at", ... lines in the Intro
    is_locked: bool = False
    is_page: bool = False  # a business Page, not a person

    @property
    def is_complete(self) -> bool:
        """The page showed at least one fact about the account (worth caching for days)."""
        facts = (self.friends, self.followers, self.joined_year, self.intro_items)
        return self.status == "unavailable" or self.is_page or any(f is not None for f in facts)

    @property
    def is_readable(self) -> bool:
        """False when nothing at all was read: the page did not load, it says nothing about the author."""
        return self.is_complete or self.is_locked or self.has_photo is not None


# --- text of the post ---------------------------------------------------------------------


# "no upfront fees", "never ask for a deposit", "без передоплати" right before a phrase
NEGATED_BEFORE_RE = re.compile(
    r"(?:\b(?:no|zero|без)(?:\s+(?:hidden|extra|any|upfront|up front|admin|registration|deposits?|fees?|or|and))*"
    r"|\b(?:not|never|without|don't|doesn't|won't|не)(?:\s+[\w']+){0,3}"
    r"|\bbe)\s*$"
)
# "deposit not required"
NEGATED_AFTER_RE = re.compile(r"^\w*\s*(?:fees?\s+|payments?\s+)?(?:is\s+|are\s+)?(?:not|isn't|aren't)\s+(?:required|needed)")
# "we pay (for your cscs)", "we'll cover the registration fee", "paid upfront": the money goes to the worker
EMPLOYER_PAYS_RE = re.compile(
    r"(?:\bwe(?:'ll)?(?:\s+(?:will|can|do|also|always))*(?:\s+(?:pay|cover))?(?:\s+(?:you|the|your|all|for|any))*|\bpaid)\s*$"
)
# "send £80 to secure your place", "pay us £50 for your CSCS"
MONEY_REQUEST_RE = re.compile(
    r"\b(?:send|transfer|pay)\s+(?:(?:us|me|a|an|the|small)\s+)*£?\s?\d+(?:\.\d+)?\s?£?\s+(?:\w+\s+){0,2}?"
    r"(?:deposit|upfront|up front|to (?:secure|reserve|book)|for (?:your|the|a) (?:cscs|card|training|dbs))\b"
)
FREE_EMAIL_RE = re.compile(r"@(?:gmail|googlemail|yahoo|hotmail|outlook|live|icloud|aol|proton|protonmail|mail|gmx)\.", re.I)
# 070 is a redirect number, not a mobile (07[1-9]): a classic of fake job ads
REDIRECT_PHONE_RE = re.compile(r"^(?:44|0)?0?70")
MIN_REALISTIC_DAY = 90


def _is_real(text: str, start: int, end: int) -> bool:
    """The phrase asks the worker for something (not negated, not paid by the employer)."""
    before = text[max(0, start - 60) : start]
    return not (
        NEGATED_BEFORE_RE.search(before) or EMPLOYER_PAYS_RE.search(before) or NEGATED_AFTER_RE.search(text[end:end + 40])
    )


def _mentions(text: str, phrases: tuple[str, ...]) -> bool:
    """True if any phrase is in the (normalized) text as the start of a word and is not negated."""
    for phrase in phrases:
        for m in re.finditer(r"(?<![^\W_])" + re.escape(phrase.lower()), text):
            if _is_real(text, m.start(), m.end()):
                return True
    return False


def _normalize(text: str) -> str:
    # Line breaks become sentence ends, so a "no" on one line does not negate the next one.
    lines = (re.sub(r"\s+", " ", line).strip() for line in text.lower().replace("’", "'").splitlines())
    return " . ".join(line for line in lines if line)


def _pay_sign(text: str, rules: ScamRules, signs: Signs) -> None:
    realistic = False
    for pay in extract_pay(text):
        top = pay.amount_to or pay.amount
        per_day = pay_per_day(pay, text)
        too_high = (
            (pay.unit == "hour" and top > rules.max_realistic_hourly)
            or (pay.unit in ("day", "week") and per_day is not None and per_day > rules.max_realistic_daily)
        )
        if too_high:
            signs.red.append(f"Нереально висока оплата ({pay.label()})")
            return
        if per_day is not None and MIN_REALISTIC_DAY <= per_day <= rules.max_realistic_daily:
            realistic = True
    if realistic:
        signs.green.append("Реалістична оплата вказана")


def _contact_sign(text: str, signs: Signs) -> None:
    contacts = find_contacts(text)
    phones = [re.sub(r"\D", "", c) for c in contacts if "@" not in c and any(ch.isdigit() for ch in c)]
    if any(REDIRECT_PHONE_RE.match(p) for p in phones):
        signs.red.append("Номер 070 — платна переадресація, не мобільний")
    elif phones:
        signs.green.append("Є телефон у дописі")
    elif any("@" in c and not FREE_EMAIL_RE.search(c) for c in contacts):
        signs.green.append("Є пошта компанії")


def text_signs(text: str, rules: ScamRules) -> Signs:
    signs = Signs()
    normalized = _normalize(text)
    asks_money = any(_is_real(normalized, m.start(), m.end()) for m in MONEY_REQUEST_RE.finditer(normalized))
    if asks_money or _mentions(normalized, rules.prepayment):
        signs.add_critical("Просять передоплату / внесок")
    elif _mentions(normalized, rules.maybe_prepayment):
        signs.red.append("Згадується депозит / оплата наперед")
    if _mentions(normalized, rules.messenger_only):
        signs.red.append("Зв'язок через Telegram")
    if _mentions(normalized, rules.crypto):
        signs.add_critical("Згадується криптовалюта")
    if _mentions(normalized, rules.personal_data):
        signs.red.append("Просять документи або банківські дані")
    if _mentions(normalized, rules.bait):
        signs.red.append("Типова приманка (візи, легкий заробіток, приховане посилання)")
    _pay_sign(text, rules, signs)
    _contact_sign(text, signs)
    return signs


def name_looks_generated(name: str | None) -> bool:
    """Digits glued to a name, a long word without vowels, or random letter casing ("jOhNsmItH").

    Company names ("FireStopUK", "DBSFP Ltd", "Fire 24") and accents ("Brânză") are normal.
    """
    if not name:
        return False
    if re.search(r"[^\W\d_]{4,}\d|\d{4,}", name):
        return True
    plain = "".join(ch for ch in unicodedata.normalize("NFKD", name) if not unicodedata.combining(ch))
    for word in re.findall(r"[^\W\d_]+", plain):
        if len(word) >= 5 and not word.isupper() and not (set(word.lower()) & VOWELS):
            return True
        if sum(a.islower() and b.isupper() for a, b in pairwise(word)) >= 3:
            return True
    return False


def is_anonymous_author(author_name: str | None, profile_url: str | None) -> bool:
    """No link and no real name. A real name without a link means the link was not read."""
    return not profile_url and (not author_name or bool(ANONYMOUS_RE.search(author_name)))


def author_signs(author_name: str | None, profile_url: str | None) -> Signs:
    signs = Signs()
    if is_anonymous_author(author_name, profile_url):
        signs.red.append("Анонімний допис (автор прихований)")
    elif name_looks_generated(author_name):
        signs.red.append("Ім'я схоже на згенероване")
    return signs


# --- author's profile ---------------------------------------------------------------------


def profile_signs(profile: ProfileSignals, rules: ScamRules, today: date | None = None) -> Signs:
    signs = Signs()
    if profile.status == "unavailable":
        signs.red.append("Профіль недоступний або видалений")
        return signs
    if profile.status != "ok":
        return signs
    if profile.is_page:
        signs.green.append("Бізнес-сторінка (компанія)")

    if profile.has_photo is False:
        signs.add_weak("Немає фото профілю")
    elif profile.has_photo:
        signs.green.append("Є фото профілю")

    today = today or datetime.now(UTC).date()
    if profile.joined_year is not None:
        # Only the year is known: count from its middle, or every account becomes "not new" on 1 January.
        months = (today.year - profile.joined_year) * 12 + today.month - 6
        if months < rules.new_account_years * 12:
            signs.add_weak(f"Новий акаунт (з {profile.joined_year} р.)")
        elif today.year - profile.joined_year >= rules.old_account_years:
            signs.add_trust(f"Акаунт з {profile.joined_year} р.")

    if profile.friends is not None and not profile.is_page:
        if profile.friends < rules.min_friends:
            signs.add_weak(f"Мало друзів ({profile.friends})")
        elif profile.friends >= rules.good_friends:
            signs.add_trust(f"Багато друзів ({profile.friends})")
    elif profile.followers is not None and profile.followers >= rules.good_friends:
        # Friends hidden: many followers says the same (a real, known person).
        signs.add_trust(f"Багато підписників ({profile.followers})")

    if profile.intro_items is not None and not profile.is_locked and not profile.is_page:
        if profile.intro_items == 0:
            signs.add_weak("Порожній профіль (немає інформації)")
        elif profile.intro_items >= 2:
            signs.green.append("Заповнена інформація в профілі")
    return signs


# --- verdict ------------------------------------------------------------------------------------

def verdict(signs: Signs, rules: ScamRules, profile_checked: bool) -> ScamLevel:
    """Red: one critical sign, or enough ordinary ones. Trust signs outweigh only a thin profile,
    never the text: old accounts get stolen and used for scam posts."""
    strong = len(signs.red) - signs.weak
    if signs.critical or strong + max(0, signs.weak - signs.trust) >= rules.red_for_scam:
        return ScamLevel.RED
    if signs.red:
        return ScamLevel.YELLOW
    # Photo, pay and phone are easy to fake, so green also needs something that is not.
    if profile_checked and signs.trust and len(signs.green) >= rules.green_min:
        return ScamLevel.GREEN
    return ScamLevel.YELLOW  # too little data
