"""Prices from Upstox: daily and 1-minute candles, and live quotes."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from urllib.parse import quote

from newstrade import upstox
from newstrade.config import HISTORY_DAYS
from newstrade.feeds import IST
from newstrade.universe import Stock
from newstrade.wscandles import Ohlc

SESSION_MINUTES = 375  # 9:15 to 15:30; the closing auction is not used
OPEN_MINUTE = 9 * 60 + 15
NIFTY = "NSE_INDEX|Nifty 50"

# Closest index for each NSE industry name in the Nifty 500 list.
SECTOR_INDEX = {
    "Financial Services": "Nifty Fin Service",
    "Capital Goods": "NIFTY INDIA MFG",
    "Healthcare": "NIFTY HEALTHCARE",
    "Automobile and Auto Components": "Nifty Auto",
    "Fast Moving Consumer Goods": "Nifty FMCG",
    "Chemicals": "Nifty Chemicals",
    "Information Technology": "Nifty IT",
    "Consumer Services": "Nifty Consumption",
    "Metals & Mining": "Nifty Metal",
    "Power": "Nifty Energy",
    "Oil Gas & Consumable Fuels": "NIFTY OIL AND GAS",
    "Consumer Durables": "NIFTY CONSR DURBL",
    "Services": "Nifty Serv Sector",
    "Realty": "Nifty Realty",
    "Construction": "Nifty Infra",
    "Construction Materials": "Nifty Cement",
    "Telecommunication": "Nifty Infra",
    "Media Entertainment & Publication": "Nifty Media",
}


def stock_key(stock: Stock) -> str:
    return f"NSE_EQ|{stock.isin}"


def sector_key(stock: Stock) -> str:
    return "NSE_INDEX|" + SECTOR_INDEX.get(stock.sector, "Nifty 500")


@dataclass(frozen=True)
class Candle:
    minute: int  # minutes after 9:15 at which the candle starts
    open: float
    high: float
    low: float
    close: float
    volume: float


@dataclass(frozen=True)
class Day:
    day: date
    high: float
    low: float
    close: float
    volume: float = 0.0


@dataclass(frozen=True)
class Quote:
    price: float
    bid: float | None
    ask: float | None
    volume: float
    vwap: float | None
    lower_circuit: float | None
    upper_circuit: float | None
    last_trade_at: datetime | None

    @property
    def spread_pct(self) -> float | None:
        if not self.bid or not self.ask or self.ask < self.bid:
            return None
        return (self.ask - self.bid) / ((self.ask + self.bid) / 2) * 100


def minute_of(when: datetime) -> int:
    """Whole minutes since 9:15. Negative before the open."""
    return when.hour * 60 + when.minute - OPEN_MINUTE


def _candles(path: str) -> list[list]:
    return (upstox.get(path).get("data") or {}).get("candles") or []


SCHEMA = """
CREATE TABLE IF NOT EXISTS candles (
    key TEXT NOT NULL, day TEXT NOT NULL, minute INTEGER NOT NULL,
    open REAL, high REAL, low REAL, close REAL, volume REAL,
    PRIMARY KEY (key, day, minute)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS candle_loads (key TEXT PRIMARY KEY, first_day TEXT NOT NULL, last_day TEXT NOT NULL);
"""


class Prices:
    def __init__(self, db: sqlite3.Connection):
        self.db = db
        db.executescript(SCHEMA)

    def load_history(self, key: str, today: date) -> None:
        """Store 1-minute candles for the days before `today` that are not stored yet."""
        first, last = today - timedelta(days=HISTORY_DAYS), today - timedelta(days=1)
        done = self.db.execute("SELECT * FROM candle_loads WHERE key=?", (key,)).fetchone()
        start = first
        if done and date.fromisoformat(done["first_day"]) <= first + timedelta(days=10):
            start = date.fromisoformat(done["last_day"]) + timedelta(days=1)
            first = date.fromisoformat(done["first_day"])
        rows: list[list] = []
        while start <= last:
            end = min(last, start + timedelta(days=27))  # Upstox allows one month a request
            rows += _candles(f"/v3/historical-candle/{quote(key)}/minutes/1/{end}/{start}")
            start = end + timedelta(days=1)
        if not rows:
            return
        with self.db:
            self._store(key, rows)
            # Record only days actually received: yesterday can be published late.
            newest = max(r[0][:10] for r in rows)
            self.db.execute("INSERT OR REPLACE INTO candle_loads VALUES (?,?,?)", (key, first.isoformat(), newest))

    def load_today(self, key: str, keep_from: int = SESSION_MINUTES) -> None:
        """Store today's candles. Those already held from minute `keep_from` on are kept.

        Upstox caches this answer for 30 seconds and its newest candle can lack the last trades.
        """
        with self.db:
            self._store(key, _candles(f"/v3/historical-candle/intraday/{quote(key)}/minutes/1"), keep_from)

    def _store(self, key: str, rows: list[list], keep_from: int = SESSION_MINUTES) -> None:
        values, newest = [], []
        for ts, o, h, low, c, v, *_ in rows:
            when = datetime.fromisoformat(ts).astimezone(IST)
            minute = minute_of(when)
            if 0 <= minute < SESSION_MINUTES:
                (newest if minute >= keep_from else values).append((key, when.date().isoformat(), minute, o, h, low, c, v))
        self.db.executemany("INSERT OR REPLACE INTO candles VALUES (?,?,?,?,?,?,?,?)", values)
        self.db.executemany("INSERT OR IGNORE INTO candles VALUES (?,?,?,?,?,?,?,?)", newest)

    def session(self, key: str, day: date, before_minute: int = SESSION_MINUTES) -> list[Candle]:
        """Candles that had finished by `before_minute`, so a replay cannot see the future."""
        return [
            Candle(*r)
            for r in self.db.execute(
                "SELECT minute,open,high,low,close,volume FROM candles WHERE key=? AND day=? AND minute<? ORDER BY minute",
                (key, day.isoformat(), before_minute),
            )
        ]

    def sessions(self, key: str, before: date) -> dict[date, list[Candle]]:
        found: dict[date, list[Candle]] = {}
        for r in self.db.execute(
            "SELECT day,minute,open,high,low,close,volume FROM candles WHERE key=? AND day<? AND day>=?"
            " ORDER BY day,minute",
            (key, before.isoformat(), (before - timedelta(days=HISTORY_DAYS + 5)).isoformat()),
        ):
            found.setdefault(date.fromisoformat(r[0]), []).append(Candle(*r[1:]))
        return found


def daily(key: str, before: date) -> list[Day]:
    """Daily candles before a date, oldest first."""
    first, last = before - timedelta(days=60), before - timedelta(days=1)
    rows = _candles(f"/v3/historical-candle/{quote(key)}/days/1/{last}/{first}")
    days = [Day(date.fromisoformat(r[0][:10]), r[2], r[3], r[4], r[5]) for r in rows]
    return sorted((d for d in days if d.day < before), key=lambda d: d.day)


def quotes(keys: list[str]) -> dict[str, Quote]:
    if not keys:
        return {}
    data = upstox.get("/v2/market-quote/quotes", {"instrument_key": ",".join(keys)}).get("data") or {}
    found = {}
    for q in data.values():
        depth = q.get("depth") or {}
        bid = next((x["price"] for x in depth.get("buy") or [] if x["price"] > 0), None)
        ask = next((x["price"] for x in depth.get("sell") or [] if x["price"] > 0), None)
        traded = int(q.get("last_trade_time") or 0)
        found[q["instrument_token"]] = Quote(
            q["last_price"], bid, ask, q.get("volume") or 0, q.get("average_price"),
            q.get("lower_circuit_limit"), q.get("upper_circuit_limit"),
            datetime.fromtimestamp(traded / 1000, IST) if traded else None,
        )  # fmt: skip
    return found


def last_minutes(keys: list[str]) -> dict[str, dict[int, Ohlc]]:
    """The newest one or two 1-minute candles of each instrument, by start time in ms.

    Unlike the intraday endpoint this one is not cached, so the last finished minute is there at
    once. If a minute is in neither field, the instrument did not trade in it. The later candle may
    still be forming, so callers must ask for the minute they want.
    """
    found: dict[str, dict[int, Ohlc]] = {}
    for i in range(0, len(keys), 500):  # Upstox's limit per request
        params = {"instrument_key": ",".join(keys[i : i + 500]), "interval": "I1"}
        for q in (upstox.get("/v3/market-quote/ohlc", params).get("data") or {}).values():
            candles = [c for c in (q.get("prev_ohlc"), q.get("live_ohlc")) if c]
            found[q["instrument_token"]] = {
                int(c["ts"]): Ohlc(c["open"], c["high"], c["low"], c["close"], c.get("volume") or 0) for c in candles
            }
    return found
