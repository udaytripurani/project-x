"""What buying each alert would have done, after costs. No order is ever placed."""

from __future__ import annotations

from dataclasses import dataclass

from newstrade.market import SESSION_MINUTES, Candle
from newstrade.signals import Outcome, net_r, settle

from rallyscan import settings


@dataclass(frozen=True)
class Result:
    outcome: Outcome
    net_r: float | None  # in multiples of the risk taken, after costs
    after_30: float | None  # percent from the fill, before costs
    after_60: float | None
    at_close: float | None


def follow(day: list[Candle], minute: int, price: float, now: int = SESSION_MINUTES) -> Result:
    """Buy at the end of the minute after the alert; newstrade's own rules decide the exit."""
    stop = price * (1 - settings.STOP_PCT / 100)
    out = settle(day, minute, price, stop, 0.0, now, at_market=True)
    if out.fill is None:
        return Result(out, None, None, None, None)

    def change(at: int) -> float | None:
        if at > now:
            return None
        last = [c for c in day if out.filled_minute <= c.minute < at]
        return (last[-1].close / out.fill - 1) * 100 if last else None

    return Result(
        out, net_r(out, out.fill - stop, None), change(out.filled_minute + 31), change(out.filled_minute + 61), change(SESSION_MINUTES)
    )
