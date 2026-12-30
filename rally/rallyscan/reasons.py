"""The quick news check: articles on one stock from newstrade's stored news, Upstox and Google News.

The rules here only sort articles, so that the likeliest are shown to the AI. They never decide that a reason was found.
"""

from __future__ import annotations

import logging
import re
import sqlite3
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from urllib.parse import quote_plus

import requests
from newstrade import feeds, filings, upstox
from newstrade.events import event_text, event_type
from newstrade.market import stock_key
from newstrade.scoring import CREDIBLE_PUBLISHERS
from newstrade.sources import Source
from newstrade.universe import Stock, Universe

from rallyscan.web import MAX_CHARS, Result

log = logging.getLogger("rallyscan")

_NOT_A_REASON = {"board_meeting", "management", "penalty"}
_TALK_CATEGORIES = {"analyst_view", "price_commentary"}
RANK = {"news": 0, "talk": 1, "none": 2}
MAX_CANDIDATES = 6
Candidate = tuple[str, Result]  # news or talk, and the article


@dataclass(frozen=True)
class Reason:
    kind: str  # news, talk (articles that name no event) or none
    text: str = ""
    link: str = ""
    published_at: str = ""
    source: str = ""


NONE = Reason("none")


class Unavailable(RuntimeError):
    """A source could not be searched."""


class Gate:
    """Spaces out Google searches and stops them after a refusal: newstrade's own Google feeds share the address."""

    def __init__(self, gap: float = 5.0, back_off: float = 1800.0):
        self.gap, self.back_off = gap, back_off
        self._lock = threading.Lock()
        self._next = self._blocked_until = 0.0

    def enter(self) -> None:
        with self._lock:
            now = time.monotonic()
            if now < self._blocked_until:
                raise Unavailable("Google News is refusing searches")
            start = max(now, self._next)
            self._next = start + self.gap
        time.sleep(start - now)

    def refused(self) -> None:
        with self._lock:
            self._blocked_until = time.monotonic() + self.back_off


google = Gate()


def classify(title: str, body: str = "", filing: bool = False, publisher: str = "") -> str | None:
    """news, talk, or None if it cannot explain a rally.

    Most articles about a rising stock only describe the rise, in endless wordings. So an article counts
    as news only if its headline names an event and a credible publisher ran it; the rest is talk.
    """
    if filing and filings.is_routine(body):
        return None
    kind = event_type(event_text(title, body, filing))
    if kind in _NOT_A_REASON:
        return None
    return "news" if filing or (kind != "general" and publisher in CREDIBLE_PUBLISHERS) else "talk"


def best(found: list[Reason]) -> Reason:
    """Real news before price talk, then the latest."""
    if not found:
        return NONE
    top = min(RANK[r.kind] for r in found)
    return max((r for r in found if RANK[r.kind] == top), key=lambda r: r.published_at)


def stored(path: Path, symbol: str, since: datetime, until: datetime) -> list[Reason]:
    """What newstrade already knew, for replays. Its database is opened read-only."""
    db = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=10)
    db.row_factory = sqlite3.Row
    try:
        rows = db.execute(
            "SELECT i.title, i.body, i.link, i.published_at, i.publisher, i.exchange_filing,"
            " a.sentiment, a.category, a.about_company, a.summary"
            " FROM events e JOIN event_items x ON x.event_id=e.id JOIN items i ON i.id=x.item_id"
            " LEFT JOIN analyses a ON a.event_id=e.id AND a.analysed_at<=:until"
            " WHERE e.symbol=:symbol AND i.published_at>=:since AND i.published_at<=:until AND i.first_seen_at<=:until",
            {"symbol": symbol, "since": since.isoformat(), "until": until.isoformat()},
        ).fetchall()
    finally:
        db.close()
    found = []
    for r in rows:
        kind = classify(r["title"], r["body"], bool(r["exchange_filing"]), r["publisher"])
        if r["sentiment"]:  # newstrade's analysis has read the text, so it decides
            if r["sentiment"] == "negative" or not r["about_company"]:
                continue
            if r["category"] in _TALK_CATEGORIES:
                kind = "talk"
            elif r["sentiment"] == "positive":
                kind = "news"
        if kind:
            text = r["summary"] or event_text(r["title"], r["body"], bool(r["exchange_filing"]))
            found.append(Reason(kind, text[:300], r["link"], r["published_at"], r["publisher"]))
    return found


def articles_stored(path: Path, symbol: str, since: datetime, until: datetime) -> list[Candidate]:
    """newstrade's stored items on one stock, with the text of filings it has read. Opened read-only."""
    db = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=10)
    try:
        letters = db.execute("SELECT 1 FROM sqlite_master WHERE name='filing_texts'").fetchone()
        text, join = ("COALESCE(f.text,'')", "LEFT JOIN filing_texts f ON f.item_id=i.id") if letters else ("''", "")
        rows = db.execute(
            f"SELECT DISTINCT i.title, i.body, i.link, i.publisher, i.published_at, i.official, i.exchange_filing, {text}"
            f" FROM events e JOIN event_items x ON x.event_id=e.id JOIN items i ON i.id=x.item_id {join}"
            " WHERE e.symbol=? AND i.published_at>=? AND i.published_at<=? AND i.first_seen_at<=?",
            (symbol, since.isoformat(), until.isoformat(), until.isoformat()),
        ).fetchall()
    finally:
        db.close()
    found = []
    for title, body, link, publisher, at, official, filing, letter in rows:
        if kind := classify(title, body, bool(filing), publisher):
            text = f"{title}. {body}\n{letter}".strip()[:MAX_CHARS]
            found.append((kind, Result(title, link, publisher, text, datetime.fromisoformat(at), bool(official))))
    return found


def from_items(items: list[feeds.Item], symbol: str, since: datetime, until: datetime) -> list[Candidate]:
    return [
        (kind, Result(i.title, i.link, i.publisher, f"{i.title}. {i.body}", i.published_at))
        for i in items
        if symbol in i.symbols and i.published_at and since <= i.published_at <= until and (kind := classify(i.title, publisher=i.publisher))
    ]


def from_upstox(stock: Stock, universe: Universe, since: datetime, until: datetime) -> list[Candidate]:
    keys = {"category": "instrument_keys", "instrument_keys": stock_key(stock)}
    articles = [a for rows in (upstox.get("/v2/news", keys).get("data") or {}).values() for a in rows]
    source = Source("upstox_news", "Upstox", "", kind="upstox")
    return from_items(feeds.upstox_items(articles, source, universe, until), stock.symbol, since, until)


def from_google(stock: Stock, universe: Universe, since: datetime, until: datetime) -> list[Candidate]:
    name = re.sub(r"\s*\b(?:Ltd|Limited)\b\.?", "", stock.name).strip(" .")
    query = quote_plus(f'"{name}" when:2d')
    source = Source("google_news_search", "Google News", f"https://news.google.com/rss/search?q={query}&hl=en-IN&gl=IN&ceid=IN:en")
    google.enter()
    result = feeds.fetch(source, universe)
    if result.status != "ok":
        if result.http_status in (403, 429, 503):
            google.refused()
        raise Unavailable(f"Google News: {result.error}")
    return from_items(result.items, stock.symbol, since, until)


def candidates(
    stock: Stock, universe: Universe, news_db: Path, since: datetime, until: datetime, use_google: bool = True
) -> tuple[list[Result], bool]:
    """Articles that may explain a rally, likeliest first, for the AI to judge. False if a source could not be searched."""
    looks = [
        lambda: articles_stored(news_db, stock.symbol, since, until),
        lambda: from_upstox(stock, universe, since, until),
    ]
    if use_google:
        looks.append(lambda: from_google(stock, universe, since, until))
    found, complete = [], True
    for look in looks:
        try:
            found += look()
        except (requests.RequestException, sqlite3.Error, RuntimeError, KeyError, ValueError) as exc:
            complete = False
            log.warning("news search for %s: %s", stock.symbol, exc if isinstance(exc, Unavailable) else type(exc).__name__)
    found.sort(key=lambda c: c[1].published_at, reverse=True)
    found.sort(key=lambda c: RANK[c[0]])
    unique: dict[str, Result] = {}
    for _, r in found:
        unique.setdefault(r.link, r)
    return list(unique.values())[:MAX_CANDIDATES], complete
