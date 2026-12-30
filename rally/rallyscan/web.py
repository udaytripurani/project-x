"""A web search tool for the LLM: one query in, dated results with their article text out.

It searches Bing News and the news newstrade has stored. It obeys robots.txt, uses its own name, and never
retries a site that refuses it.
"""

from __future__ import annotations

import html
import ipaddress
import json
import logging
import re
import socket
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import date, datetime
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import parse_qs, quote_plus, urljoin, urlparse
from urllib.robotparser import RobotFileParser

import requests
from defusedxml import ElementTree
from newstrade import filings
from newstrade.feeds import USER_AGENT, clean_text, parse_time

log = logging.getLogger("rallyscan")
MAX_BYTES = 3_000_000
MAX_CHARS = 6000
MIN_CHARS = 400  # less than this is not an article
READ_TOP = 4  # results of a search whose article is read
STORED_TOP = 4
TRACE_TOP = 2  # undated results of a search whose original is looked for
# Pages about a company in general, not articles.
_LANDING = re.compile(r"share-price|stock-price|/tags?/|/topics?/|/stocks?/[^/]*$|/quote/", re.I)
_BS_DATE = re.compile(r"-1(\d\d)(\d\d)(\d\d)\d{5}_\d\.html")  # Business Standard puts the date in its links
_SKIP = {"script", "style", "noscript", "nav", "header", "footer", "aside", "form", "svg", "button", "iframe"}
_COMMON = {"news", "today", "stock", "stocks", "share", "shares", "price", "india", "indian", "ltd", "limited", "december", "january", "2026", "2027", "why", "the", "and", "for"}
_BLOCK = {"p", "h1", "h2", "h3", "li", "article", "div", "br", "td"}


class Refused(Exception):
    """The page cannot or must not be read."""


@dataclass(frozen=True)
class Result:
    title: str
    link: str
    publisher: str
    text: str
    published_at: datetime | None = None  # None if the article does not say
    official: bool = False


class _Text(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.skipping = 0

    def handle_starttag(self, tag, attrs):
        self.skipping += tag in _SKIP
        if tag in _BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in _SKIP and self.skipping:
            self.skipping -= 1

    def handle_data(self, data):
        if not self.skipping:
            self.parts.append(data)


def readable(page: str) -> str:
    """Article text: sentences, without menus and one-word links."""
    for block in re.findall(r'"articleBody"\s*:\s*("(?:[^"\\]|\\.)*")', page):
        try:
            body = clean_text(json.loads(block))
        except ValueError:
            continue
        if len(body) >= MIN_CHARS:
            return body[:MAX_CHARS]
    parser = _Text()
    parser.feed(page)
    lines = (re.sub(r"\s+", " ", line).strip() for line in "".join(parser.parts).split("\n"))
    return "\n".join(dict.fromkeys(line for line in lines if len(line) >= 50))[:MAX_CHARS]


def publish_time(page: str) -> datetime | None:
    """The page's own publish time. A time without a timezone is not accepted."""
    for pattern in (
        r'\\*"datePublished\\*"\s*:\s*\\*"([^"\\]+)',  # some pages keep it as escaped JSON
        r'property=["\']article:published_time["\'][^>]*content=["\']([^"\']+)',
        r'content=["\']([^"\']+)["\'][^>]*property=["\']article:published_time["\']',
    ):
        for raw in re.findall(pattern, page):
            raw = html.unescape(raw).strip()
            if re.search(r"(?:Z|[+-]\d\d:?\d\d)$", raw) and (found := parse_time(raw)):
                return found
    return None


def link_date(url: str) -> date | None:
    """The day an article came out, if its address says so."""
    m = _BS_DATE.search(url) or re.search(r"/20(\d\d)/(\d\d)/(\d\d)/", url)
    try:
        return date(2000 + int(m[1]), int(m[2]), int(m[3])) if m else None
    except ValueError:
        return None


def same_title(a: str, b: str) -> bool:
    words = [set(re.findall(r"[a-z0-9]+", t.lower())) for t in (a, b)]
    return min(map(len, words)) >= 5 and len(words[0] & words[1]) / len(words[0] | words[1]) >= 0.7


def public(url: str) -> bool:
    """Only ordinary web addresses: never this computer or the local network."""
    p = urlparse(url)
    try:
        if p.scheme not in ("http", "https") or not p.hostname or p.username or p.port not in (None, 80, 443):
            return False
        found = socket.getaddrinfo(p.hostname, None, type=socket.SOCK_STREAM)
        return bool(found) and all(ipaddress.ip_address(f[4][0]).is_global for f in found)
    except (OSError, ValueError):
        return False


class WebSearch:
    def __init__(self, news_db: Path, get=requests.get):
        self.news_db, self.get = news_db, get
        self._robots: dict[str, RobotFileParser | None] = {}
        self._refused: set[str] = set()  # sites that turned us away, left alone until a restart
        self._lock = threading.Lock()

    def _fetch(self, url: str, check_robots: bool = True) -> str:
        for _ in range(5):
            host = urlparse(url).hostname or ""
            if host in self._refused:
                raise Refused(f"{host} refused earlier")
            if not public(url):
                raise Refused("not a public web address")
            if check_robots and not self._allowed(url):
                raise Refused(f"{host} does not allow robots here")
            with self.get(
                url, headers={"User-Agent": USER_AGENT}, timeout=(5, 12), stream=True, allow_redirects=False
            ) as resp:
                if resp.is_redirect:
                    url = urljoin(url, resp.headers["Location"])  # each hop is checked again
                    continue
                if resp.status_code in (401, 403, 429, 451):
                    self._refused.add(host)
                if resp.status_code != 200:
                    raise Refused(f"{host} answered HTTP {resp.status_code}")
                kind = resp.headers.get("Content-Type", "")
                if check_robots and not re.search(r"html|xml|text/plain", kind):  # robots.txt comes under any type
                    raise Refused(f"not a web page: {kind[:40]}")
                content = b""
                for chunk in resp.iter_content(65536):
                    content += chunk
                    if len(content) > MAX_BYTES:
                        raise Refused("page too large")
                return content.decode(resp.encoding if "charset" in kind and resp.encoding else "utf-8", "replace")
        raise Refused("too many redirects")

    def _allowed(self, url: str) -> bool:
        p = urlparse(url)
        root = f"{p.scheme}://{p.netloc}"
        with self._lock:
            known = root in self._robots
        if not known:
            rules: RobotFileParser | None = RobotFileParser()
            try:
                rules.parse(self._fetch(f"{root}/robots.txt", check_robots=False).splitlines())
            except (Refused, requests.RequestException) as exc:
                missing = "HTTP 404" in str(exc)
                rules = None
                if missing:  # no robots.txt means no restrictions
                    rules = RobotFileParser()
                    rules.parse([])
            with self._lock:
                self._robots[root] = rules
        rules = self._robots[root]
        return rules is not None and rules.can_fetch(USER_AGENT, url)

    def search(self, query: str, since: datetime, until: datetime, skip: set[str]) -> tuple[list[Result], str]:
        """Results published in the period, and a note on what could not be searched or read."""
        problem = ""
        try:
            found = [r for r in self._bing(query) if r.link not in skip and not _LANDING.search(urlparse(r.link).path)][:READ_TOP]
        except (Refused, requests.RequestException, ElementTree.ParseError) as exc:
            found, problem = [], f"web search failed: {exc if isinstance(exc, Refused) else type(exc).__name__}"
        with ThreadPoolExecutor(READ_TOP) as pool:
            read = list(pool.map(self._read, found))
            undated = [r for r in read if r.published_at is None and not self._too_old(r, since)][:TRACE_TOP]
            traced = dict(zip((r.link for r in undated), pool.map(self._original, undated)))
        read = [traced.get(r.link, r) for r in read]
        dated = [r for r in read if not self._too_old(r, since) and (r.published_at is None or r.published_at <= until)]
        if len(dated) < len(read):
            problem = f"{len(read) - len(dated)} older articles left out"
        unique = {r.link: r for r in [*dated, *self._stored(query, since, until)] if r.link not in skip}
        return list(unique.values()), problem

    def read(self, results: list[Result], since: datetime, until: datetime) -> list[Result]:
        """The same articles with their full text where the site allows it. Old ones are dropped."""

        def one(r: Result) -> Result:
            if r.official or urlparse(r.link).hostname == "news.google.com":  # filings have their text; Google only redirects
                return r
            full = self._read(r)
            return full if full.published_at else replace(full, published_at=r.published_at)

        with ThreadPoolExecutor(READ_TOP) as pool:
            return [r for r in pool.map(one, results) if r.published_at and since <= r.published_at <= until]

    def _bing(self, query: str) -> list[Result]:
        url = f"https://www.bing.com/news/search?q={quote_plus(query)}&format=rss&mkt=en-IN"
        results = []
        for node in ElementTree.fromstring(self._fetch(url).encode()).iter("item"):
            link = node.findtext("link") or ""
            link = parse_qs(urlparse(link).query).get("url", [link])[0]
            source = next((c.text or "" for c in node if c.tag.endswith("Source")), "")
            # Bing labels its times GMT, but they were seen hours off, so only the article's own time is used.
            results.append(
                Result(clean_text(node.findtext("title") or ""), link, source, clean_text(node.findtext("description") or "")[:400])
            )
        return results

    def _read(self, r: Result) -> Result:
        """The result with its article's text and time. If it cannot be read, the search engine's extract stays."""
        try:
            raw = self._fetch(r.link)
        except (Refused, requests.RequestException) as exc:
            log.info("%s: %s", urlparse(r.link).hostname, exc if isinstance(exc, Refused) else type(exc).__name__)
            return r
        text = readable(raw)
        return replace(r, text=text if len(text) >= MIN_CHARS else r.text, published_at=publish_time(raw))

    @staticmethod
    def _too_old(r: Result, since: datetime) -> bool:
        if r.published_at:
            return r.published_at < since
        day = link_date(r.link)
        return day is not None and day < since.date()

    def _original(self, r: Result) -> Result:
        """An undated copy, as on MSN, replaced by the same article where its publisher dates it."""
        try:
            others = [o for o in self._bing(r.title) if o.link != r.link and same_title(o.title, r.title)]
        except (Refused, requests.RequestException, ElementTree.ParseError):
            return r
        for other in others[:2]:
            if (found := self._read(other)).published_at:
                return found
        return r

    def _stored(self, query: str, since: datetime, until: datetime) -> list[Result]:
        """newstrade's own items, filings included, that have most of the query's words."""
        words = {w for w in re.findall(r"[a-z0-9&]{3,}", query.lower()) if w not in _COMMON}
        if not words:
            return []
        try:
            db = sqlite3.connect(f"{self.news_db.resolve().as_uri()}?mode=ro", uri=True, timeout=10)
            try:
                rows = db.execute(
                    "SELECT title, link, publisher, body, published_at, official, exchange_filing FROM items"
                    " WHERE published_at>=? AND published_at<=?",
                    (since.isoformat(), until.isoformat()),
                ).fetchall()
            finally:
                db.close()
        except sqlite3.Error:
            return []
        scored = []
        for title, link, publisher, body, at, official, filing in rows:
            if filing and filings.is_routine(body):
                continue
            # Google News bodies are other articles' headlines.
            text = title if publisher == "Google News" else f"{title}. {body}"
            have = set(re.findall(r"[a-z0-9&]{3,}", text.lower()))
            share = len(words & have) / len(words)
            if share >= 0.6:
                scored.append((share, at, Result(title, link, publisher, text[:2000], datetime.fromisoformat(at), bool(official))))
        return [r for *_, r in sorted(scored, key=lambda s: s[:2], reverse=True)[:STORED_TOP]]
