"""The four entry setups. Each looks at finished candles and either triggers on the latest or not."""

from __future__ import annotations

from dataclasses import dataclass

from newstrade import config
from newstrade.market import Candle
from newstrade.reaction import Reference, vwap_by_minute


@dataclass(frozen=True)
class Setup:
    name: str
    entry: float
    stop: float
    level: float  # the price whose break triggered the entry
    base_start: int  # minute at which the pattern began forming


def _average_volume(candles: list[Candle]) -> float:
    return sum(c.volume for c in candles) / len(candles) if candles else 0.0


def consolidation_breakout(day: list[Candle], vwaps: list, adr_price: float, ref: Reference) -> Setup | None:
    """A tight range of at least 10 minutes above VWAP, then a close above it on raised volume."""
    trigger, before = day[-1], day[:-1]
    base = [c for c in before if c.minute >= ref.minute][-config.RANGE_MINUTES :]
    if len(base) < config.RANGE_MINUTES or trigger.minute - base[0].minute > config.RANGE_MINUTES + 2:
        return None  # too few minutes, or too many without trades
    high, low = max(c.high for c in base), min(c.low for c in base)
    average = sum(c.close for c in base) / len(base)
    vwap = vwaps[base[-1].minute]
    if high - low > config.RANGE_MAX_ADR * adr_price or not vwap or average <= vwap:
        return None
    if trigger.close <= high or trigger.volume < config.RAISED_VOLUME * _average_volume(base):
        return None
    return Setup("consolidation_breakout", trigger.close, low, high, base[0].minute)


def pullback_continuation(day: list[Candle], vwaps: list, adr_price: float, ref: Reference) -> Setup | None:
    """The news move gives back 30-60%, holds VWAP, then breaks the prior candle's high."""
    since = [c for c in day if c.minute >= ref.minute]
    if len(since) < 6:
        return None
    trigger, prior, before = since[-1], since[-2], since[:-1]
    peak = max(before, key=lambda c: c.high)
    dip = [c for c in before if c.minute > peak.minute]
    if len(dip) < 3:
        return None
    move = peak.high - ref.price
    low = min(c.low for c in dip)
    if move < config.PULLBACK_MIN_MOVE_ADR * adr_price:
        return None
    if not config.PULLBACK_MIN <= (peak.high - low) / move <= config.PULLBACK_MAX:
        return None
    if any(vwaps[c.minute] is None or c.close < vwaps[c.minute] for c in dip):
        return None
    # Only the first turn counts, so a later wobble does not trigger again.
    turned = any(b.close > a.high for a, b in zip(dip, dip[1:]))
    if turned or trigger.close <= prior.high:
        return None
    return Setup("pullback_continuation", trigger.close, low, prior.high, peak.minute)


def vwap_reclaim(day: list[Candle], vwaps: list, adr_price: float, ref: Reference) -> Setup | None:
    """At least 5 minutes below VWAP, then two closes above it on raised volume."""
    since = [c for c in day if c.minute >= ref.minute]
    need = config.RECLAIM_MINUTES_BELOW
    if len(since) < need + 2 or any(vwaps[c.minute] is None for c in since):
        return None
    first, second, below = since[-2], since[-1], since[-2 - need : -2]
    if not all(c.close < vwaps[c.minute] for c in below):
        return None
    if first.close <= vwaps[first.minute] or second.close <= vwaps[second.minute]:
        return None
    if _average_volume([first, second]) < config.RAISED_VOLUME * _average_volume(below):
        return None
    return Setup("vwap_reclaim", second.close, min(c.low for c in below), vwaps[second.minute], below[0].minute)


def immediate_momentum(
    day: list[Candle], vwaps: list, ref: Reference, seen_minute: int, state: str, rvol: float | None
) -> Setup | None:
    """Strong volume within 10 minutes of the news arriving, while the price is still fresh."""
    last = day[-1]
    if state != "fresh" or (rvol or 0) < config.MOMENTUM_MIN_RVOL:
        return None
    if not 0 <= last.minute + 1 - max(seen_minute, 0) <= config.MOMENTUM_MINUTES or last.minute < ref.minute:
        return None
    recent = day[-6:-1]
    if len(recent) < 5 or last.close <= max(c.high for c in recent):
        return None
    if not vwaps[last.minute] or last.close <= vwaps[last.minute]:
        return None
    return Setup("immediate_momentum", last.close, min(c.low for c in recent), max(c.high for c in recent), last.minute)


def detect(
    day: list[Candle], now: int, ref: Reference, adr: float, seen_minute: int, state: str, rvol: float | None
) -> list[Setup]:
    """Setups triggered by the candle that has just finished, in order of preference."""
    day = [c for c in day if c.minute < now]
    if not day or day[-1].minute != now - 1:
        return []
    vwaps = vwap_by_minute(day, now)
    adr_price = adr / 100 * ref.price
    found = [
        consolidation_breakout(day, vwaps, adr_price, ref),
        pullback_continuation(day, vwaps, adr_price, ref),
        vwap_reclaim(day, vwaps, adr_price, ref),
        immediate_momentum(day, vwaps, ref, seen_minute, state, rvol),
    ]
    buffer = config.STOP_BUFFER_ADR * adr_price
    return [Setup(s.name, s.entry, s.stop - buffer, s.level, s.base_start) for s in found if s]
