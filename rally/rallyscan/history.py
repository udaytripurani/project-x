"""One-minute candles of past sessions, kept in the scanner's own database."""

from __future__ import annotations

import logging
import sqlite3
import threading
import time
import zlib
from array import array
from collections import deque
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from itertools import accumulate
from urllib.parse import quote

import requests
from newstrade import upstox
from newstrade.feeds import IST
from newstrade.market import NIFTY, SESSION_MINUTES, Candle, minute_of, stock_key
from newstrade.universe import Stock

from rallyscan import settings

log = logging.getLogger("rallyscan")
SPAN_DAYS = 28  # Upstox allows one month of 1-minute candles a request
INDEX = Stock("NIFTY", "Nifty 50", "", "")
FIELDS = 5  # open, high, low, close, volume

SCHEMA = """
CREATE TABLE IF NOT EXISTS bars (symbol TEXT, day TEXT, data BLOB NOT NULL, PRIMARY KEY (symbol, day)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS closes (symbol TEXT, day TEXT, close REAL NOT NULL, PRIMARY KEY (symbol, day)) WITHOUT ROWID;
"""


def pack(candles: Iterable[Candle]) -> bytes:
    """A session as fixed slots. A slot with volume below zero had no trades."""
    slots = array("d", [0.0, 0.0, 0.0, 0.0, -1.0] * SESSION_MINUTES)
    for c in candles:
        slots[c.minute * FIELDS : (c.minute + 1) * FIELDS] = array("d", (c.open, c.high, c.low, c.close, c.volume))
    return zlib.compress(slots.tobytes(), 1)


def unpack(data: bytes) -> list[Candle]:
    s = array("d")
    s.frombytes(zlib.decompress(data))
    return [Candle(m, *s[m * FIELDS : (m + 1) * FIELDS]) for m in range(SESSION_MINUTES) if s[m * FIELDS + 4] >= 0]


def average_volume(sessions: list[list[Candle]]) -> list[float]:
    """Average volume traded by the end of each minute of the day."""
    per_minute = [0.0] * SESSION_MINUTES
    for session in sessions:
        for c in session:
            per_minute[c.minute] += c.volume / len(sessions)
    return list(accumulate(per_minute))


def key_of(stock: Stock) -> str:
    return NIFTY if stock == INDEX else stock_key(stock)


def by_day(rows: list[list]) -> dict[date, list[Candle]]:
    found: dict[date, list[Candle]] = {}
    for ts, o, h, low, c, v, *_ in rows:
        when = datetime.fromisoformat(ts).astimezone(IST)
        if 0 <= minute_of(when) < SESSION_MINUTES:
            found.setdefault(when.date(), []).append(Candle(minute_of(when), o, h, low, c, v))
    return {d: sorted(cs, key=lambda c: c.minute) for d, cs in found.items()}


class Budget:
    """At most `calls` in any `seconds`. Upstox allows 2,000 in 30 minutes, shared with newstrade."""

    def __init__(self, calls: int = 1500, seconds: float = 1800.0):
        self.calls, self.seconds = calls, seconds
        self._made: deque[float] = deque()
        self._lock = threading.Lock()

    def spend(self) -> None:
        with self._lock:  # others wait too, since they would have to anyway
            now = time.monotonic()
            while self._made and self._made[0] <= now - self.seconds:
                self._made.popleft()
            if len(self._made) >= self.calls:
                wait = self._made.popleft() + self.seconds - now
                log.info("Upstox call budget used, waiting %.0f minutes", wait / 60)
                time.sleep(wait)
            self._made.append(time.monotonic())


budget = Budget()


def candles(path: str) -> list[list]:
    for attempt in range(4):
        budget.spend()
        try:
            return (upstox.get(path).get("data") or {}).get("candles") or []
        except requests.HTTPError as exc:
            if exc.response is None or exc.response.status_code not in (429, 500, 502, 503) or attempt == 3:
                raise
            time.sleep(5 * (attempt + 1))
    return []


def today_candles(stock: Stock) -> list[Candle]:
    rows = by_day(candles(f"/v3/historical-candle/intraday/{quote(key_of(stock))}/minutes/1"))
    return rows.get(max(rows), []) if rows else []


class History:
    def __init__(self, db: sqlite3.Connection):
        self.db = db
        db.executescript(SCHEMA)

    def load(self, stocks: Iterable[Stock], today: date, closes: bool = False, pause: float = 0.25) -> int:
        """Fetch sessions before `today` not stored yet. Returns how many stocks failed.

        `closes` adds official daily closes, needed only by a replay. `pause` slows the calls down so
        that newstrade, which shares the same Upstox limits, is not crowded out.
        """
        last = today - timedelta(days=1)
        newest = dict(self.db.execute("SELECT symbol, MAX(day) FROM bars WHERE day<? GROUP BY symbol", (today.isoformat(),)))
        failed = 0

        def one(stock: Stock):
            start = today - timedelta(days=SPAN_DAYS)
            if stock.symbol in newest:
                start = max(start, date.fromisoformat(newest[stock.symbol]) + timedelta(days=1))
            key, days, daily = quote(key_of(stock)), {}, []
            try:
                if start <= last:
                    days = by_day(candles(f"/v3/historical-candle/{key}/minutes/1/{last}/{start}"))
                if closes:
                    daily = candles(f"/v3/historical-candle/{key}/days/1/{last}/{last - timedelta(days=SPAN_DAYS + 12)}")
            except (requests.RequestException, RuntimeError, ValueError) as exc:
                return stock.symbol, None, [], type(exc).__name__
            time.sleep(pause * 4)  # four workers
            return stock.symbol, days, daily, ""

        with ThreadPoolExecutor(4) as pool:
            for symbol, days, daily, error in pool.map(one, list(stocks)):
                if days is None:
                    failed += 1
                    log.info("history for %s failed: %s", symbol, error)
                    continue
                with self.db:
                    self._store(symbol, days)
                    self.db.executemany(
                        "INSERT OR REPLACE INTO closes VALUES (?,?,?)", [(symbol, r[0][:10], r[4]) for r in daily]
                    )
        return failed

    def load_back_to(self, stocks: Iterable[Stock], first: date, pause: float = 0.05) -> int:
        """Extend the stored history backwards, for replays. Stopped halfway, it carries on where it was."""
        oldest = dict(self.db.execute("SELECT symbol, MIN(day) FROM bars GROUP BY symbol"))
        jobs = []
        for stock in stocks:
            end = date.fromisoformat(oldest[stock.symbol]) - timedelta(days=1) if stock.symbol in oldest else first
            if (end - first).days < 5:  # at most a holiday or a weekend is missing
                continue
            jobs.append((stock, "days", first - timedelta(days=12), end))
            while end >= first:  # newest first, so an interruption leaves no gap
                start = max(first, end - timedelta(days=SPAN_DAYS - 1))
                jobs.append((stock, "minutes", start, end))
                end = start - timedelta(days=1)
        failed = 0

        def one(job):
            stock, unit, first, last = job
            try:
                rows = candles(f"/v3/historical-candle/{quote(key_of(stock))}/{unit}/1/{last}/{first}")
            except (requests.RequestException, RuntimeError, ValueError):
                return stock.symbol, unit, None
            time.sleep(pause * 4)
            return stock.symbol, unit, rows if unit == "days" else by_day(rows)

        with ThreadPoolExecutor(4) as pool:
            for symbol, unit, found in pool.map(one, jobs):
                if found is None:
                    failed += 1
                    continue
                with self.db:
                    if unit == "minutes":
                        self._store(symbol, found)
                    else:
                        self.db.executemany(
                            "INSERT OR IGNORE INTO closes VALUES (?,?,?)", [(symbol, r[0][:10], r[4]) for r in found]
                        )
        return failed

    def _store(self, symbol: str, days: dict[date, list[Candle]]) -> None:
        self.db.executemany(
            "INSERT OR REPLACE INTO bars VALUES (?,?,?)", [(symbol, d.isoformat(), pack(cs)) for d, cs in days.items()]
        )

    def load_finished_day(self, stocks: Iterable[Stock], day: date) -> int:
        """Store today's session once it is over."""
        failed = 0

        def one(stock: Stock):
            try:
                return stock.symbol, today_candles(stock)
            except (requests.RequestException, RuntimeError, ValueError):
                return stock.symbol, None

        with ThreadPoolExecutor(4) as pool:
            for symbol, found in pool.map(one, list(stocks)):
                if found is None:
                    failed += 1
                elif found:
                    with self.db:
                        self._store(symbol, {day: found})
        return failed

    def days(self) -> list[date]:
        return [date.fromisoformat(r[0]) for r in self.db.execute("SELECT DISTINCT day FROM bars ORDER BY day")]

    def session(self, symbol: str, day: date) -> list[Candle]:
        row = self.db.execute("SELECT data FROM bars WHERE symbol=? AND day=?", (symbol, day.isoformat())).fetchone()
        return unpack(row[0]) if row else []

    def previous_close(self, symbol: str, day: date) -> float | None:
        row = self.db.execute(
            "SELECT close FROM closes WHERE symbol=? AND day<? ORDER BY day DESC LIMIT 1", (symbol, day.isoformat())
        ).fetchone()
        return row[0] if row else None

    def usual_volume(self, symbol: str, day: date) -> list[float] | None:
        """Average volume traded by the end of each minute over the sessions before `day`."""
        rows = self.db.execute(
            "SELECT data FROM bars WHERE symbol=? AND day<? ORDER BY day DESC LIMIT ?",
            (symbol, day.isoformat(), settings.VOLUME_DAYS),
        ).fetchall()
        if len(rows) < settings.MIN_VOLUME_DAYS:
            return None
        return average_volume([unpack(r[0]) for r in rows])
