"""Extracts the pay from a job post: "£27.50 per hour", "£250/day", "Contract rate £25/h"."""

import re
from dataclasses import dataclass, field

DEFAULT_DAY_HOURS = 8

UNIT_WORDS = {
    "hour": r"(?:per\s*hour|p/?h|/\s*hr?s?|an\s*hour|a\s*hour|hourly|ph|phr|hr|hour)",
    "day": r"(?:per\s*day|p/?d|/\s*day|a\s*day|daily|pd|per\s*shift|/\s*shift|day)",
    "week": r"(?:per\s*week|p/?w|/\s*week|a\s*week|weekly|pw)",
    "m2": r"(?:per\s*(?:m2|m²|sqm|square\s*met(?:re|er))|/\s*(?:m2|m²|sqm))",
    "year": r"(?:per\s*annum|p\.\s?a\.?|pa|per\s*year|a\s*year|/\s*(?:year|yr|annum)|annually|salary)",
}
UNIT_LABELS = {"hour": "год", "day": "день", "week": "тиждень", "m2": "м²", "year": "рік"}

_UNIT_RX = "|".join(f"(?P<{name}>{rx})" for name, rx in UNIT_WORDS.items())
# "60,000" (thousands) before "27,50" (decimal comma); "60k" = 60 000
_NUMBER = r"(?:\d{1,3}(?:,\d{3})+(?:\.\d{1,2})?|\d{1,6}(?:[.,]\d{1,2})?)(?:\s?k(?![a-z]))?"
_AMOUNT = rf"(?P<amount>{_NUMBER})"
# "£27.50 per hour", "£25/h", "£250 a day", "£ 220/day"
POUND_RX = re.compile(rf"£\s?{_AMOUNT}(?:\s*(?:-|to|–)\s*£?\s?(?P<amount2>{_NUMBER}))?\s*(?:{_UNIT_RX})?(?!\w)", re.I)
# "140£ per day" (pound sign after the number)
POUND_AFTER_RX = re.compile(rf"(?<![\d.,£]){_AMOUNT}\s?£\s*(?:{_UNIT_RX})?(?!\w)", re.I)
# "27.50 per hour", "250 per day" (no £ sign): only explicit units, so "10 hour days" is not pay
_PLAIN_UNITS = {
    "hour": r"(?:per\s*hour|p/h|/\s*hr?|an\s*hour|ph)",
    "day": r"(?:per\s*day|p/d|/\s*day|a\s*day|pd)",
    "week": r"(?:per\s*week|p/w|/\s*week|pw)",
    "m2": UNIT_WORDS["m2"],
    "year": r"(?:per\s*annum|per\s*year|a\s*year)",
}
PLAIN_RX = re.compile(
    rf"(?<![\d£.,]){_AMOUNT}\s*(?:{'|'.join(f'(?P<{n}>{rx})' for n, rx in _PLAIN_UNITS.items())})(?!\w)",
    re.I,
)
# "9hrs paid", "8 hours", "10hr days"
HOURS_RX = re.compile(r"(?<!\d)(\d{1,2})\s*(?:hrs?|hours?)\b(?!\s*(?:notice|drive|away))", re.I)


@dataclass(frozen=True)
class Pay:
    amount: float
    amount_to: float | None  # "£25-£28 per hour"
    unit: str | None  # "hour" | "day" | "week" | "m2" | "year" | None (not stated)
    raw: str = field(default="", compare=False)  # exactly as written in the post: "£25 per hour"

    def label(self) -> str:
        amount = _money(self.amount) + (f"–{_money(self.amount_to)}" if self.amount_to else "")
        return f"{amount}/{UNIT_LABELS[self.unit]}" if self.unit else amount


def _money(value: float) -> str:
    return f"£{value:.2f}" if value != int(value) else f"£{int(value):,}"


def _to_float(text: str) -> float:
    text = text.strip().lower()
    thousand = text.endswith("k")
    text = text.removesuffix("k").strip()
    if re.fullmatch(r"\d{1,3}(?:,\d{3})+(?:\.\d{1,2})?", text):
        value = float(text.replace(",", ""))  # "60,000"
    else:
        value = float(text.replace(",", "."))  # "27,50"
    return value * 1000 if thousand else value


def _unit(match: re.Match[str]) -> str | None:
    return next((name for name in UNIT_WORDS if match.group(name)), None)


def extract_pay(text: str) -> list[Pay]:
    """All pay amounts found in the text, in order, without duplicates."""
    found: list[Pay] = []
    taken: list[range] = []
    for rx in (POUND_RX, POUND_AFTER_RX, PLAIN_RX):
        for m in rx.finditer(text):
            if any(m.start() in span for span in taken):
                continue
            amount = _to_float(m.group("amount"))
            unit = _unit(m) or ("year" if amount > DAILY_MAX else None)  # "£60,000" = a salary
            if amount <= 0 or (unit is None and rx is PLAIN_RX):
                continue
            amount_to = _to_float(m.group("amount2")) if "amount2" in m.groupdict() and m.group("amount2") else None
            pay = Pay(amount, amount_to, unit, raw=text[m.start():m.end()].strip(" ,.;:-–"))
            taken.append(range(m.start(), m.end()))
            if pay not in found:
                found.append(pay)
    return found


def shift_hours(text: str) -> int | None:
    """Working hours per day if the post says so ("9hrs paid", "10 hour days")."""
    for m in HOURS_RX.finditer(text):
        hours = int(m.group(1))
        if 6 <= hours <= 14:
            return hours
    return None


WEEK_DAYS = 5
YEAR_DAYS = 260  # working days in a year (52 weeks x 5)
HOURLY_MAX = 40  # "£60" without a unit is a day rate: nobody pays £60 an hour on site
DAILY_MAX = 2000  # "£60,000" without a unit is a yearly salary


def pay_per_day(pay: Pay, text: str) -> float | None:
    """One pay amount per working day (the top of a range); None for prices per m²."""
    top = pay.amount_to or pay.amount
    unit = pay.unit or ("hour" if top < HOURLY_MAX else "day" if top <= DAILY_MAX else "year")
    if unit == "hour":
        return top * (shift_hours(text) or DEFAULT_DAY_HOURS)
    if unit == "day":
        return top
    if unit == "week":
        return top / WEEK_DAYS
    if unit == "year":
        return top / YEAR_DAYS
    return None


def day_rate(text: str) -> float | None:
    """The best pay of the post per working day, or None if the post gives no usable pay.

    "£25 per hour" -> 200 (8-hour day, or the hours the post states), "£1000 a week" -> 200,
    "£60" (no unit) -> 60. Prices per m² say nothing about the day and are ignored.
    """
    rates = [rate for pay in extract_pay(text) if (rate := pay_per_day(pay, text)) is not None]
    return max(rates) if rates else None


PRICE_WORK_RX = re.compile(r"\bprice\s*-?\s*work\b", re.I)
PRICE_WORK_NOTE = "price work (оплата за обсяг виконаної роботи)"


def describe_pay(text: str) -> str:
    """The pay exactly as written in the post: "£27.50 per hour, £220 a day", or "не вказана".

    "Price work" without a price is shown as such: the pay depends on the work done.
    """
    parts: list[str] = []
    for pay in extract_pay(text):
        if pay.raw and pay.raw.lower() not in (p.lower() for p in parts):
            parts.append(pay.raw)
    parts = parts[:3]
    if PRICE_WORK_RX.search(text) and not any(PRICE_WORK_RX.search(p) for p in parts):
        parts.append("price work" if parts else PRICE_WORK_NOTE)
    return ", ".join(parts) if parts else "не вказана"
