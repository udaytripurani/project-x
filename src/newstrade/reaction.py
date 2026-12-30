"""Market Reaction Score and price extension. Pure calculations on candles: no I/O, no news score.

All moves are divided by the stock's average daily range (ADR), so a calm stock and a
volatile one can be compared.
"""

from __future__ import annotations

from bisect import bisect_right
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date
from math import sqrt

from newstrade import config
from newstrade.market import SESSION_MINUTES, Candle, Day

WINDOWS = (1, 5, 15, 30, 60, 120, 240)
BUCKET = 30  # minutes; moves are compared with the same time of day
ADR_DAYS = 20


def average_range(days: list[Day]) -> float | None:
    """Mean of (high - low) / previous close over the last 20 sessions, in percent."""
    ranges = [(d.high - d.low) / p.close * 100 for p, d in zip(days, days[1:])][-ADR_DAYS:]
    return sum(ranges) / len(ranges) if len(ranges) >= 5 else None


def closes_by_minute(candles: list[Candle], until: int) -> list[float | None]:
    """Close at each minute, carrying the last price through minutes without trades."""
    by_minute = {c.minute: c.close for c in candles}
    out, last = [], None
    for m in range(until):
        last = by_minute.get(m, last)
        out.append(last)
    return out


def vwap_by_minute(candles: list[Candle], until: int) -> list[float | None]:
    by_minute = {c.minute: c for c in candles}
    out, value, volume, last = [], 0.0, 0.0, None
    for m in range(until):
        if c := by_minute.get(m):
            value += (c.high + c.low + c.close) / 3 * c.volume
            volume += c.volume
            last = value / volume if volume else last
        out.append(last)
    return out


def pct(new: float, old: float) -> float:
    return (new / old - 1) * 100


class Normal:
    """How far this stock normally moves, by measure and time of day."""

    def __init__(self) -> None:
        self.samples: dict[tuple, list[float]] = defaultdict(list)
        self.sessions = 0

    @classmethod
    def build(cls, histories: Iterable[dict[date, list[Candle]]]) -> Normal:
        self = cls()
        for sessions in histories:
            past: list[Day] = []
            for day, candles in sorted(sessions.items()):
                adr = average_range(past)
                if adr and len(candles) >= SESSION_MINUTES // 3:
                    self._add(candles, past[-1].close, adr)
                past.append(Day(day, max(c.high for c in candles), min(c.low for c in candles), candles[-1].close))
        for values in self.samples.values():
            values.sort()
        return self

    def _add(self, candles: list[Candle], previous_close: float, adr: float) -> None:
        self.sessions += 1
        closes = closes_by_minute(candles, SESSION_MINUTES)
        vwaps = vwap_by_minute(candles, SESSION_MINUTES)
        self.samples["gap",].append(pct(candles[0].open, previous_close) / adr)
        for m, close in enumerate(closes):
            if close is None:
                continue
            bucket = m // BUCKET
            self.samples["day", bucket].append(pct(close, previous_close) / adr)
            if vwaps[m]:
                self.samples["vwap", bucket].append(pct(close, vwaps[m]) / adr)
            for w in WINDOWS:
                if m >= w and closes[m - w]:
                    self.samples["return", w, bucket].append(pct(close, closes[m - w]) / adr)

    def percentile(self, key: tuple, value: float) -> float | None:
        values = self.samples.get(key)
        if not values or len(values) < 15:
            return None
        return bisect_right(values, value) / len(values) * 100


@dataclass(frozen=True)
class Reference:
    """When the news came out, relative to the session being watched."""

    minute: int  # 0 for news from before the open
    price: float  # last price before publication
    overnight: bool
    sessions_ago: int = 1  # more than 1 if the first report is older than the previous close
    late_minute: int | None = None  # set if the news came out just before the previous close


@dataclass
class Reaction:
    score: int
    parts: dict[str, int]
    kind: str  # strong_buying, absorption, negative or delayed_momentum
    state: str  # fresh, early, extended or exhausted
    percentiles: dict[str, float]
    price: float
    vwap: float | None
    move_pct: float  # since just before publication
    move_adr: float
    relative_volume: float | None
    vs_nifty: float | None
    vs_sector: float | None
    adr_pct: float
    flags: list[str] = field(default_factory=list)


def _scaled(value: float | None, zero: float, full: float) -> float:
    """0 at `zero`, 1 at `full`, straight line between."""
    return 0.0 if value is None else min(1.0, max(0.0, (value - zero) / (full - zero)))


def relative_volume(today: list[Candle], history: dict[date, list[Candle]], start: int, now: int) -> float | None:
    """Volume since the news (at most the last hour) against the same minutes in past sessions."""
    start = max(start, now - 60, 0)
    recent = sorted(history)[-config.VOLUME_SESSIONS :]
    if len(recent) < 5 or start >= now:
        return None
    usual = sum(c.volume for d in recent for c in history[d] if start <= c.minute < now) / len(recent)
    return sum(c.volume for c in today if start <= c.minute < now) / usual if usual else None


def index_move(candles: list[Candle], start: int, previous_close: float | None, overnight: bool) -> float | None:
    if not candles:
        return None
    if overnight:
        base = previous_close
    else:
        base = next((c.close for c in reversed(candles) if c.minute < start), candles[0].open)
    return pct(candles[-1].close, base) if base else None


def _bars(candles: list[Candle], size: int = 5) -> list[tuple[float, float]]:
    """(high, low) of each block of minutes."""
    blocks: dict[int, list[Candle]] = defaultdict(list)
    for c in candles:
        blocks[c.minute // size].append(c)
    return [(max(c.high for c in b), min(c.low for c in b)) for _, b in sorted(blocks.items())]


def _extension(
    closes: list[float | None], vwaps: list[float | None], m: int, ref: Reference, adr: float, normal: Normal
) -> dict[str, float]:
    """Percentile of each measure of how stretched the price is at minute m."""
    price, bucket = closes[m], m // BUCKET
    found: dict[str, float | None] = {}
    if ref.overnight:
        # Several sessions of normal drift are wider than one, by the square root of time.
        move = pct(price, ref.price) / adr / sqrt(ref.sessions_ago)
        found["since_news"] = normal.percentile(("day", bucket), move)
    else:
        window = min(WINDOWS, key=lambda w: abs(w - max(1, m - ref.minute)))
        found["since_news"] = normal.percentile(("return", window, bucket), pct(price, ref.price) / adr)
    for w in (1, 5, 15, 30):
        if m >= w and closes[m - w]:
            found[f"{w}m"] = normal.percentile(("return", w, bucket), pct(price, closes[m - w]) / adr)
    if vwaps[m]:
        found["vwap"] = normal.percentile(("vwap", bucket), pct(price, vwaps[m]) / adr)
    return {k: round(v, 1) for k, v in found.items() if v is not None}


# One-minute and five-minute bursts are logged, but are too brief to call a stock extended.
_STATE_MEASURES = ("since_news", "30m", "vwap")


def _stretch(percentiles: dict[str, float]) -> float:
    return max((percentiles[k] for k in _STATE_MEASURES if k in percentiles), default=0.0)


def measure(
    today: list[Candle],
    now: int,
    ref: Reference,
    adr: float,
    normal: Normal,
    history: dict[date, list[Candle]],
    nifty_move: float | None,
    sector_move: float | None,
) -> Reaction | None:
    """Reaction at `now`, using only candles that have finished. None before the first one."""
    today = [c for c in today if c.minute < now]
    if not today:
        return None
    closes, vwaps = closes_by_minute(today, now), vwap_by_minute(today, now)
    last = now - 1
    price, vwap = closes[last], vwaps[last]
    move = pct(price, ref.price)
    since = [c for c in today if c.minute >= ref.minute]
    rvol = relative_volume(today, history, ref.minute, now)
    flags = []
    if rvol is None:
        flags.append("relative volume not available")

    percentiles = _extension(closes, vwaps, last, ref, adr, normal)
    if "since_news" not in percentiles:
        flags.append("too little price history to judge extension")
    if ref.overnight:
        gap = normal.percentile(("gap",), pct(today[0].open, ref.price) / adr / sqrt(ref.sessions_ago))
        if gap is not None:
            percentiles["gap"] = round(gap, 1)

    bars = _bars(since)[-4:]
    lower_lows = len(bars) >= 3 and bars[-1][1] < bars[-2][1] < bars[-3][1]
    # Only the move since the news counts here: a brief spike must not mark the whole day.
    was_extended = any(
        _extension(closes, vwaps, m, ref, adr, normal).get("since_news", 0) > config.EXTENDED_PERCENTILE
        for m in {*range(max(ref.minute, 0), now, 5), last}
        if closes[m] is not None
    )
    stretch = _stretch(percentiles)
    if "since_news" not in percentiles:
        state = "unknown"
    elif was_extended and ((vwap and price < vwap) or lower_lows):
        state = "exhausted"
    elif stretch > config.EXTENDED_PERCENTILE:
        state = "extended"
    elif stretch >= config.EARLY_PERCENTILE:
        state = "early"
    else:
        state = "fresh"

    vs_nifty = move - nifty_move if nifty_move is not None else None
    vs_sector = move - sector_move if sector_move is not None else None
    earlier_vwap = vwaps[max(0, last - 10)]
    above = bool(vwap and price > vwap)
    rising = bool(vwap and earlier_vwap and last >= 10 and vwap > earlier_vwap)
    steps = list(zip(bars, bars[1:]))
    higher_highs = sum(b[0] > a[0] for a, b in steps) / len(steps) if steps else 0.0
    higher_lows = sum(b[1] > a[1] for a, b in steps) / len(steps) if steps else 0.0

    parts = {
        "volume": round(30 * _scaled(rvol, 1.0, 3.0)),
        "return": round(20 * _scaled(move / adr, 0.0, 0.5)),
        "strength": round(
            10 * _scaled(vs_nifty / adr if vs_nifty is not None else None, 0.0, 0.4)
            + 10 * _scaled(vs_sector / adr if vs_sector is not None else None, 0.0, 0.4)
        ),
        "vwap": 10 * above + 5 * (above and rising),
        "structure": round(7.5 * higher_highs + 7.5 * higher_lows),
    }

    first_part = closes[min(last, ref.minute + 14)]
    quiet_start = now - ref.minute > 25 and first_part is not None and abs(pct(first_part, ref.price)) / adr < 0.25
    if move / adr <= -0.25:
        kind = "negative"
    elif move / adr >= 0.25 and above and (rvol or 0) >= 1.5:
        kind = "delayed_momentum" if quiet_start else "strong_buying"
    else:
        kind = "absorption"

    return Reaction(
        sum(parts.values()), parts, kind, state, percentiles, price, vwap, move, move / adr, rvol,
        vs_nifty, vs_sector, adr, flags,
    )  # fmt: skip
