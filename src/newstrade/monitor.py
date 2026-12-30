"""Watch qualified stocks: load prices, measure reactions and record them."""

from __future__ import annotations

import json
import logging
import threading
from collections import deque
from collections.abc import Callable
from dataclasses import asdict
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING

import requests

from newstrade import config, market
from newstrade.analysis import watchlist
from newstrade.feeds import IST
from newstrade.market import NIFTY, SESSION_MINUTES, Prices, minute_of, sector_key, stock_key
from newstrade.reaction import Normal, Reaction, Reference, average_range, index_move, measure
from newstrade.store import Store
from newstrade.universe import Universe

if TYPE_CHECKING:
    from newstrade.alerts import Alerts
    from newstrade.pricesource import PriceSource
    from newstrade.trader import Trader

log = logging.getLogger("newstrade")

SCHEMA = """
CREATE TABLE IF NOT EXISTS reactions (
    measured_at TEXT NOT NULL, event_id INTEGER NOT NULL, symbol TEXT NOT NULL, mrs INTEGER NOT NULL,
    kind TEXT NOT NULL, state TEXT NOT NULL, detail TEXT NOT NULL, PRIMARY KEY (measured_at, event_id)
);
CREATE TABLE IF NOT EXISTS quotes (
    symbol TEXT NOT NULL, at TEXT NOT NULL, price REAL NOT NULL, change_10s REAL, spread_pct REAL, volume REAL,
    vwap REAL, PRIMARY KEY (symbol, at)
);
CREATE TABLE IF NOT EXISTS price_checks (at TEXT PRIMARY KEY, minutes_late INTEGER NOT NULL);
"""
PEERS = 6
PRE_OPEN = -15  # 9:00
SETTLE_SECONDS = 3  # wait for the last candle to be published


class Watcher:
    def __init__(self, store: Store, universe: Universe):
        self.db, self.universe = store.db, universe
        self.db.executescript(SCHEMA)
        self.prices = Prices(store.db)
        self._days: dict[tuple[str, date], list[market.Day]] = {}
        self._normal: dict[tuple[str, date], Normal] = {}
        self._history: dict[tuple[str, date], dict] = {}

    @staticmethod
    def create_tables(store: Store) -> None:
        store.db.executescript(SCHEMA)

    def days(self, key: str, today: date) -> list[market.Day]:
        if (key, today) not in self._days:
            self._days[key, today] = market.daily(key, today)
        return self._days[key, today]

    def history(self, key: str, today: date) -> dict:
        if (key, today) not in self._history:
            self.prices.load_history(key, today)
            self._history[key, today] = self.prices.sessions(key, today)
        return self._history[key, today]

    def normal(self, symbol: str, today: date) -> Normal:
        """Usual moves for a stock, or for its sector when its own history is short."""
        if (symbol, today) not in self._normal:
            stock = self.universe.stocks[symbol]
            found = Normal.build([self.history(stock_key(stock), today)])
            if found.sessions < config.MIN_SESSIONS:
                peers = [s for s in self.universe.stocks.values() if s.sector == stock.sector and s.symbol != symbol]
                log.info("%s has %d usable sessions, using sector peers", symbol, found.sessions)
                found = Normal.build(self.history(stock_key(p), today) for p in peers[:PEERS])
            self._normal[symbol, today] = found
        return self._normal[symbol, today]

    def reference(self, symbol: str, published: datetime, today: date) -> Reference | None:
        """The last price before the news. For news during the session, from finished candles only."""
        key = stock_key(self.universe.stocks[symbol])
        days = self.days(key, today)
        if not days:
            return None
        minute = minute_of(published)
        if published.date() == today and minute >= 0:
            before = self.prices.session(key, today, minute)
            return Reference(minute, before[-1].close if before else days[-1].close, False)
        if published.date() == days[-1].day and config.LATE_NEWS_MINUTE <= minute < SESSION_MINUTES:
            # Too late to act on that day, so measure from just before the news instead of the close before it.
            if price := self._price_before(key, published.date(), minute, today):
                return Reference(0, price, True, late_minute=minute)
        # Sessions that had closed when the news came out.
        closed = [d for d in days if d.day < published.date() or (d.day == published.date() and minute >= SESSION_MINUTES)]
        if not closed:
            return None
        return Reference(0, closed[-1].close, True, len(days) - len(closed) + 1)

    def _price_before(self, key: str, day: date, minute: int, today: date) -> float | None:
        self.history(key, today)  # makes sure the candles are stored
        candles = self.prices.session(key, day, minute)
        return candles[-1].close if candles else None

    def measure(self, symbol: str, published: datetime, now: datetime) -> Reaction | None:
        today = now.date()
        stock = self.universe.stocks[symbol]
        minute = min(minute_of(now), SESSION_MINUTES)
        if minute <= 0 or published > now:
            return None
        ref = self.reference(symbol, published, today)
        adr = average_range(self.days(stock_key(stock), today))
        if ref is None or not adr:
            return None

        def move(key: str) -> float | None:
            days = self.days(key, today)
            if ref.late_minute is not None:
                base = self._price_before(key, days[-1].day, ref.late_minute, today) if days else None
            else:  # match the stock's own reference day
                base = days[-ref.sessions_ago].close if len(days) >= ref.sessions_ago else None
            return index_move(self.prices.session(key, today, minute), ref.minute, base, ref.overnight)

        key = stock_key(stock)
        return measure(
            self.prices.session(key, today, minute), minute, ref, adr, self.normal(symbol, today),
            self.history(key, today), move(NIFTY), move(sector_key(stock)),
        )  # fmt: skip

    def missed_move(self, symbol: str, published: datetime, seen: datetime, analysed: datetime) -> dict[str, float | None]:
        """Prices at publication, ingestion and first analysis, to separate old moves from ones we were late for."""
        key = stock_key(self.universe.stocks[symbol])

        def price_at(when: datetime) -> float | None:
            done = self.prices.session(key, when.date(), minute_of(when) + 1)
            return done[-1].close if done else None

        return {"at_publication": price_at(published), "at_ingestion": price_at(seen), "at_analysis": price_at(analysed)}

    def replay(self, symbol: str, published: datetime, times: list[datetime]) -> list[tuple[datetime, Reaction | None]]:
        """Measure a past session as it would have looked at each time."""
        stock = self.universe.stocks[symbol]
        for key in (stock_key(stock), NIFTY, sector_key(stock)):
            self.prices.load_history(key, datetime.now(IST).date())
        return [(t, self.measure(symbol, published, t)) for t in times]

    # Live

    def check_delay(self, today: date) -> None:
        """Record whether the last finished minute had been published. Nifty always trades."""
        at = datetime.now(IST)
        candles = self.prices.session(NIFTY, today, minute_of(at))
        late = minute_of(at) - 1 - (candles[-1].minute if candles else -1)
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO price_checks VALUES (?,?)", (at.isoformat(timespec="seconds"), late))

    def record(self, row: dict, reaction: Reaction, now: datetime) -> None:
        published = datetime.fromisoformat(row["first_published_at"])
        seen, analysed = (datetime.fromisoformat(row[k]) for k in ("first_seen_at", "analysed_at"))
        detail = asdict(reaction) | self.missed_move(row["symbol"], published, seen, analysed)
        with self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO reactions VALUES (?,?,?,?,?,?,?)",
                (
                    now.isoformat(timespec="seconds"), row["event_id"], row["symbol"], reaction.score,
                    reaction.kind, reaction.state, json.dumps(detail),
                ),
            )  # fmt: skip


def describe(symbol: str, r: Reaction) -> str:
    rvol = f"{r.relative_volume:.1f}x" if r.relative_volume is not None else "-"
    versus = f"{r.vs_nifty:+.1f}%" if r.vs_nifty is not None else "-"
    return (
        f"{symbol:<12}{r.score:>4}  {r.kind:<17}{r.state:<10}{r.price:>10.2f}{r.move_pct:>+7.1f}%"
        f"{rvol:>7}{versus:>9}  {' '.join(f'{k}={v}' for k, v in r.parts.items())}"
    )


HEADER = f"{'STOCK':<12}{'MRS':>4}  {'REACTION':<17}{'STATE':<10}{'PRICE':>10}{'MOVE':>8}{'VOLUME':>7}{'VS NIFTY':>9}"


def run(
    store: Store,
    universe: Universe,
    since: datetime,
    stop: threading.Event,
    watcher: Watcher | None = None,
    trader: Trader | None = None,
    alerts: Alerts | None = None,
    each_minute: Callable[[datetime], None] | None = None,
    source: PriceSource | None = None,
) -> None:
    """Follow the watchlist until 15:30, just after each minute ends. Signals only if given a trader.

    Prices come from REST unless given a `source`.
    """
    watcher = watcher or Watcher(store, universe)
    recent: dict[str, deque] = {}
    done = None
    rows: list[dict] = []
    while not stop.is_set():
        now = datetime.now(IST)
        if minute_of(now) >= SESSION_MINUTES:
            log.info("market closed")
            return
        if (now.hour, now.minute) != done and (done is None or now.second >= SETTLE_SECONDS):
            done = (now.hour, now.minute)
            ranked = trader.rows(now) if trader else watchlist(store, since)[0]
            rows = ranked[: config.MAX_MONITORED]
            if len(ranked) > len(rows):
                log.warning("watching the first %d of %d stocks", len(rows), len(ranked))
            _measure_all(watcher, rows, now, trader, alerts, source)
            if each_minute:
                each_minute(now)
        if minute_of(now) >= PRE_OPEN:  # pre-open prices are kept for information only
            _record_quotes(watcher, rows, recent, source)
        now = datetime.now(IST)
        past = (now.second + now.microsecond / 1e6 - SETTLE_SECONDS) % 60
        stop.wait(min(config.QUOTE_SECONDS, 60 - past))


def _measure_all(
    watcher: Watcher, rows: list[dict], now: datetime, trader: Trader | None = None, alerts: Alerts | None = None,
    source: PriceSource | None = None,
) -> None:  # fmt: skip
    today, live = now.date(), minute_of(now) > 0
    stocks = [watcher.universe.stocks[r["symbol"]] for r in rows]
    following = {stock_key(watcher.universe.stocks[s]) for s in trader.open_symbols(today)} if trader else set()
    keys = {stock_key(s) for s in stocks} | {sector_key(s) for s in stocks} | {NIFTY} | following
    failed = set()
    from_rest = source.fill(watcher.prices, keys, today, minute_of(now)) if source and live else keys
    for key in sorted(keys):
        try:
            if live:
                if key in from_rest:
                    watcher.prices.load_today(key)
                if key == NIFTY:
                    watcher.check_delay(today)
            watcher.days(key, today)
            if key.startswith("NSE_EQ"):
                watcher.history(key, today)
        except (requests.RequestException, RuntimeError, KeyError, ValueError) as exc:
            failed.add(key)
            log.warning("prices for %s failed: %s", key, type(exc).__name__)
    if alerts and (NIFTY in failed or len(failed) > len(keys) / 2):
        alerts.problem("prices", f"prices are failing for {len(failed)} of {len(keys)} instruments")
    if not live:
        log.info("ready: %d stocks, waiting for 9:15", len(rows))
        return
    if trader:
        trader.settle_day(today, minute_of(now))
    print(f"\n{now:%H:%M}\n{HEADER}")
    for row, stock in zip(rows, stocks):
        if stock_key(stock) in failed:
            print(f"{stock.symbol:<12}  prices unavailable")
            continue
        try:
            reaction = watcher.measure(stock.symbol, datetime.fromisoformat(row["first_published_at"]), now)
            if reaction is None:
                continue
            watcher.record(row, reaction, now)
            print(describe(stock.symbol, reaction))
            if trader and not failed & {NIFTY, sector_key(stock)}:
                trader.consider(row, reaction, now)
        except (requests.RequestException, RuntimeError, KeyError, ValueError) as exc:
            log.warning("measuring %s failed: %s: %s", stock.symbol, type(exc).__name__, exc)


def _record_quotes(
    watcher: Watcher, rows: list[dict], recent: dict[str, deque], source: PriceSource | None = None
) -> None:
    keys = {stock_key(watcher.universe.stocks[r["symbol"]]): r["symbol"] for r in rows}
    try:
        found = (source or market).quotes(list(keys))
    except (requests.RequestException, RuntimeError, KeyError) as exc:
        log.warning("quotes failed: %s", type(exc).__name__)
        return
    at = datetime.now(IST)
    with watcher.db:
        for key, q in found.items():
            symbol = keys.get(key)
            if symbol is None:
                continue
            past = recent.setdefault(symbol, deque(maxlen=2))
            change = None
            if past and at - past[-1][0] < timedelta(seconds=2 * config.QUOTE_SECONDS):
                change = (q.price / past[-1][1] - 1) * 100
            past.append((at, q.price))
            watcher.db.execute(
                "INSERT OR REPLACE INTO quotes VALUES (?,?,?,?,?,?,?)",
                (symbol, at.isoformat(timespec="seconds"), q.price, change, q.spread_pct, q.volume, q.vwap),
            )
