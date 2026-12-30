"""Nifty 500 list and mapping of news text to NSE symbols."""

from __future__ import annotations

import csv
import re
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

NIFTY500_URL = "https://nsearchives.nseindia.com/content/indices/ind_nifty500list.csv"
ALL_EQUITIES_URL = "https://nsearchives.nseindia.com/content/equities/EQUITY_L.csv"
BSE_CODES_URL = "https://assets.upstox.com/market-quote/instruments/exchange/BSE.json.gz"

# Extra names used in headlines. Ignored if the symbol is not in the loaded list.
ALIASES: dict[str, tuple[str, ...]] = {
    "TCS": ("Tata Consultancy",),
    "SBIN": ("SBI",),
    "BHARTIARTL": ("Airtel",),
    "LT": ("L&T", "Larsen and Toubro"),
    "KOTAKBANK": ("Kotak Bank",),
    "HINDUNILVR": ("HUL",),
    "MARUTI": ("Maruti Suzuki",),
    "SUNPHARMA": ("Sun Pharma",),
    "M&M": ("Mahindra and Mahindra",),
    "POWERGRID": ("Power Grid",),
    "ADANIPORTS": ("Adani Ports",),
    "HCLTECH": ("HCL Tech", "HCLTech"),
    "DRREDDY": ("Dr Reddy's", "Dr Reddys", "Dr. Reddy's"),
    "ULTRACEMCO": ("UltraTech",),
    "TITAN": ("Titan",),
    "RELIANCE": ("RIL", "Reliance Industries"),
    "SBICARD": ("SBI Card", "SBI Cards"),
    "INDIGO": ("IndiGo",),
    "NYKAA": ("Nykaa",),
    "PAYTM": ("Paytm",),
    "DMART": ("DMart",),
    "ETERNAL": ("Zomato",),
    "TATAPOWER": ("Tata Power",),
    "BALRAMCHIN": ("Balrampur Chini",),
    "IOC": ("Indian Oil",),
    "VAML": ("Vedanta Aluminium",),
    "GROWW": ("Groww",),
    "LENSKART": ("Lenskart",),
    "OLAELEC": ("Ola Electric",),
    "LLOYDSME": ("Lloyds Metals",),
    "TDPOWERSYS": ("TD Power",),
}

# Names that contain a listed company's name but are not that company.
NOT_COMPANIES = (
    "Reserve Bank of India",
    "SBI Funds",
    "SBI Mutual Fund",
    "SBI Securities",
    "SBI Capital",
    "SBI Research",
    "Vedanta Group",
    "Vedanta group",
    "Groww Mutual Fund",
)

# Endings that headlines usually drop: "HDFC Life Insurance Company" becomes "HDFC Life".
_GENERIC_ENDINGS = frozenset(
    "co company corp corporation industries enterprises insurance general financial services "
    "technologies laboratories pharmaceuticals international india".split()
)
# Brokers quoted in headlines about other companies. Only their full names count.
_NO_SHORT_NAME = frozenset({"MOTILALOFS"})

# Lists and market commentary, which are not events at any one company.
_ROUNDUP = re.compile(
    r"\bstocks? (?:to|in) (?:watch|buy|sell|news|focus)\b|\b(?:among|these|top|other) \d+ (?:\w+ )?stocks\b"
    r"|\b\d+ (?:\w+ )?stocks\b|\b(?:sensex|nifty)\b|\bstock market\b|\bmultibaggers?\b|\btop picks\b|\btech picks\b",
    re.I,
)
MAX_COMPANIES_PER_HEADLINE = 3

# Lists that are an event at every company named: stocks entering or leaving F&O or an index.
_CHANGE = (
    r"\b(?:enter(?:s|ing)?|join(?:s|ing)?|add(?:ed)?|includ(?:e|ed|ing)|inclusions?|entrants?|introduc(?:e|es|ing)"
    r"|exit(?:s|ing)?|exclud(?:e|ed|ing)|exclusions?|removed?|dropped|replaces?)\b"
)
_FNO = re.compile(r"\bF&O\b|\bfutures (?:and|&) options\b", re.I)
_SEVERAL = re.compile(
    r"\b(?:\d+|two|three|four|five|six|seven|eight|nine|ten) (?:\w+ )?(?:stocks|others|companies)\b"
    r"|\bothers\b|\bother stocks\b|\bstocks list\b|\bfull list\b",
    re.I,
)
_INDEX_CHANGE = re.compile(
    r"\bMSCI\b.*\b(?:index|indices|rejig|rebalancing|review)\b"
    r"|\b(?:nifty|sensex)\b[\w\s]*\b(?:rejig|reshuffle|reconstitution|rebalancing|inclusions?|exclusions?)\b",
    re.I,
)
_CHANGED = re.compile(_CHANGE, re.I)
_NOT_A_CHANGE = re.compile(r"\b(?:ban|margins?|expiry)\b", re.I)  # "5 stocks enter F&O ban" is daily routine

# Names that are also ordinary words, or are shared with other companies.
# They count only if one of the context words is present.
_SHARE_CONTEXT = ("ltd", "limited", "share", "shares", "stock", "stocks", "nse", "bse", "f&o", "nifty", "msci")
AMBIGUOUS: dict[str, tuple[str, ...]] = {
    "titan": _SHARE_CONTEXT + ("jewellery", "tanishq", "watches", "tata"),
    "bel": _SHARE_CONTEXT + ("defence", "defense", "electronics", "navratna"),
    "ril": _SHARE_CONTEXT + ("reliance", "ambani", "jio"),
    "eternal": _SHARE_CONTEXT + ("zomato", "blinkit", "goyal"),
    "trent": _SHARE_CONTEXT + ("zudio", "westside", "tata"),
    "trident": _SHARE_CONTEXT + ("textile",),
    "astral": _SHARE_CONTEXT + ("pipes",),
    "cupid": _SHARE_CONTEXT,
    "nava": _SHARE_CONTEXT + ("power",),
    "atul": ("atul ltd", "atul limited", "atul shares", "atul stock"),
    "acc": _SHARE_CONTEXT + ("cement", "adani", "ambuja"),
    "iti": _SHARE_CONTEXT + ("telecom", "bsnl"),
    "rec": _SHARE_CONTEXT + ("power", "pfc", "bonds"),
    "idea": ("vodafone",),
    "oil": ("oil india",),
    # Market commentary mentions the exchange itself far more often than its stock.
    "bse": ("bse ltd", "bse limited", "bse shares", "bse share price", "bse stock price"),
}

_SUFFIX = re.compile(r"\b(ltd|limited)\b\.?", re.I)


@dataclass(frozen=True)
class Stock:
    symbol: str
    name: str
    sector: str
    isin: str


def company_key(name: str) -> str:
    """Key for exact company-name matches, ignoring case, punctuation and Ltd/Limited."""
    name = _SUFFIX.sub(" ", name.lower().replace("&", " and "))
    name = re.sub(r"^\s*the\s+", "", name)
    return re.sub(r"[^a-z0-9]+", "", name)


def _short_name(name: str) -> str | None:
    """Drop generic endings, keeping at least two words."""
    words = _SUFFIX.sub("", name).strip(" .").split()
    full = len(words)
    while len(words) > 2 and words[-1].strip("().,").lower() in _GENERIC_ENDINGS:
        words.pop()
    if len(words) == full or words[-1].lower() in ("of", "and", "&"):  # "State Bank of"
        return None
    return " ".join(words)


def _phrase_pattern(phrase: str, exact: bool) -> str:
    """Regex for a name. Unless `exact`, capitals may differ inside words: "YES Bank", "RailTel".

    The first letter of each word must still be a capital, so "Indian oil imports" is not Indian Oil.
    """
    parts = re.split(r"[\s\-]+", phrase.strip())
    if exact:
        return r"[\s\-]+".join(re.escape(p) for p in parts)
    return r"[\s\-]+".join(
        "(?:&|(?i:and))" if p.lower() in ("&", "and")
        else f"(?i:{re.escape(p)})" if p[0].islower() or p.lower() == "of"
        else f"{re.escape(p[0])}(?i:{re.escape(p[1:])})"
        for p in parts
    )  # fmt: skip


def is_list_event(headline: str) -> bool:
    """Whether a headline announces stocks entering or leaving F&O or an index."""
    if not _CHANGED.search(headline) or _NOT_A_CHANGE.search(headline):
        return False
    return bool((_FNO.search(headline) and _SEVERAL.search(headline)) or _INDEX_CHANGE.search(headline))


def _has_context(text: str, words: Iterable[str]) -> bool:
    return any(re.search(rf"\b{re.escape(w)}\b", text, re.I) for w in words)


class Universe:
    def __init__(self, stocks: Iterable[Stock], other_companies: Iterable[str] = ()):
        """`other_companies` are names outside the universe. Matching them too stops
        "Cyient DLM" from being read as "Cyient"."""
        self.stocks = {s.symbol: s for s in stocks}
        self.bse_codes: dict[str, str] = {}  # BSE code to symbol
        self._by_key = {company_key(s.name): s.symbol for s in self.stocks.values()}

        # Phrase to symbol, or None for a known name that must not count.
        phrases: dict[str, str | None] = {}
        for name in other_companies:
            if company_key(name) not in self._by_key:
                phrases[_SUFFIX.sub("", name).strip(" .")] = None
        for s in self.stocks.values():
            phrases[s.symbol] = s.symbol
            short = _short_name(s.name)
            if short and s.symbol not in _NO_SHORT_NAME:
                # Two companies with one short name: neither may use it.
                phrases[short] = None if phrases.get(short, s.symbol) != s.symbol else s.symbol
        for symbol, names in ALIASES.items():
            if symbol in self.stocks:
                phrases.update({n: symbol for n in names})
        for s in self.stocks.values():  # full names win over symbols and aliases
            phrases[_SUFFIX.sub("", s.name).strip(" .")] = s.symbol
        phrases.update(dict.fromkeys(NOT_COMPANIES))
        self._phrases = {p: sym for p, sym in phrases.items() if len(p) >= 3}

        # Symbols and one-word names in capitals match only as written: "Clean" is not CLEAN.
        exact = {p for p in self._phrases if p in self.stocks or (p.isupper() and len(p.split()) == 1)}
        # Longest first, so "HDFC Life Insurance" is not also read as a shorter name.
        ordered = sorted(self._phrases, key=len, reverse=True)
        self._lookup = {self._fold(p): self._phrases[p] for p in ordered if p not in exact}
        self._lookup |= {self._norm(p): self._phrases[p] for p in exact}
        self._regex = (
            re.compile(r"(?<![\w&])(" + "|".join(_phrase_pattern(p, p in exact) for p in ordered) + r")(?![\w&])")
            if ordered
            else None
        )

    @staticmethod
    def _norm(phrase: str) -> str:
        return re.sub(r"[\s\-]+", " ", phrase.strip())

    @classmethod
    def _fold(cls, phrase: str) -> str:
        return cls._norm(phrase).lower().replace("&", "and")

    @classmethod
    def from_csv(cls, path: Path, all_equities: Path) -> Universe:
        with path.open(encoding="utf-8-sig", newline="") as f:
            rows = list(csv.DictReader(f))
        stocks = [
            Stock(r["Symbol"].strip(), r["Company Name"].strip(), r["Industry"].strip(), r["ISIN Code"].strip())
            for r in rows
        ]
        if len(stocks) < 450:
            raise ValueError(f"{path} has only {len(stocks)} stocks; expected about 500")
        with all_equities.open(encoding="utf-8-sig", newline="") as f:
            others = [r["NAME OF COMPANY"].strip() for r in csv.DictReader(f)]
        if len(others) < 1500:
            raise ValueError(f"{all_equities} has only {len(others)} companies; expected about 2,000")
        return cls(stocks, others)

    def add_bse_codes(self, isins: dict[str, str]) -> None:
        """Link BSE codes to our stocks. Both exchanges use the same ISIN for a share."""
        by_isin = {s.isin: s.symbol for s in self.stocks.values()}
        self.bse_codes = {code: by_isin[isin] for code, isin in isins.items() if isin in by_isin}

    def match_headline(self, text: str, body: str = "") -> list[str]:
        """Symbols a headline is about, in order. Empty for stock tips and market commentary.

        `body` is read only when the headline announces a list event, since the headline then
        often names a few of the companies and the body all of them.
        """
        if is_list_event(text):
            return self._companies(f"{text}. {body}")
        if _ROUNDUP.search(text):
            return []
        found = self._companies(text)
        return found if len(found) <= MAX_COMPANIES_PER_HEADLINE else []

    def _companies(self, text: str) -> list[str]:
        text = text.replace("\u2019", "'")
        if self._regex is None:
            return []
        found: list[str] = []
        for m in self._regex.finditer(text):
            phrase = self._norm(m.group(1))
            context = AMBIGUOUS.get(phrase.lower())
            if context and not _has_context(text, context):
                continue
            symbol = self._lookup[phrase] if phrase in self._lookup else self._lookup[self._fold(phrase)]
            if symbol and symbol not in found:
                found.append(symbol)
        return found

    def match_filing(self, company: str, link: str, bse_code: str = "") -> list[str]:
        """Symbol of the company that made an exchange filing.

        NSE puts a symbol at the start of the attachment name, but it can be an old one,
        so the company name is tried first.
        """
        if bse_code in self.bse_codes:
            return [self.bse_codes[bse_code]]
        company = re.sub(r"\s+-\s+Ex-Date:.*$", "", company, flags=re.I)
        symbol = self._by_key.get(company_key(company))
        if symbol is None:
            prefix = link.rsplit("/", 1)[-1].split("_", 1)[0].upper()
            symbol = prefix if prefix in self.stocks else None
        return [symbol] if symbol else []
