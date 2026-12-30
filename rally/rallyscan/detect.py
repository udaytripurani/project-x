"""Decide whether a stock is rallying on unusual volume. Pure calculation, no I/O."""

from __future__ import annotations

from dataclasses import dataclass

from rallyscan import settings


@dataclass(frozen=True)
class Snapshot:
    """One stock at one minute."""

    price: float
    previous_close: float
    high: float
    volume: float  # since the open
    vwap: float | None
    upper_circuit: float | None = None


@dataclass(frozen=True)
class Rally:
    price: float
    move_pct: float
    vs_nifty: float
    volume_ratio: float
    below_high_pct: float
    value_crore: float


def check(minute: int, s: Snapshot, usual: list[float] | None, nifty_move: float | None) -> Rally | None:
    """`minute` is whole minutes since 9:15; `usual` is average volume traded by the end of each minute."""
    if not settings.FIRST_MINUTE <= minute <= settings.LAST_MINUTE:
        return None
    if not usual or not usual[minute - 1] or nifty_move is None or not s.vwap or s.previous_close <= 0:
        return None  # a missing figure is never taken as good
    move = (s.price / s.previous_close - 1) * 100
    r = Rally(
        price=s.price,
        move_pct=move,
        vs_nifty=move - nifty_move,
        volume_ratio=s.volume / usual[minute - 1],
        below_high_pct=(1 - s.price / s.high) * 100 if s.high else 0.0,
        value_crore=s.volume * s.vwap / 1e7,
    )
    if (
        r.move_pct < settings.MIN_MOVE_PCT
        or r.vs_nifty < settings.MIN_VS_NIFTY
        or r.volume_ratio < settings.MIN_VOLUME_RATIO
        or r.below_high_pct > settings.MAX_BELOW_HIGH_PCT
        or r.value_crore < settings.MIN_VALUE_CRORE
        or s.price < s.vwap
    ):
        return None
    if s.upper_circuit and s.price >= s.upper_circuit:
        return None  # nobody is selling, so it could not be bought
    return r
