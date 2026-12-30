"""Verification status and News Quality Score. Rules only: no LLM, and no price data."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, timedelta

from newstrade import config
from newstrade.upstox import Financials

CATEGORY_WEIGHT = {
    "order_win": 1.0,
    "earnings": 1.0,
    "guidance": 0.9,
    "regulatory_approval": 0.9,
    "acquisition": 0.7,
    "stake_sale": 0.6,
    "capacity_expansion": 0.6,
    "partnership": 0.6,
    "fundraising": 0.4,
    "shareholder_payout": 0.4,
    "management_change": 0.2,
    "legal_or_penalty": 0.2,
    "operational_problem": 0.2,
    "other": 0.2,
    "analyst_view": 0.0,
    "price_commentary": 0.0,
}
STAGE_WEIGHT = {"completed": 1.0, "signed": 1.0, "approved": 0.8, "proposed": 0.5, "negotiation": 0.3, "discussion": 0.1, "rumour": 0.0}
# A loan given is a lender's daily business, not an order, whatever the LLM calls the event.
LOAN_AS_OTHER = ("order_win", "partnership", "acquisition", "capacity_expansion")
NOVELTY_WEIGHT = {"new": 1.0, "update": 0.5, "repeat": 0.0}

CREDIBLE_PUBLISHERS = {
    "BusinessLine", "The Hindu BusinessLine", "Economic Times", "The Economic Times", "CNBC-TV18", "CNBC TV18",
    "Mint", "Inc42", "YourStory", "Upstox", "Reuters", "Bloomberg", "Business Standard", "Moneycontrol",
    "Moneycontrol.com", "The Hindu", "NDTV Profit", "Financial Express", "The Financial Express",
    "The Indian Express", "The Times of India", "Hindustan Times",
}  # fmt: skip

_CURRENCY = r"(?:₹|\brs\.?|\binr\b|\brupees\b|us\$|\$|\busd\b)"
_AMOUNT = re.compile(
    rf"(?P<cur>{_CURRENCY})?\s*(?P<num>\d[\d,]*(?:\.\d+)?)\s*-?\s*"
    r"(?P<unit>lakh crores?|lakh cr|crores?|crs?\b|lakhs?|lacs?|millions?|mn|billions?|bn|trillion)?",
    re.I,
)
_PERCENT = re.compile(r"(\d[\d,]*(?:\.\d+)?)\s*(?:%|per cent|percent)", re.I)
_FALL = re.compile(r"\b(?:down|fall|falls|fell|declin\w*|drop\w*|lower|decreas\w*|slip\w*|plung\w*)\b|-\s*\d", re.I)


def normalise(text: str) -> str:
    text = text.replace("\u2019", "'").replace("\u2018", "'").replace("\u201c", '"').replace("\u201d", '"')
    return re.sub(r"\s+", " ", text).strip().lower()


def quoted(quote: str | None, source: str) -> bool:
    return bool(quote and quote.strip()) and normalise(quote) in normalise(source)


def to_crore(quote: str) -> float | None:
    """Convert a quoted money amount to crore rupees. None if the currency or unit is unclear."""
    for m in _AMOUNT.finditer(quote):
        unit, cur = (m["unit"] or "").lower(), (m["cur"] or "").lower()
        if not cur and not unit:
            continue
        value = float(m["num"].replace(",", ""))
        foreign = "$" in cur or cur == "usd"
        indian_unit = unit.startswith(("cr", "lakh", "lac"))
        if not cur and not indian_unit:
            return None  # "500 million" of an unstated currency
        if unit.startswith("lakh cr"):
            crore = value * 1e5
        elif unit.startswith("cr"):
            crore = value
        elif unit.startswith(("lakh", "lac")):
            crore = value / 100
        elif unit.startswith(("million", "mn")):
            crore = value / 10
        elif unit.startswith(("billion", "bn")):
            crore = value * 100
        elif unit == "trillion":
            crore = value * 1e5
        else:
            crore = value / 1e7
        return crore * config.USD_INR if foreign else crore
    return None


def percent(quote: str) -> float | None:
    m = _PERCENT.search(quote)
    if not m:
        return None
    value = float(m.group(1).replace(",", ""))
    return -value if _FALL.search(quote) else value


_QUARTER_ENDS = {1: (6, 30), 2: (9, 30), 3: (12, 31), 4: (3, 31)}
_END_MONTHS = {"mar": 4, "jun": 1, "sep": 2, "dec": 3}
_ORDINALS = {"first": 1, "second": 2, "third": 3, "fourth": 4}
_FY = re.compile(r"(?:fy|financial year|fiscal(?: year)?)\s*'?(\d{4}|\d{2})(?:\s*[-/]\s*(\d{4}|\d{2}))?(?!\d)")
_QUARTER = re.compile(r"\bq\s*([1-4])(?!\d)|\b([1-4])\s*q(?![a-eg-z])|\b(first|second|third|fourth) quarter")
_HALF = re.compile(r"\bh\s*([12])(?!\d)|\b(first|second) half")
_NUMERIC_DATE = re.compile(r"\b\d{1,2}[./-](\d{1,2})[./-](\d{4})\b")
_END_MONTH = re.compile(r"\b(mar|jun|sep|dec)[a-z]*\b(?:\s+\d{1,2}(?:st|nd|rd|th)?\b)?[\s,']*(\d{4})?")


def results_period(quote: str, today: date) -> date | None:
    """Last day of the quarter or year that results are for. The latest one named, as others are comparisons.

    Assumes a financial year ending in March. Without a year, the latest such quarter that has ended.
    """
    text = normalise(quote)
    found: list[date] = []

    def add(quarter: int, year: int | None) -> None:
        month, day = _QUARTER_ENDS[quarter]
        if year is None:
            year = today.year if date(today.year, month, day) <= today else today.year - 1
        found.append(date(year, month, day))

    years = []
    for m in _FY.finditer(text):
        year = int(m[2] or m[1])
        years.append(year if year > 99 else 2000 + year)
    year = max(years, default=None)
    quarters = [int(m[1] or m[2] or _ORDINALS[m[3]]) for m in _QUARTER.finditer(text)]
    quarters += [2 * int(m[1] or _ORDINALS[m[2]]) for m in _HALF.finditer(text)]
    for quarter in quarters:
        add(quarter, year if year is None or quarter == 4 else year - 1)
    dated = [(q, int(m[2])) for m in _NUMERIC_DATE.finditer(text) for q, (month, _) in _QUARTER_ENDS.items() if int(m[1]) == month]
    for m in _END_MONTH.finditer(text):
        if m[2]:
            dated.append((_END_MONTHS[m[1]], int(m[2])))
        elif not quarters:
            add(_END_MONTHS[m[1]], None)
    if dated:  # a full date is clearer than a quarter's number
        found.clear()
        for quarter, year in dated:
            add(quarter, year)
    if not found and year:
        add(4, year)
    return max((d for d in found if d <= today), default=None)


def verification(official: bool, publishers: set[str], facts: dict) -> str:
    """Status from the evidence we hold. Articles saying a filing exists are not the filing."""
    if facts["company_response"] == "denied":
        return "DENIED"
    if facts["reports_conflict"] and not official:
        return "CONTRADICTED"
    if official:
        return "CONFIRMED"
    if facts["attribution"] == "anonymous_source" or facts["stage"] == "rumour":
        return "UNVERIFIED"
    return "CREDIBLE_UNCONFIRMED" if publishers & CREDIBLE_PUBLISHERS else "UNVERIFIED"


CONFIDENCE = {"CONFIRMED": "high", "CREDIBLE_UNCONFIRMED": "medium"}


@dataclass
class Score:
    total: int
    parts: dict[str, int]
    amount_crore: float | None
    size_share: float | None  # yearly amount against yearly revenue
    flags: list[str] = field(default_factory=list)


def check_quotes(facts: dict, source: str) -> tuple[dict, list[str]]:
    """Drop every figure the LLM did not copy from the source."""
    facts, flags = dict(facts), []
    for name in ("main_amount_quote", "profit_change_quote", "results_period_quote", "timeline_quote"):
        if facts[name] and not quoted(facts[name], source):
            flags.append(f"{name.removesuffix('_quote')} not in source, ignored")
            facts[name] = None
    if facts["contract_years"] is not None and not _years_stated(facts["contract_years"], source):
        flags.append("contract length not in source, ignored")
        facts["contract_years"] = None
    if facts["counterparty"] and not quoted(facts["counterparty"], source):
        flags.append("counterparty not in source, ignored")
        facts["counterparty"] = None
    if not quoted(facts["evidence_quote"], source):
        flags.append("evidence quote not in source")
    return facts, flags


_NUMBER_WORDS = {1: "one", 2: "two", 3: "three", 4: "four", 5: "five", 6: "six", 7: "seven", 8: "eight", 9: "nine", 10: "ten"}


_LENGTH = re.compile(
    r"\b(?:over|for|across|spanning|period of|duration of|tenure of)\s+(?:an?\s+|the\s+)?(?:period of\s+)?"
    rf"(\d{{1,2}}|{'|'.join(_NUMBER_WORDS.values())})[\s-]*(?:years?|yrs?)\b(?!\s+(?:old|ago))",
    re.I,
)


def length_reported(amount: float, reports: list[str]) -> float | None:
    """Contract length from another report of the same amount. The longest wins, to avoid overrating the order."""
    words = {w: n for n, w in _NUMBER_WORDS.items()}
    found = []
    for text in reports:
        amounts = (to_crore(m.group()) for m in _AMOUNT.finditer(text))
        if any(a is not None and abs(a - amount) <= 0.02 * amount for a in amounts):
            found += [float(words.get(y.lower()) or y) for y in _LENGTH.findall(text)]
    return max((y for y in found if y > 0), default=None)


def _years_stated(years: float, source: str) -> bool:
    if years <= 0:
        return False
    options = [rf"{years:g}(?:\.0)?\W*(?:\(\w+\)\W*)?(?:years?|yrs?)", rf"{years * 12:g}\W*(?:\(\w+\)\W*)?months?"]
    if years in _NUMBER_WORDS:
        options.append(rf"{_NUMBER_WORDS[years]}\W*(?:\(\d+\)\W*)?years?")
    return any(re.search(rf"\b{o}\b", source, re.I) for o in options)


def news_quality(facts: dict, financials: Financials | None, today: date, days_old: int, repeated: bool) -> Score:
    """Score checked facts from 0 to 100. `repeated` means our own records show the same event."""
    flags: list[str] = []
    amount = to_crore(facts["main_amount_quote"]) if facts["main_amount_quote"] else None
    share = None
    size = 0.0

    if financials is None:
        flags.append("no company revenue on record")
    else:
        age = (today.year - financials.period_end.year) * 12 + today.month - financials.period_end.month
        if age > config.FINANCIALS_MAX_AGE_MONTHS:
            flags.append(f"company revenue is {age} months old, not used")
        elif amount is not None and facts["main_amount_kind"] in ("order_value", "deal_value", "investment"):
            share = amount / max(1.0, facts["contract_years"] or 1.0) / financials.revenue
            # A plan or a low bid may never become a deal, so it earns only part of the size points.
            size = min(1.0, share / config.FULL_SIZE_REVENUE_SHARE) * STAGE_WEIGHT[facts["stage"]]
            if STAGE_WEIGHT[facts["stage"]] < 1:
                flags.append(f"{facts['stage']}, not signed: size points reduced")

    if facts["category"] == "earnings" and facts["profit_change_quote"]:
        change = percent(facts["profit_change_quote"])
        if change is not None and change > 0:
            size = max(size, min(1.0, change / config.FULL_SIZE_PROFIT_CHANGE))
    old_results = False
    if facts["category"] == "earnings":
        period = results_period(facts["results_period_quote"], today) if facts["results_period_quote"] else None
        if period is None:
            flags.append("results period not known")
        elif today - period > timedelta(days=config.RESULTS_MAX_AGE_DAYS):
            old_results, size = True, 0.0
            flags.append(f"old results, for the period to {period:%d %b %Y}")
    if size == 0 and facts["category"] in ("order_win", "acquisition", "earnings"):
        flags.append("size not known")

    newness = 0.0 if repeated or old_results else NOVELTY_WEIGHT[facts["novelty"]]
    if days_old >= 1:  # weekend and holiday news has had time to be read
        newness *= 0.5
    category = facts["category"]
    if facts["main_amount_kind"] == "loan_given" and category in LOAN_AS_OTHER:
        category = "other"
        flags.append("a loan given, not an order")
    # Order, amount, customer and timing are what make a disclosure checkable.
    detail = 0.4 * (amount is not None) + 0.3 * bool(facts["counterparty"]) + 0.3 * bool(facts["timeline_quote"])

    parts = {
        "size": round(config.SIZE_POINTS * size),
        "category": round(config.CATEGORY_POINTS * CATEGORY_WEIGHT[category]),
        "newness": round(config.NEWNESS_POINTS * newness),
        "stage": round(config.STAGE_POINTS * STAGE_WEIGHT[facts["stage"]]),
        "detail": round(config.DETAIL_POINTS * detail),
    }
    return Score(sum(parts.values()), parts, amount, share, flags)
