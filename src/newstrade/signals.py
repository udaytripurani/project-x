"""Decide whether a setup becomes a signal, and work out what a signal went on to do."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path

from newstrade import config
from newstrade.market import SESSION_MINUTES, Candle, Day, Quote
from newstrade.reaction import Reaction, average_range, pct
from newstrade.setups import Setup


@dataclass(frozen=True)
class Market:
    """Nifty's condition: normal, weak, sharp_fall or unknown."""

    condition: str
    move_adr: float | None


def market_condition(nifty: list[Candle], days: list[Day]) -> Market:
    adr = average_range(days)
    if not nifty or not adr:
        return Market("unknown", None)
    price = nifty[-1].close
    move = pct(price, days[-1].close) / adr
    # An index has no volume, so its average price so far stands in for VWAP.
    below_average = price < sum(c.close for c in nifty) / len(nifty)
    if move <= -config.SHARP_FALL_ADR:
        return Market("sharp_fall", move)
    if move <= -config.WEAK_MARKET_ADR and below_average:
        return Market("weak", move)
    return Market("normal", move)


@dataclass(frozen=True)
class Context:
    """Everything the checks need to know about one stock at one minute."""

    now: int
    status: str
    sentiment: str
    nqs: int
    reaction: Reaction
    market: Market
    window_start: int  # minute the news window opened
    arrived_stale: bool
    repeated: bool
    quote: Quote | None
    quote_age: float  # seconds
    trade_age: float | None  # seconds since the last trade
    traded_value_crore: float | None
    surveillance: str | None  # reason, "" if clear, None if the list is unavailable
    previous_close: float
    reference_current: bool  # daily prices include the last session
    resistance: tuple[float, ...]


def target_of(setup: Setup) -> float:
    return setup.entry + config.TARGET_R * (setup.entry - setup.stop)


def reasons_to_reject(setup: Setup, c: Context) -> list[str]:
    """Every failed check, not only the first, so rejections can be studied later."""
    r, no = c.reaction, []
    blend = (c.nqs + r.score) / 2

    if c.status != "CONFIRMED":
        no.append(f"news is {c.status.lower()}")
    if c.sentiment != "positive":
        no.append(f"news is {c.sentiment}")
    if c.nqs < config.MIN_NQS:
        no.append(f"news score {c.nqs} is below {config.MIN_NQS}")
    if r.score < config.MIN_MRS:
        no.append(f"market score {r.score} is below {config.MIN_MRS}")
    if blend < config.MIN_BLEND:
        no.append(f"combined score {blend:.1f} is below {config.MIN_BLEND}")
    if r.kind == "negative":
        no.append("market reaction is negative")

    if c.arrived_stale:
        no.append("news was already old when first seen")
    if c.repeated:
        no.append("news repeats an earlier event")
    if c.now - c.window_start > config.NEWS_VALID_MINUTES:
        no.append("news window has expired")
    if c.now > config.LAST_SIGNAL_MINUTE:
        no.append("too late in the day for a new signal")

    if r.state == "unknown":
        no.append("price extension is unknown")
    elif r.state in ("extended", "exhausted") and setup.name == "immediate_momentum":
        no.append(f"price is {r.state}")
    # An extended stock may signal from a new setup, but only close to where that setup broke out.
    distance = pct(setup.entry, setup.level) / r.adr_pct
    if distance > config.MAX_ENTRY_DISTANCE_ADR:
        no.append("entry is too far above the trigger level")

    above_vwap = bool(r.vwap and r.price > r.vwap)
    if c.market.condition == "unknown":
        no.append("market condition is unknown")
    elif c.market.condition == "weak":
        if r.score < config.WEAK_MARKET_MIN_MRS:
            no.append(f"weak market needs a market score of {config.WEAK_MARKET_MIN_MRS}")
        if (r.vs_nifty or 0) <= 0 or (r.vs_sector or 0) <= 0:
            no.append("weak market needs a stock stronger than Nifty and its sector")
    elif c.market.condition == "sharp_fall":
        if not (r.score >= config.SHARP_FALL_MIN_MRS and r.price > c.previous_close and above_vwap):
            no.append("market is falling sharply")

    stop_pct = (setup.entry - setup.stop) / setup.entry * 100
    if stop_pct < config.MIN_STOP_PCT:
        no.append(f"stop is too close ({stop_pct:.2f}%)")
    elif stop_pct > config.MAX_STOP_PCT:
        no.append(f"stop is too far ({stop_pct:.2f}%)")
    target = target_of(setup)
    blocking = [level for level in c.resistance if setup.entry < level < target]
    if blocking:
        no.append(f"resistance at {min(blocking):.2f} is below the target")

    if c.surveillance is None:
        no.append("surveillance list is unavailable")
    elif c.surveillance:
        no.append(c.surveillance)
    if c.traded_value_crore is None or c.traded_value_crore < config.MIN_TRADED_VALUE_CRORE:
        no.append("traded value is too low")
    if not c.reference_current:
        no.append("daily prices are out of date")
    if c.quote is None or c.quote_age > config.STALE_QUOTE_SECONDS:
        no.append("no current quote")
    else:
        spread = c.quote.spread_pct
        if spread is None or spread > config.MAX_SPREAD_PCT:
            no.append("spread is too wide" if spread is not None else "spread is unknown")
        if c.trade_age is None or c.trade_age > config.STALE_TRADE_SECONDS:
            no.append("no recent trades")
        if c.quote.upper_circuit and target > c.quote.upper_circuit:
            no.append("target is beyond the price band")
        if not setup.stop < c.quote.price <= setup.entry + config.RUNAWAY_R * (setup.entry - setup.stop):
            no.append("price has already left the entry")
    return no


# Outcomes


@dataclass(frozen=True)
class Outcome:
    status: str  # waiting, open, unfilled, stopped, target or closed
    fill: float | None = None
    filled_minute: int | None = None
    exit: float | None = None
    exit_minute: int | None = None

    @property
    def finished(self) -> bool:
        return self.status in ("unfilled", "stopped", "target", "closed")


def settle(
    day: list[Candle], sent: int, entry: float, stop: float, target: float, now: int, at_market: bool = False
) -> Outcome:
    """Follow a signal through finished candles. Doubtful cases are decided against the signal.

    The candle in progress when the signal went out is skipped, because part of it had
    already happened. `at_market` buys at that candle's close and is used for the baseline.
    """
    candles = [c for c in day if c.minute < now]
    fill = filled = None
    if at_market:
        first = next((c for c in candles if c.minute >= sent), None)
        if first is None:
            return Outcome("waiting")
        fill, filled = first.close, first.minute
        if fill <= stop:
            return Outcome("unfilled")
        target = fill + config.TARGET_R * (fill - stop)
    else:
        runaway = entry + config.RUNAWAY_R * (entry - stop)
        for c in candles:
            if c.minute <= sent:
                continue
            if c.minute > sent + config.ENTRY_EXPIRY_MINUTES:
                return Outcome("unfilled")
            if c.open > entry and c.high > runaway:
                return Outcome("unfilled")
            if c.low <= entry:
                fill, filled = entry, c.minute
                if c.low <= stop:
                    return Outcome("stopped", fill, filled, min(stop, c.open), c.minute)
                break  # a target touched in the entry candle may have come before the fill
        if fill is None:
            return Outcome("unfilled" if now > sent + config.ENTRY_EXPIRY_MINUTES + 1 else "waiting")

    for c in candles:
        if c.minute <= filled:
            continue
        if c.minute >= config.CLOSE_OUT_MINUTE:
            return Outcome("closed", fill, filled, c.open, c.minute)
        if c.low <= stop:
            return Outcome("stopped", fill, filled, min(stop, c.open), c.minute)
        if c.high >= target:
            return Outcome("target", fill, filled, target, c.minute)
    if now >= SESSION_MINUTES:  # no trades after 15:15
        return Outcome("closed", fill, filled, candles[-1].close, candles[-1].minute)
    return Outcome("open", fill, filled)


def net_r(outcome: Outcome, risk: float, spread_pct: float | None) -> float | None:
    """Result in multiples of planned risk, after costs and the spread."""
    if outcome.fill is None or outcome.exit is None or risk <= 0:
        return None
    cost = (config.COST_PCT + (spread_pct or config.DEFAULT_SPREAD_PCT)) / 100 * outcome.fill
    return (outcome.exit - outcome.fill - cost) / risk


def run_id() -> str:
    """Identifies the exact rules in force. Editing any rule, prompt or setting starts a new run."""
    here = Path(__file__).parent
    names = ("config", "llm", "scoring", "analysis", "reaction", "setups", "signals", "trader")
    return hashlib.sha256(b"".join((here / f"{n}.py").read_bytes() for n in names)).hexdigest()[:8]
