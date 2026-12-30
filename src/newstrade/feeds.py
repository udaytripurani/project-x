"""Fetch and parse RSS feeds. Adapted from stockpro.news_collector."""

from __future__ import annotations

import hashlib
import html
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse
from zoneinfo import ZoneInfo

import requests
from defusedxml import ElementTree

from newstrade import upstox
from newstrade.sources import Source
from newstrade.universe import Universe

IST = ZoneInfo("Asia/Kolkata")
USER_AGENT = "news-client/1.0"
MAX_FEED_BYTES = 30_000_000  # BSE's feed grows through the day
CLOCK_TOLERANCE = timedelta(minutes=5)
CUT_OFF_TRIES = 3  # NSE sometimes sends a feed that stops partway through
CUT_OFF_WAIT = 3  # seconds

_TRACKING = {"fbclid", "gclid", "ocid", "cmpid"}
_BSE_FUND = re.compile(r"9\d{6}")  # BSE codes of mutual fund plans, which post thousands of prices a day
_DATE_FORMATS = ("%d-%b-%Y %H:%M:%S", "%d-%b-%Y %H:%M")


@dataclass
class Item:
    id: str
    source: str
    publisher: str
    official: bool
    exchange_filing: bool
    title: str
    body: str
    link: str
    published_raw: str
    published_at: datetime | None  # None means unknown or untrusted: cannot signal
    first_seen_at: datetime
    symbols: list[str] = field(default_factory=list)


@dataclass
class FetchResult:
    source: Source
    checked_at: datetime
    status: str  # "ok", "unchanged" or "failed"
    http_status: int | None = None
    items: list[Item] = field(default_factory=list)
    etag: str | None = None
    last_modified: str | None = None
    latency_ms: int = 0
    error: str = ""


def parse_time(raw: str) -> datetime | None:
    """Parse a feed time into IST. Times without a timezone are taken as IST."""
    raw = raw.strip()
    parsed: datetime | None = None
    for fmt in _DATE_FORMATS:
        try:
            parsed = datetime.strptime(raw, fmt)
            break
        except ValueError:
            pass
    if parsed is None and re.search(r"\d:\d\d", raw):  # a bare date is not a publish time
        for parser in (datetime.fromisoformat, parsedate_to_datetime):
            try:
                parsed = parser(raw)
                break
            except (ValueError, TypeError):
                pass
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=IST)
    return parsed.astimezone(IST)


def clean_text(raw: str) -> str:
    text = re.sub(r"<[^>]+>", " ", html.unescape(raw))
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def canonical_url(url: str) -> str:
    url = url.strip()
    if not url:
        return ""
    p = urlparse(url)
    query = sorted(
        (k, v)
        for k, v in parse_qsl(p.query)
        if k.lower() not in _TRACKING and not k.lower().startswith("utm_")
    )
    return urlunparse((p.scheme.lower(), p.netloc.lower(), p.path.rstrip("/"), "", urlencode(query), ""))


def item_id(source: Source, title: str, body: str, link: str) -> str:
    """Stable identity, so an item is stored once however often it is polled.

    Filings use every field: two filings by one company share a title, and some NSE feeds
    give all items the same link. Media articles use the link, so edits are not new items.
    """
    parts = (title, body, link) if source.official or not link else (link,)
    return hashlib.sha256("\x1f".join((source.name, *parts)).encode()).hexdigest()[:24]


def parse_feed(content: bytes, source: Source, universe: Universe, seen_at: datetime) -> list[Item]:
    root = ElementTree.fromstring(content.lstrip())
    items: dict[str, Item] = {}
    for node in root.iter("item"):
        bse_code = (node.findtext("scripcode") or "").strip()
        if _BSE_FUND.fullmatch(bse_code):
            continue
        title = clean_text(node.findtext("title") or "").removesuffix(f"({bse_code})").strip()
        if not title:
            continue
        publisher = clean_text(node.findtext("source") or "") or source.publisher
        title = title.removesuffix(f" - {publisher}")  # added by Google News
        body = clean_text(node.findtext("description") or "")[:4000]
        link = canonical_url(node.findtext("link") or "")
        raw_time = (node.findtext("pubDate") or "").strip()
        published = parse_time(raw_time) if source.reliable_times else None
        if published and published > seen_at + CLOCK_TOLERANCE:
            published = None  # a future time is wrong, whatever the cause
        symbols = (
            universe.match_filing(title, link, bse_code)
            if source.exchange_filing
            # Google's bodies are headlines of other articles, so they never count.
            else universe.match_headline(title, "" if source.publisher == "Google News" else body)
        )
        ident = item_id(source, title, body, link)
        items[ident] = Item(
            id=ident,
            source=source.name,
            publisher=publisher,
            official=source.official,
            exchange_filing=source.exchange_filing,
            title=title,
            body=body,
            link=link,
            published_raw=raw_time,
            published_at=published,
            first_seen_at=seen_at,
            symbols=symbols,
        )
    return list(items.values())


def upstox_items(articles: list[dict], source: Source, universe: Universe, seen_at: datetime) -> list[Item]:
    items = []
    for a in articles:
        title, body = clean_text(a["heading"]), clean_text(a.get("summary") or "")
        link = canonical_url(a["article_link"])
        published = datetime.fromtimestamp(a["published_time"] / 1000, IST)
        items.append(
            Item(
                id=item_id(source, title, body, link),
                source=source.name,
                publisher=source.publisher,
                official=False,
                exchange_filing=False,
                title=title,
                body=body,
                link=link,
                published_raw=str(a["published_time"]),
                published_at=published if published <= seen_at + CLOCK_TOLERANCE else None,
                first_seen_at=seen_at,
                # Upstox also tags stocks that are only mentioned, so its tags are not used.
                symbols=universe.match_headline(title, body),
            )
        )
    return items


def fetch(
    source: Source,
    universe: Universe,
    etag: str | None = None,
    last_modified: str | None = None,
    get: Callable[..., requests.Response] = requests.get,
) -> FetchResult:
    """Fetch one feed. Never raises: failures are returned so one source cannot stop others."""
    started = time.monotonic()
    result = FetchResult(source, datetime.now(IST), "failed")
    headers = {"User-Agent": USER_AGENT}
    if etag:
        headers["If-None-Match"] = etag
    if last_modified:
        headers["If-Modified-Since"] = last_modified
    try:
        if source.kind == "upstox":
            articles = upstox.news_articles(universe)
            result.checked_at = datetime.now(IST)
            result.items = upstox_items(articles, source, universe, result.checked_at)
            result.status = "ok"
            result.latency_ms = int((time.monotonic() - started) * 1000)
            return result
        for attempt in range(1, CUT_OFF_TRIES + 1):
            resp = get(source.url, headers=headers, timeout=(5, 20))
            result.checked_at = datetime.now(IST)
            result.http_status = resp.status_code
            if resp.status_code == 304:
                result.status = "unchanged"
            elif resp.status_code != 200:
                result.error = f"HTTP {resp.status_code}"
            elif len(resp.content) > MAX_FEED_BYTES:
                result.error = f"feed too large: {len(resp.content)} bytes"
            else:
                try:
                    result.items = parse_feed(resp.content, source, universe, result.checked_at)
                except ElementTree.ParseError:
                    if attempt == CUT_OFF_TRIES:
                        raise
                    time.sleep(CUT_OFF_WAIT)
                    continue
                result.etag = resp.headers.get("ETag")
                result.last_modified = resp.headers.get("Last-Modified")
                result.status = "ok"
            break
    except Exception as exc:  # noqa: BLE001 - reported through the result
        result.error = f"{type(exc).__name__}: {str(exc)[:200]}"
    result.latency_ms = int((time.monotonic() - started) * 1000)
    return result
