"""Prices of one finished session, from Upstox."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from urllib.parse import quote

import requests
from newstrade import upstox
from newstrade.feeds import IST
from newstrade.market import NIFTY, SESSION_MINUTES, Candle, minute_of, stock_key
from newstrade.universe import Stock


@dataclass(frozen=True)
class Move:
    previous_close: float
    high: float
    close: float

    @property
    def close_pct(self) -> float:
        return (self.close / self.previous_close - 1) * 100

    @property
    def high_pct(self) -> float:
        return (self.high / self.previous_close - 1) * 100


def _candles(path: str) -> list[list]:
    return (upstox.get(path).get("data") or {}).get("candles") or []


def minutes(key: str, day: date, today: date) -> list[Candle]:
    """One-minute candles. Upstox serves the current day from another address until the next day."""
    where = "intraday/" if day == today else ""
    span = "" if day == today else f"/{day}/{day}"
    found = []
    for ts, o, h, low, c, v, *_ in _candles(f"/v3/historical-candle/{where}{quote(key)}/minutes/1{span}"):
        when = datetime.fromisoformat(ts).astimezone(IST)
        if when.date() == day and 0 <= minute_of(when) < SESSION_MINUTES:
            found.append(Candle(minute_of(when), o, h, low, c, v))
    return sorted(found, key=lambda c: c.minute)


def sessions(first: date, today: date) -> list[date]:
    """Trading days from `first` on, before `today`, and the one before them."""
    rows = _candles(f"/v3/historical-candle/{quote(NIFTY)}/days/1/{today}/{first - timedelta(days=12)}")
    days = sorted({date.fromisoformat(r[0][:10]) for r in rows if r[0][:10] < today.isoformat()})
    before = [d for d in days if d < first]
    return before[-1:] + [d for d in days if d >= first]


def moves(stocks: list[Stock], day: date, today: date) -> tuple[dict[str, Move], list[str]]:
    """How far each stock moved, and the stocks whose prices could not be read."""
    found = _moves_today(stocks) if day == today else _moves_before(stocks, day)
    return found, [s.symbol for s in stocks if s.symbol not in found]


def _moves_today(stocks: list[Stock]) -> dict[str, Move]:
    symbols, found = {stock_key(s): s.symbol for s in stocks}, {}
    keys = list(symbols)
    for i in range(0, len(keys), 500):  # Upstox's limit per request
        data = upstox.get("/v2/market-quote/quotes", {"instrument_key": ",".join(keys[i : i + 500])}).get("data") or {}
        for q in data.values():
            price, change = q.get("last_price"), q.get("net_change")
            if price and change is not None and q["instrument_token"] in symbols:
                high = (q.get("ohlc") or {}).get("high") or price
                found[symbols[q["instrument_token"]]] = Move(price - change, high, price)
    return found


def _moves_before(stocks: list[Stock], day: date) -> dict[str, Move]:
    def one(stock: Stock) -> tuple[str, Move | None]:
        try:
            rows = _candles(f"/v3/historical-candle/{quote(stock_key(stock))}/days/1/{day}/{day - timedelta(days=12)}")
        except (requests.RequestException, RuntimeError):
            return stock.symbol, None
        rows = sorted(rows, key=lambda r: r[0])
        if len(rows) < 2 or rows[-1][0][:10] != day.isoformat():
            return stock.symbol, None
        return stock.symbol, Move(rows[-2][4], rows[-1][2], rows[-1][4])

    with ThreadPoolExecutor(4) as pool:  # upstox.get keeps the calls within the rate limit
        return {symbol: m for symbol, m in pool.map(one, stocks) if m}
