"""One-minute candles built from live price updates. No network, clock or database here.

Upstox sends a snapshot of each instrument about once a second, not every trade. Two candles are
kept for every minute:

- ours, from the prices seen, dated by the exchange's last trade time;
- the exchange's, from the feed's "I1" field, which is the last finished minute. It arrives with
  the instrument's first trade of the next minute, and is used as soon as it is there.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from typing import NamedTuple

GRACE_MS = 2500  # a trade at :59 is sent up to a second or two later
KEEP_MINUTES = 12  # finished candles held in memory
FUTURE_MS = 5000  # a trade dated later than this after the message itself is wrong


class Ohlc(NamedTuple):
    open: float
    high: float
    low: float
    close: float
    volume: float


class Tick(NamedTuple):
    price: float
    traded_ms: int  # exchange time of the last trade
    size: int  # quantity of the last trade
    day_volume: int | None  # traded today so far; None for an index
    minute_ms: int = 0  # start of the finished minute below; 0 if none was sent
    finished: Ohlc | None = None
    bid: float | None = None
    ask: float | None = None
    vwap: float | None = None


@dataclass(slots=True)
class Bar:
    minute: int
    open: float
    high: float
    low: float
    close: float
    volume: float
    first_ms: int
    last_ms: int
    ticks: int
    whole: bool  # watched without a break from start to end
    final: Ohlc | None = None
    source: str = "ticks"  # ticks, flat (no trades), exchange or rest
    ready_ms: int | None = None  # after the minute's end, when a candle could first be used
    settled_ms: int | None = None  # after the minute's end, when the exchange's candle came

    @property
    def ours(self) -> Ohlc:
        return Ohlc(self.open, self.high, self.low, self.close, self.volume)


class Book:
    """The candles of one instrument for one session."""

    def __init__(self, open_ms: int, minutes: int):
        self.open_ms, self.minutes = open_ms, minutes
        self.day_ms = open_ms - (9 * 60 + 15) * 60_000  # midnight
        self.bars: dict[int, Bar] = {}
        self.changed: set[int] = set()
        self.last: Tick | None = None
        self.watched_from: int | None = None  # exchange time since when nothing can have been missed
        self.settled = -1  # newest minute with an exchange candle

    def minute(self, ms: int) -> int:
        return (ms - self.open_ms) // 60_000

    def end(self, minute: int) -> int:
        return self.open_ms + (minute + 1) * 60_000

    def lost(self) -> None:
        """The connection broke: whatever minute is under way has a hole in it."""
        self.watched_from = None
        for bar in self.bars.values():
            if bar.ready_ms is None and bar.final is None:
                bar.whole = False
                self.changed.add(bar.minute)

    def update(self, t: Tick, sent_ms: int, count: Counter) -> None:
        """Apply one message about this instrument, sent by Upstox at `sent_ms`."""
        fresh = self.watched_from is None  # first message since (re)connecting
        if fresh:
            self.watched_from = sent_ms
        if t.price <= 0 or t.traded_ms > sent_ms + FUTURE_MS:
            count["rejected"] += 1
            return
        self._trade(t, fresh, count)
        # After the trade, so that a late trade cannot widen a candle the exchange has settled.
        if t.finished and t.minute_ms and self.end(self.minute(t.minute_ms)) <= sent_ms:
            self.settle(self.minute(t.minute_ms), t.finished, sent_ms, "exchange", count)

    def _trade(self, t: Tick, fresh: bool, count: Counter) -> None:
        last, m = self.last, self.minute(t.traded_ms)
        if last and last.traded_ms < self.day_ms:  # yesterday's close, sent before the open
            last = last._replace(day_volume=0) if last.day_volume is not None else last
        # Nothing more has traded. The trade time can still wobble back a second from one message to the
        # next, which must not put this price into the minute before.
        repeat = last and t.price == last.price and t.day_volume == last.day_volume
        if repeat and (t.day_volume is not None or t.traded_ms == last.traded_ms):
            count["duplicates"] += 1
            self.last = t._replace(traded_ms=max(t.traded_ms, last.traded_ms))  # bid and ask may have moved
            return
        # MCX dates trades to the second, so an equal time with more volume is a newer trade.
        stale = last and (t.traded_ms, t.day_volume or 0) < (last.traded_ms, last.day_volume or 0)
        volume = 0
        if last and not stale and t.day_volume is not None and last.day_volume is not None:
            volume = t.day_volume - last.day_volume
            if volume < 0:
                count["volume_fell"] += 1
                volume = 0
                t = t._replace(day_volume=last.day_volume)
            elif volume > t.size:
                count["merged"] += 1  # several trades between two snapshots
            # Over a break the volume belongs to several minutes, unless both ends are in the same one.
            if fresh and self.minute(last.traded_ms) != m and last.traded_ms >= self.day_ms:
                volume = 0
        if not stale:
            self.last = t
        if not 0 <= m < self.minutes:
            return
        bar = self.bars.get(m)
        if m <= self.settled or (bar and bar.final):
            count["late" if stale or not fresh else "known"] += 1  # the exchange's candle already covers it
            return
        if bar is None:
            if stale and self.minute(last.traded_ms) - m > 1:
                count["late"] += 1
                return
            whole = self.watched_from <= self.end(m) - 60_000
            bar = self.bars[m] = Bar(m, *[t.price] * 4, volume, t.traded_ms, t.traded_ms, 1, whole)
        else:
            if bar.source == "flat":  # its only trades were reported after we had closed it
                bar.open = bar.high = bar.low = bar.close = t.price
                bar.source, bar.first_ms, bar.last_ms = "ticks", t.traded_ms, t.traded_ms
            bar.high, bar.low = max(bar.high, t.price), min(bar.low, t.price)
            if t.traded_ms < bar.first_ms:
                bar.open, bar.first_ms = t.price, t.traded_ms
            if not stale and t.traded_ms >= bar.last_ms:
                bar.close, bar.last_ms = t.price, t.traded_ms
            bar.volume += volume
            bar.ticks += 1
        if stale:
            count["out_of_order"] += 1
        self.changed.add(m)

    def settle(self, m: int, candle: Ohlc, at_ms: int, source: str, count: Counter) -> None:
        """Take the finished candle for a minute from the exchange, or from REST where we have none."""
        if not 0 <= m < self.minutes:
            return
        bar = self.bars.get(m)
        if bar is None:
            if m <= self.settled - KEEP_MINUTES:
                return
            bar = self.bars[m] = Bar(m, *candle, 0, 0, 0, False)
        if bar.final == candle or (source == "rest" and bar.final):
            return
        if bar.final and bar.source == "exchange":
            count["revised"] += 1
        after = max(0, at_ms - self.end(m))
        if self.watched_from is not None and self.watched_from <= self.end(m):  # else the delay is ours, not the feed's
            bar.settled_ms = after if source == "exchange" and bar.settled_ms is None else bar.settled_ms
            bar.ready_ms = after if bar.ready_ms is None else bar.ready_ms
        bar.final, bar.source = candle, source
        if source == "exchange":
            self.settled = max(self.settled, m)
        self.changed.add(m)

    def close(self, m: int) -> None:
        """Called once the clock has passed the end of a minute by the grace period."""
        start = self.end(m) - 60_000
        bar = self.bars.get(m)
        if bar is None:
            # REST gives a minute without trades a flat candle with no volume, so do the same.
            if self.watched_from is None or self.watched_from > start or m <= self.settled:
                return
            # The next minute's first trade may be in already, so look at the candle before first.
            earlier = max((n for n in self.bars if n < m), default=None)
            if earlier is not None:
                price = (self.bars[earlier].final or self.bars[earlier].ours).close
            elif self.last and self.day_ms <= self.last.traded_ms < start:
                price = self.last.price
            else:
                return
            bar = self.bars[m] = Bar(m, price, price, price, price, 0, 0, 0, 0, True, source="flat")
        if bar.ready_ms is None and bar.whole:
            bar.ready_ms = GRACE_MS
        self.changed.add(m)

    def take_changes(self, now_minute: int) -> list[Bar]:
        """Finished candles to save. Old ones are then dropped from memory."""
        done = sorted(m for m in self.changed if m < now_minute)
        self.changed.difference_update(done)
        found = [self.bars[m] for m in done if m in self.bars]
        for m in [m for m in self.bars if m < now_minute - KEEP_MINUTES]:
            # A thinly traded stock's last candle is settled only at its next trade.
            if m <= self.settled or self.bars[m].final or self.bars[m].source == "flat":
                del self.bars[m]
        return found
