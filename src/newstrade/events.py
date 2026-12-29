"""Decide whether two reports describe the same company event. Adapted from stockpro."""

from __future__ import annotations

import re
from difflib import SequenceMatcher

EVENT_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("order_win", ("bags order", "bags orders", "wins order", "order win", "secures order", "work order", "order worth", "order from", "letter of award", "awarded contract", "receipt of order", "bagging/receiving of orders")),
    ("approval", ("usfda", "fda approval", "sebi approval", "rbi approval", "receives approval", "gets approval")),
    ("acquisition", ("acquires", "acquire", "acquisition", "merger", "amalgamation", "takeover", "joint venture", "stake buy")),
    ("penalty", ("penalty", "fined", "show cause", "import alert", "form 483")),
    ("earnings", ("net profit", "financial results", "ebitda", "q1 results", "q2 results", "q3 results", "q4 results")),
    ("capex", ("capex", "capacity expansion", "new plant", "greenfield")),
    ("payout", ("dividend", "buyback", "bonus issue", "stock split")),
    ("management", ("appoints", "appointment", "resigns", "resignation")),
    ("board_meeting", ("board meeting", "trading window", "postal ballot")),
)

SEQUENCE_THRESHOLD = 0.62
OVERLAP_THRESHOLD = 0.45

# "bags ₹800 crore order", "wins multiple orders", with a few words in between.
_ORDER_WIN = re.compile(r"\b(?:bags?|wins?|secures?|receives?|gets)\b(?:\W+\S+){0,6}?\W+(?:orders?|contracts?)\b(?! of)")
_TAX = re.compile(r"\b(?:gst|tax|demand|penalty)\b")  # "gets GST demand order" is not a win

_BOILERPLATE = re.compile(
    r"\bhas (?:informed|submitted to) the exchange\b(?: regarding| about| that)?|\|?\s*subject\s*:", re.I
)
_STOPWORDS = frozenset(
    "the and for with from into over after under amid says said has have its will was are "
    "report reports reported stock stocks share shares price market markets india indian news "
    "update today ltd limited company exchange informed regarding".split()
)


def event_type(text: str) -> str:
    low = text.lower()
    if _ORDER_WIN.search(low) and not _TAX.search(low):
        return "order_win"
    for name, keywords in EVENT_KEYWORDS:
        if any(re.search(rf"(?<!\w){re.escape(k)}(?!\w)", low) for k in keywords):
            return name
    return "general"


def event_text(title: str, body: str, exchange_filing: bool) -> str:
    """The part that says what happened. For filings that is the body, not the title."""
    if exchange_filing:
        text = body.replace(title, " ")
        return re.sub(r"\s+", " ", _BOILERPLATE.sub(" ", text)).strip(" .|") or title
    return title


def _tokens(text: str, company: str) -> set[str]:
    company_words = set(re.findall(r"[a-z0-9]+", company.lower()))
    words = re.findall(r"[a-z0-9]+", text.lower())
    return {
        w for w in words if (len(w) >= 3 or w.isdigit()) and w not in _STOPWORDS and w not in company_words
    }


def same_event(a: str, b: str, company: str) -> bool:
    """Compare two event texts about one company.

    The company's own name is removed first, since sharing it proves nothing.
    """
    ta, tb = _tokens(a, company), _tokens(b, company)
    if min(len(ta), len(tb)) < 2:
        return False
    type_a, type_b = event_type(a), event_type(b)
    if "general" not in (type_a, type_b) and type_a != type_b:
        return False
    if len(ta & tb) / len(ta | tb) >= OVERLAP_THRESHOLD:
        return True
    sa, sb = " ".join(sorted(ta)), " ".join(sorted(tb))
    return len(ta & tb) >= 2 and SequenceMatcher(None, sa, sb).ratio() >= SEQUENCE_THRESHOLD
