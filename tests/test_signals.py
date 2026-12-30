from __future__ import annotations

import json
from dataclasses import replace
from datetime import date, datetime, timedelta

import pytest

from newstrade import alerts, market, trader
from newstrade.feeds import IST
from newstrade.market import Candle, Day, Quote, stock_key
from newstrade.monitor import Watcher
from newstrade.reaction import Reaction, Reference
from newstrade.setups import Setup, detect
from newstrade.signals import Context, Market, market_condition, net_r, reasons_to_reject, settle
from newstrade.store import Store
from newstrade.surveillance import MEASURES, parse
from newstrade.universe import Stock, Universe

TODAY = date(2026, 12, 30)
REF = Reference(0, 100.0, True)


def bar(m, close, volume=100.0, low=None, high=None, start=None):
    start = close if start is None else start
    return Candle(m, start, high or max(start, close) + 0.02, low or min(start, close) - 0.02, close, volume)


def names(day, now=None, state="fresh", rvol=1.0, seen=0, adr=2.0):
    return [s.name for s in detect(day, now or day[-1].minute + 1, REF, adr, seen, state, rvol)]


# Setups

RISE = [bar(m, 100 + m * 0.1) for m in range(11)]
RANGE = RISE + [bar(m, 101 + (m % 2) * 0.05) for m in range(11, 21)]


def test_breakout_needs_raised_volume_and_a_close_above_the_range():
    assert names([*RANGE, bar(21, 101.3, 200)]) == ["consolidation_breakout"]
    assert names([*RANGE, bar(21, 101.3, 120)]) == []
    assert names([*RANGE, bar(21, 101.05, 200, high=101.4)]) == []


def test_breakout_needs_a_tight_range():
    wide = [replace(c, low=c.low - 0.7) if c.minute == 15 else c for c in RANGE]
    assert names([*wide, bar(21, 101.3, 200)]) == []


def test_breakout_stop_is_below_the_range():
    s = detect([*RANGE, bar(21, 101.3, 200)], 22, REF, 2.0, 0, "fresh", 1.0)[0]
    assert s.entry == 101.3 and s.stop < min(c.low for c in RANGE[-10:]) and s.level < s.entry


# A move from 100 to 102, then a dip to 101.1. Early volume keeps VWAP below the dip.
SPIKE = [bar(m, 100 + m * 0.2, 500 if m < 4 else 50) for m in range(11)]
DIP = [bar(11, 101.7), bar(12, 101.4), bar(13, 101.15)]


def test_pullback_triggers_on_the_first_turn_only():
    turn = bar(14, 101.4)
    assert names([*SPIKE, *DIP, turn]) == ["pullback_continuation"]
    assert "pullback_continuation" not in names([*SPIKE, *DIP, turn, bar(15, 101.6)])


def test_shallow_pullback_does_not_count():
    assert names([*SPIKE, bar(11, 101.9), bar(12, 101.8), bar(13, 101.75), bar(14, 101.9)]) == []


def test_vwap_reclaim_needs_two_closes_and_volume():
    fall = [bar(m, 100, 300) for m in range(5)] + [bar(m, 99.5, 50) for m in range(5, 12)]
    assert names([*fall, bar(12, 100.2, 100)]) == []
    assert names([*fall, bar(12, 100.2, 100), bar(13, 100.3, 100)]) == ["vwap_reclaim"]
    assert names([*fall, bar(12, 100.2, 60), bar(13, 100.3, 60)]) == []


def test_momentum_only_when_fresh_early_and_on_volume():
    day = [bar(m, 100 + m * 0.1) for m in range(7)]
    assert names(day, rvol=4) == ["immediate_momentum"]
    assert names(day, rvol=4, state="early") == []
    assert names(day, rvol=2) == []
    assert names([bar(m, 100 + m * 0.02) for m in range(15)], rvol=4) == []


def test_unfinished_or_missing_candles_give_nothing():
    day = [*RANGE, bar(21, 101.3, 200)]
    assert names(day, now=21) == []  # the trigger candle is still forming
    assert names(day, now=24) == []  # nothing traded in the last minutes


# Checks


def reaction(**changes):
    base = Reaction(80, {}, "strong_buying", "fresh", {}, 101.0, 100.5, 1.0, 0.5, 3.0, 0.8, 0.8, 2.0)
    return replace(base, **changes)


SETUP = Setup("consolidation_breakout", 101.0, 100.2, 100.9, 10)
QUOTE = Quote(101.0, 100.98, 101.02, 1e6, 100.5, 90.0, 110.0, None)
GOOD = Context(
    now=60, status="CONFIRMED", sentiment="positive", nqs=80, reaction=reaction(), market=Market("normal", 0.0),
    window_start=0, arrived_stale=False, repeated=False, quote=QUOTE, quote_age=1, trade_age=5, traded_value_crore=50.0,
    surveillance="", previous_close=100.0, reference_current=True, resistance=(100.9, 100.5, 105.0),
)  # fmt: skip


def test_good_setup_passes():
    assert reasons_to_reject(SETUP, GOOD) == []


@pytest.mark.parametrize(
    "changes, expected",
    [
        ({"status": "CREDIBLE_UNCONFIRMED"}, "credible_unconfirmed"),
        ({"sentiment": "negative"}, "news is negative"),
        ({"nqs": 69, "reaction": reaction(score=100)}, "news score"),
        ({"nqs": 90, "reaction": reaction(score=59)}, "market score"),
        ({"nqs": 72, "reaction": reaction(score=62)}, "combined"),
        ({"reaction": reaction(kind="negative")}, "reaction is negative"),
        ({"reaction": reaction(state="unknown")}, "extension is unknown"),
        ({"arrived_stale": True}, "already old"),
        ({"repeated": True}, "repeats"),
        ({"now": 121}, "expired"),
        ({"now": 346, "window_start": 300}, "too late in the day"),
        ({"market": Market("unknown", None)}, "market condition"),
        ({"market": Market("weak", -0.6), "reaction": reaction(vs_sector=-0.1)}, "stronger than Nifty"),
        ({"market": Market("weak", -0.6), "reaction": reaction(score=69)}, "weak market"),
        ({"market": Market("sharp_fall", -1.5), "reaction": reaction(score=79)}, "falling sharply"),
        ({"resistance": (102.0,)}, "resistance at 102.00"),
        ({"surveillance": None}, "unavailable"),
        ({"surveillance": "under surveillance: GSM"}, "GSM"),
        ({"traded_value_crore": 9.9}, "traded value"),
        ({"traded_value_crore": None}, "traded value"),
        ({"reference_current": False}, "out of date"),
        ({"quote": None}, "no current quote"),
        ({"quote_age": 61}, "no current quote"),
        ({"quote": replace(QUOTE, bid=100.8)}, "spread is too wide"),
        ({"quote": replace(QUOTE, bid=None)}, "spread is unknown"),
        ({"trade_age": 181}, "no recent trades"),
        ({"quote": replace(QUOTE, upper_circuit=102.0)}, "price band"),
        ({"quote": replace(QUOTE, price=101.3)}, "left the entry"),
        ({"quote": replace(QUOTE, price=100.1)}, "left the entry"),
    ],
)
def test_each_check_blocks(changes, expected):
    reasons = reasons_to_reject(SETUP, replace(GOOD, **changes))
    assert len(reasons) == 1 and expected in reasons[0]


def test_extended_stock_needs_a_new_setup_near_its_level():
    c = replace(GOOD, reaction=reaction(state="extended"))
    assert reasons_to_reject(SETUP, c) == []
    assert reasons_to_reject(replace(SETUP, name="immediate_momentum"), c) == ["price is extended"]
    assert reasons_to_reject(replace(SETUP, level=100.5), c) == ["entry is too far above the trigger level"]


def test_stop_width():
    assert "too close" in reasons_to_reject(replace(SETUP, stop=100.7), GOOD)[0]
    assert "too far" in reasons_to_reject(replace(SETUP, stop=99.0), GOOD)[0]


def test_strong_stock_may_signal_in_a_sharp_fall():
    assert reasons_to_reject(SETUP, replace(GOOD, market=Market("sharp_fall", -2.0))) == []


def test_market_condition():
    days = [Day(TODAY - timedelta(days=9 - i), 101, 100, 100) for i in range(9)]  # range of 1%
    at = lambda *closes: market_condition([bar(i, c) for i, c in enumerate(closes)], days).condition  # noqa: E731
    assert at(100, 100.2) == "normal"
    assert at(100, 99.4) == "weak"
    assert at(99.2, 99.4) == "normal"  # down, but above its average price
    assert at(100, 98.7) == "sharp_fall"
    assert at() == "unknown"


# Results: entry 100, stop 99, target 102, sent during minute 10


def follow(*bars, now=375):
    return settle([Candle(m, o, h, low, c, 1) for m, o, h, low, c in bars], 10, 100, 99, 102, now)


@pytest.mark.parametrize(
    "bars, status, exit_price",
    [
        ([(10, 100, 103, 98, 100), (11, 100.2, 100.2, 100.1, 100.1)], "unfilled", None),  # sending minute ignored
        ([(11, 100.1, 100.1, 99.9, 100), (12, 100, 102.5, 100, 102)], "target", 102),
        ([(11, 100.1, 100.1, 99.9, 100), (12, 100, 102.5, 98.5, 102)], "stopped", 99),  # both touched
        ([(11, 100.1, 100.1, 99.9, 100), (12, 98, 98.5, 97, 98)], "stopped", 98),  # opened below the stop
        ([(11, 100, 102.5, 99.9, 100), (360, 101, 101, 101, 101)], "closed", 101),  # target in entry candle ignored
        ([(11, 100.1, 100.4, 99.9, 100)], "unfilled", None),  # ran 0.25R first
        ([(21, 100, 100, 99.5, 100)], "unfilled", None),  # after expiry
        ([(20, 100, 100, 99.5, 100), (200, 101, 101, 101, 101)], "closed", 101),  # no trades after 15:15
    ],
)
def test_settlement(bars, status, exit_price):
    result = follow(*bars)
    assert (result.status, result.exit) == (status, exit_price)


def test_signal_waits_then_opens():
    assert follow(now=15).status == "waiting"
    assert follow((11, 100, 100, 99.9, 100), now=15).status == "open"


def test_costs_are_deducted():
    result = follow((11, 100, 100, 99.9, 100), (12, 100, 102, 100, 102))
    assert net_r(result, 1.0, 0.10) == pytest.approx(2 - 0.2)


def test_baseline_buys_the_next_close_with_target_from_its_own_fill():
    day = [Candle(10, 100, 101, 100, 101, 1), Candle(11, 101, 105.1, 101, 105, 1)]
    r = settle(day, 10, 100, 99, 102, 375, at_market=True)
    assert (r.fill, r.exit, r.status) == (101, 105, "target")


# Surveillance


def test_surveillance_file():
    head = ["Symbol", "Series", *MEASURES]
    rows = [[f"S{i}", "EQ", *["100"] * len(MEASURES)] for i in range(1600)]
    rows[1][2] = "1"
    rows[2][1] = "BE"
    found = parse("\n".join(",".join(r) for r in [head, *rows]))
    assert found["S0"] == "" and "GSM" in found["S1"] and "trade-to-trade" in found["S2"]
    with pytest.raises(ValueError):
        parse("<html>blocked</html>")


# Whole path, from an analysed event to a sent and settled signal


@pytest.fixture
def world(monkeypatch):
    stock = Stock("TITAN", "Titan Company Ltd", "Consumer Durables", "INE280A01028")
    store = Store(":memory:")
    from newstrade.analysis import SCHEMA

    store.db.executescript(SCHEMA)
    universe = Universe.__new__(Universe)
    universe.stocks = {"TITAN": stock}
    watcher = Watcher(store, universe)
    days = [Day(TODAY - timedelta(days=25 - i), 101, 99, 100, 1e7) for i in range(25)]
    monkeypatch.setattr(market, "daily", lambda key, before: days)
    sent = []
    messenger = alerts.Alerts.__new__(alerts.Alerts)
    messenger.send = sent.append
    now = datetime(2026, 12, 30, 9, 37, tzinfo=IST)
    monkeypatch.setattr(market, "quotes", lambda keys: {keys[0]: replace(QUOTE, price=101.3, bid=101.28, ask=101.32, last_trade_at=now)})
    since = datetime(2026, 12, 29, 15, 30, tzinfo=IST)
    t = trader.Trader(store, watcher, since, {"TITAN": ""}, messenger)

    def put(key, candles):
        with store.db:
            store.db.executemany(
                "INSERT OR REPLACE INTO candles VALUES (?,?,?,?,?,?,?,?)",
                [(key, str(TODAY), c.minute, c.open, c.high, c.low, c.close, c.volume) for c in candles],
            )

    base = [replace(c, low=100.85) if c.minute == 15 else c for c in RANGE]
    put(stock_key(stock), [*base, bar(21, 101.3, 200)])
    put(market.NIFTY, [bar(m, 100.0) for m in range(22)])
    published = "2026-12-29T20:00:00+05:30"
    row = {
        "event_id": 1, "symbol": "TITAN", "status": "CONFIRMED", "sentiment": "positive", "nqs": 80, "window_start": 0,
        "stale": False, "score": json.dumps({"parts": {"newness": 20}}), "summary": "Wins an order", "link": "https://x/1",
        "first_published_at": published, "first_seen_at": published,
    }  # fmt: skip
    # The clock used for sending must fall inside the replayed session.
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 30, 9, 37, 5, tzinfo=IST)

    monkeypatch.setattr(trader, "datetime", Clock)
    return t, row, sent, put, stock


AT = datetime(2026, 12, 30, 9, 37, 5, tzinfo=IST)  # minute 22


def test_signal_is_sent_once_logged_and_settled(world):
    t, row, sent, put, stock = world
    row_reaction = reaction(price=101.3)
    t.consider(row, row_reaction, AT)
    assert len(sent) == 1 and "SIGNAL: TITAN" in sent[0] and "Entry: 101.30" in sent[0]
    t.consider(row, row_reaction, AT)  # same candle
    t._checked.clear()
    t.consider(row, row_reaction, AT)  # same news again
    assert len(sent) == 1
    last = t.db.execute("SELECT accepted, reasons FROM decisions ORDER BY rowid DESC").fetchone()
    assert not last["accepted"] and "already given a signal" in last["reasons"]

    put(stock_key(stock), [Candle(23, 101.3, 101.35, 101.2, 101.3, 1), Candle(24, 101.3, 104, 101.3, 104, 1)])
    t.settle_day(TODAY, 375)
    kinds = {r["kind"]: r for r in t.db.execute("SELECT * FROM signals")}
    assert set(kinds) == {"signal", "baseline"}
    assert kinds["signal"]["status"] == "target" and 1.5 < kinds["signal"]["net_r"] < 2
    assert "1 of 100" in trader.results(t.store, t.run)
    assert "TITAN consolidation breakout: target" in trader.day_summary(t.store, TODAY)


def test_second_signal_only_after_the_first_expired(world):
    t, row, sent, *_ = world
    t.consider(row, reaction(price=101.3), AT)
    for status in ("unfilled", "unfilled"):
        t.db.execute("UPDATE signals SET status=?", (status,))
        t._checked.clear()
        t.consider(row, reaction(price=101.3), AT)
    assert len(sent) == 2


def test_unconfirmed_news_is_logged_but_not_sent(world):
    t, row, sent, *_ = world
    t.consider(row | {"status": "CREDIBLE_UNCONFIRMED"}, reaction(price=101.3), AT)
    assert sent == []
    assert t.db.execute("SELECT COUNT(*) FROM decisions WHERE NOT accepted").fetchone()[0] == 1
    assert t.db.execute("SELECT COUNT(*) FROM signals").fetchone()[0] == 0


# News window


def window(published, seen, items=(), amount=None):
    event = {"first_published_at": f"{published}:00+05:30", "first_seen_at": f"{seen}:00+05:30"}
    since = datetime(2026, 12, 29, 15, 30, tzinfo=IST)
    return trader.news_window(event, list(items), {"main_amount_quote": amount, "counterparty": None}, since, TODAY)


def report(seen, title, official):
    return {"first_seen_at": f"2026-12-30T{seen}:00+05:30", "official": official, "title": title, "body": ""}


def test_news_window():
    assert window("2026-12-29T20:00", "2026-12-29T20:05") == (0, False)
    assert window("2026-12-30T10:00", "2026-12-30T10:15") == (60, False)
    assert window("2026-12-30T10:00", "2026-12-30T12:30")[1] is True


def test_late_news_opens_a_full_window_the_next_morning():
    since = datetime(2026, 12, 29, 14, 50, tzinfo=IST)
    event = {k: "2026-12-29T15:16:00+05:30" for k in ("first_published_at", "first_seen_at")}
    facts = {"main_amount_quote": None, "counterparty": None}
    assert trader.news_window(event, [], facts, since, date(2026, 12, 30)) == (0, False)


def test_confirmation_restarts_the_window_only_with_a_new_fact():
    times = ("2026-12-30T10:00", "2026-12-30T10:15")
    vague, exact = report("10:15", "Titan wins order", 0), report("10:15", "Titan wins Rs 800 crore order", 0)
    filing = report("11:45", "Order received", 1)
    assert window(*times, [vague, filing], "Rs. 800 crore")[0] == 150
    assert window(*times, [exact, filing], "Rs. 800 crore")[0] == 60


# Alerts


def test_alerts_never_log_the_token(monkeypatch, caplog):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:SECRET")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "1")
    monkeypatch.setattr(alerts.time, "sleep", lambda s: None)

    def broken(url, **kwargs):
        raise alerts.requests.ConnectionError(f"failed for {url}")

    monkeypatch.setattr(alerts.requests, "post", broken)
    messenger = alerts.Alerts()
    messenger.send("hello")
    messenger.close()
    assert "ConnectionError" in caplog.text and "SECRET" not in caplog.text


def test_same_problem_is_reported_once():
    messenger = alerts.Alerts()
    sent = []
    messenger.send = sent.append
    messenger.problem("a", "x")
    messenger.problem("a", "x")
    messenger.problem("b", "y")
    assert len(sent) == 2


def test_our_own_duplicate_check_blocks_a_signal(world):
    """The LLM may call it new while our records show the same category and amount before."""
    t, row, sent, *_ = world
    t.consider(row | {"score": json.dumps({"parts": {"newness": 0}})}, reaction(price=101.3), AT)
    assert sent == []
    assert "repeats" in t.db.execute("SELECT reasons FROM decisions").fetchone()[0]


def test_overnight_filing_on_an_older_report_opens_the_window_only_with_a_new_fact():
    times = ("2026-12-28T11:00", "2026-12-28T11:05")
    old = report("", "Titan may win order", 0) | {"first_seen_at": "2026-12-28T11:05:00+05:30"}
    filing = report("", "Order received", 1) | {"first_seen_at": "2026-12-29T20:00:00+05:30"}
    assert window(*times, [old, filing], "Rs. 800 crore") == (0, False)
    assert window(*times, [old, filing])[1] is True


def test_unjoined_copy_of_the_same_news_cannot_signal_again(world):
    t, row, sent, *_ = world
    for i, when in ((1, "2026-12-29T20:00:00+05:30"), (2, "2026-12-29T20:08:00+05:30"), (3, "2026-12-29T21:30:00+05:30")):
        t.db.execute(
            "INSERT INTO events VALUES (?,'TITAN','','',?,'',?,?,1)", (i, when, when, when)
        )
    t.consider(row, reaction(price=101.3), AT)
    t.db.execute("UPDATE signals SET status='stopped'")
    copy = row | {"event_id": 2, "first_published_at": "2026-12-29T20:08:00+05:30"}
    assert "about the same time" in t._blocked_by_history(copy, TODAY)
    later = row | {"event_id": 3, "first_published_at": "2026-12-29T21:30:00+05:30"}
    assert t._blocked_by_history(later, TODAY) == ""


def test_reconnect_or_change_of_price_source_does_not_repeat_a_signal(world, monkeypatch):
    """The trigger candle is delivered by REST, then again and slightly revised by the WebSocket feed."""
    from newstrade.pricesource import PriceSource
    from newstrade.wscandles import Bar, Ohlc

    t, row, sent, _, stock = world
    key = stock_key(stock)
    monkeypatch.setattr(market, "last_minutes", lambda keys: {})
    feed = type("Feed", (), {"day": TODAY, "ok": True, "held": {}})()
    feed.healthy = lambda: feed.ok
    feed.bars = lambda k: feed.held.get(k, {})

    def bars(*candles):
        return {m: Bar(m, *c, 0, 0, 1, True, final=c, source="exchange") for m, c in candles}

    t.consider(row, reaction(price=101.3), AT)
    assert len(sent) == 1

    source, prices = PriceSource(feed), t.watcher.prices
    revised = (21, Ohlc(101.3, 101.36, 101.27, 101.31, 205.0))
    feed.held = {key: bars(revised)}
    for ok in (False, True, False, True):  # drops out and comes back
        feed.ok = ok
        with prices.db:
            prices.db.execute("DELETE FROM candles WHERE key=? AND minute=21", (key,))
        source.fill(prices, {key}, TODAY, 22)
        if ok:
            assert prices.session(key, TODAY)[-1].close == 101.31  # the feed's candle is really in use
            t.consider(row, reaction(price=101.31), AT)
    assert len(sent) == 1

    later = AT + timedelta(minutes=1)
    feed.held = {key: bars(revised, (22, Ohlc(101.31, 101.6, 101.3, 101.55, 400.0)))}
    source.fill(prices, {key}, TODAY, 23)
    t._checked.clear()  # as after a restart
    t.consider(row, reaction(price=101.55), later)
    assert len(sent) == 1
