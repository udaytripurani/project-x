"""Run the rules over stored sessions, minute by minute, using only what was known at each minute."""

from __future__ import annotations

from bisect import bisect_right
from datetime import date

from newstrade.market import SESSION_MINUTES, Candle

from rallyscan import settings
from rallyscan.detect import Rally, Snapshot, check
from rallyscan.history import INDEX, History, average_volume
from rallyscan.paper import follow


def index_moves(candles: list[Candle], previous_close: float) -> list[float | None]:
    """The index's change at the end of each minute, carrying the last price forward."""
    closes = {c.minute: c.close for c in candles}
    out, last = [], None
    for m in range(SESSION_MINUTES):
        last = closes.get(m, last)
        out.append((last / previous_close - 1) * 100 if last else None)
    return out


def first_rally(
    day: list[Candle], previous_close: float, usual: list[float], nifty: list[float | None]
) -> tuple[int, Rally] | None:
    high = volume = value = 0.0
    for i, c in enumerate(day):
        high, volume = max(high, c.high), volume + c.volume
        value += (c.high + c.low + c.close) / 3 * c.volume
        snap = Snapshot(c.close, previous_close, high, volume, value / volume if volume else None)
        if rally := check(c.minute + 1, snap, usual, nifty[c.minute]):
            return c.minute + 1, rally
    return None


def run(history: History, symbols: list[str], days: list[date]) -> list[dict]:
    index = {}
    for day in days:
        before = history.previous_close(INDEX.symbol, day)
        index[day] = index_moves(history.session(INDEX.symbol, day), before) if before else [None] * SESSION_MINUTES
    found = []
    stored = history.days()
    for symbol in symbols:
        sessions = {d: s for d in stored if (s := history.session(symbol, d))}
        have = sorted(sessions)
        for day in days:
            past = have[: bisect_right(have, day)]
            past = [d for d in past if d < day][-settings.VOLUME_DAYS :]
            before = history.previous_close(symbol, day)
            if day not in sessions or len(past) < settings.MIN_VOLUME_DAYS or not before:
                continue
            hit = first_rally(sessions[day], before, average_volume([sessions[d] for d in past]), index[day])
            if hit:
                minute, rally = hit
                res = follow(sessions[day], minute, rally.price)
                found.append(
                    {
                        "day": day, "symbol": symbol, "minute": minute, "rally": rally, "status": res.outcome.status,
                        "net_r": res.net_r, "after_30": res.after_30, "after_60": res.after_60,
                        "at_close": res.at_close, "first_kind": None,
                    }
                )  # fmt: skip
    # The daily limit takes alerts in the order they would have come.
    kept, count = [], {}
    for r in sorted(found, key=lambda r: (r["day"], r["minute"], -r["rally"].volume_ratio)):
        count[r["day"]] = count.get(r["day"], 0) + 1
        if count[r["day"]] <= settings.MAX_ALERTS_PER_DAY:
            kept.append(r)
    return kept
