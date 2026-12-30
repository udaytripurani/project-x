"""The engine's candles: from the WebSocket feed, with REST for whatever it lacks.

Nothing downstream can tell where a candle came from. An instrument with earlier minutes missing,
or that neither the feed nor the uncached REST call could complete, is handed back to the caller,
which then loads its whole day from REST.
"""

from __future__ import annotations

import logging
import zlib
from datetime import date, datetime, timedelta

import requests

from newstrade import market
from newstrade.feeds import IST
from newstrade.market import Prices, Quote
from newstrade.wscandles import Ohlc
from newstrade.wsfeed import Feed

log = logging.getLogger("newstrade")
RECONCILE_MINUTES = 15  # how often each instrument's whole day is read again from REST
RETRY_MINUTES = 5  # before asking REST again for older minutes it did not have


class PriceSource:
    def __init__(self, feed: Feed | None):
        self.feed = feed
        self._weak: dict[str, set[int]] = {}  # minutes stored from our own ticks, to be replaced when settled
        self._asked: dict[str, int] = {}

    def connected(self) -> bool:
        return self.feed is not None and self.feed.healthy()

    def fill(self, prices: Prices, keys: set[str], today: date, now_minute: int) -> set[str]:
        """Store the finished candles for `keys`. Returns those that still need the usual REST load."""
        try:
            return self._fill(prices, keys, today, now_minute)
        except Exception as exc:  # noqa: BLE001 - REST must still be tried
            log.warning("WebSocket prices failed, using REST: %s", type(exc).__name__)
            return set(keys)

    def _fill(self, prices: Prices, keys: set[str], today: date, now_minute: int) -> set[str]:
        newest = min(now_minute, market.SESSION_MINUTES) - 1
        if newest < 0:
            return set()
        have = {key: {c.minute: c for c in prices.session(key, today, newest + 1)} for key in keys}
        rows: dict[tuple[str, int], Ohlc] = {}
        ticks: dict[tuple[str, int], Ohlc] = {}
        # A feed for another day would hold the wrong minutes.
        use_feed = self.connected() and self.feed.day == today
        for key in keys:
            wanted = (set(range(newest + 1)) - set(have[key])) | self._weak.get(key, set())
            for minute, bar in (self.feed.bars(key) if use_feed else {}).items():
                if minute in wanted:
                    if bar.final:
                        rows[key, minute] = bar.final
                    else:
                        ticks[key, minute] = bar.ours

        # The exchange's candle comes with the next trade. For those still waiting, one REST call covers all.
        late = [k for k in sorted(keys) if (k, newest) not in rows and newest not in have[k]]
        if late:
            try:
                start = _start_ms(today, newest)
                found = market.last_minutes(late)
                for key in late:
                    if key not in found:
                        continue
                    before = rows.get((key, newest - 1)) or ticks.get((key, newest - 1)) or have[key].get(newest - 1)
                    if start in found[key]:
                        rows[key, newest] = found[key][start]
                    elif before:  # no trades: REST's own candle for such a minute is flat, with no volume
                        rows[key, newest] = Ohlc(*[before.close] * 4, 0)
            except (requests.RequestException, RuntimeError, KeyError, ValueError) as exc:
                log.warning("REST prices for %d instruments failed: %s", len(late), type(exc).__name__)

        stored = {**ticks, **rows}
        with prices.db:
            prices.db.executemany(
                "INSERT OR REPLACE INTO candles VALUES (?,?,?,?,?,?,?,?)",
                [(key, today.isoformat(), minute, *candle) for (key, minute), candle in stored.items()],
            )
        for key, minute in stored:
            weak = self._weak.setdefault(key, set())
            weak.discard(minute) if (key, minute) in rows else weak.add(minute)

        slow = set()
        for key in keys:
            missing = set(range(newest + 1)) - set(have[key]) - {m for k, m in stored if k == key}
            again = now_minute - self._asked.get(key, -RETRY_MINUTES) >= RETRY_MINUTES
            # Spread over the period, so the whole list is not read in one minute.
            reconcile = zlib.crc32(key.encode()) % RECONCILE_MINUTES == now_minute % RECONCILE_MINUTES
            if newest in missing or reconcile or (missing and again):
                slow.add(key)
                self._asked[key] = now_minute
                # The REST load replaces these, except the newest, which its cache may not have yet.
                self._weak[key] = {m for m in self._weak.get(key, ()) if m >= newest - 1}
        return slow

    def quotes(self, keys: list[str]) -> dict[str, Quote]:
        """Live quotes from the feed if it has every one of them, otherwise from REST."""
        found = {k: q for k in keys if (q := self.feed.quote(k))} if self.feed else {}
        return found if len(found) == len(keys) else market.quotes(keys)


def _start_ms(day: date, minute: int) -> int:
    midnight = datetime.combine(day, datetime.min.time(), IST)
    return int((midnight + timedelta(minutes=market.OPEN_MINUTE + minute)).timestamp() * 1000)
