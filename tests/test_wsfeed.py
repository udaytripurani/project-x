from __future__ import annotations

import json
import threading
from collections import Counter
from datetime import date, datetime, timedelta

import pytest
import requests
import websocket

from newstrade import market, monitor, pricesource, service, upstox_feed_pb2 as pb, wscompare, wsfeed
from newstrade.feeds import IST
from newstrade.market import Prices
from newstrade.pricesource import PriceSource
from newstrade.store import Store
from newstrade.universe import Stock, Universe
from newstrade.wscandles import GRACE_MS, Book, Ohlc, Tick
from newstrade.wsstore import FeedStore

DAY = date(2026, 12, 31)
OPEN = int(datetime(2026, 12, 31, 9, 15, tzinfo=IST).timestamp() * 1000)
A, B, INDEX = "NSE_EQ|A", "NSE_EQ|B", market.NIFTY


def ms(minute, second=0.0):
    return OPEN + int((minute * 60 + second) * 1000)


class Rig:
    """A book driven by hand: one trade a call, sent half a second after it happened."""

    def __init__(self):
        self.book, self.count = Book(OPEN, 375), Counter()

    def trade(self, minute, second, price, volume, size=1, finished=None, sent=None):
        t = Tick(price, ms(minute, second), size, volume)
        if finished:
            t = t._replace(minute_ms=ms(finished[0]), finished=Ohlc(*finished[1:]))
        self.book.update(t, sent or ms(minute, second) + 500, self.count)

    def ours(self, minute):
        return tuple(self.book.bars[minute].ours)


@pytest.fixture
def rig():
    r = Rig()
    r.trade(-1, 0, 99, 1000)  # connected before the open, with 1,000 traded in the pre-open auction
    return r


# Candles


def test_candle_boundaries_and_volume(rig):
    rig.trade(0, 0.0, 100, 1010)  # 9:15:00.000 belongs to the first candle
    rig.trade(0, 30, 102, 1030)
    rig.trade(0, 59.999, 101, 1040)  # sent in the next minute, dated in this one
    rig.trade(1, 0.0, 105, 1050)
    assert rig.ours(0) == (100, 102, 100, 101, 40)  # the auction's volume is not counted
    assert rig.ours(1) == (105, 105, 105, 105, 10)


def test_trades_outside_the_session_make_no_candle(rig):
    rig.trade(374, 59, 100, 1010)
    rig.trade(375, 0, 105, 1020)  # 15:30:00
    assert sorted(rig.book.bars) == [374]


def test_yesterdays_volume_is_not_used():
    r = Rig()
    r.trade(-24 * 60, 0, 90, 5_000_000, sent=ms(-15))
    r.trade(0, 1, 100, 70)
    assert r.ours(0) == (100, 100, 100, 100, 70)


def test_duplicates_change_nothing(rig):
    for _ in range(3):
        rig.trade(0, 5, 100, 1010)
    assert rig.ours(0) == (100, 100, 100, 100, 10) and rig.count["duplicates"] == 2
    assert rig.book.bars[0].ticks == 1


def test_repeat_whose_trade_time_steps_back_stays_out_of_the_minute_before(rig):
    rig.trade(0, 30, 100, 1010)
    rig.trade(1, 0, 105, 1020)
    rig.trade(0, 59, 105, 1020, sent=ms(1, 2))  # seen on MCX: the same trade, dated a second earlier
    assert rig.ours(0) == (100, 100, 100, 100, 10) and rig.count["duplicates"] == 1


def test_out_of_order_price_widens_the_candle_but_keeps_its_close_and_volume(rig):
    rig.trade(0, 10, 100, 1010)
    rig.trade(0, 40, 101, 1030)
    rig.trade(0, 20, 98, 1015, sent=ms(0, 41))
    rig.trade(0, 5, 97, 1005, sent=ms(0, 42))
    assert rig.ours(0) == (97, 101, 97, 101, 30) and rig.count["out_of_order"] == 2


def test_equal_time_with_more_volume_is_a_new_trade(rig):
    rig.trade(0, 10, 100, 1010)
    rig.trade(0, 10, 101, 1020)
    assert rig.ours(0) == (100, 101, 100, 101, 20)


def test_late_price_cannot_change_a_settled_candle(rig):
    rig.trade(0, 10, 100, 1010)
    rig.trade(1, 1, 101, 1020, finished=(0, 99, 103, 98, 100, 12))
    rig.trade(0, 50, 500, 1015, sent=ms(1, 5))
    rig.trade(1, 30, 102, 1025)
    assert rig.book.bars[0].final == Ohlc(99, 103, 98, 100, 12)
    assert rig.ours(0)[1] == 100 and rig.count["late"] == 1
    assert rig.ours(1) == (101, 102, 101, 102, 15)


def test_wrong_prices_are_rejected(rig):
    rig.trade(0, 10, 0, 1010)
    rig.trade(5, 0, 100, 1010, sent=ms(0, 10))  # dated in the future
    assert not rig.book.bars and rig.count["rejected"] == 2


def test_falling_day_volume_is_ignored(rig):
    rig.trade(0, 10, 100, 1050)
    rig.trade(0, 20, 101, 900)
    rig.trade(0, 30, 102, 1060)
    assert rig.ours(0) == (100, 102, 100, 102, 60) and rig.count["volume_fell"] == 1


def test_unfinished_exchange_candle_is_not_taken(rig):
    rig.trade(0, 10, 100, 1010, finished=(0, 1, 1, 1, 1, 1))
    assert rig.book.bars[0].final is None


def test_ready_and_settled_times(rig):
    rig.trade(0, 10, 100, 1010)
    rig.book.close(0)
    rig.trade(1, 7, 101, 1020, finished=(0, 100, 100, 100, 100, 10))
    bar = rig.book.bars[0]
    assert bar.ready_ms == GRACE_MS and bar.settled_ms == 7500 and bar.source == "exchange"


def test_minute_without_trades_is_flat_until_a_late_trade_shows_up(rig):
    rig.trade(0, 10, 100, 1010)
    rig.trade(2, 0.2, 103, 1030)  # already here when minute 1 is closed
    rig.book.close(1)
    assert rig.ours(1) == (100, 100, 100, 100, 0) and rig.book.bars[1].source == "flat"
    rig.trade(1, 59, 102, 1020, sent=ms(2, 3))
    assert rig.ours(1)[:4] == (102, 102, 102, 102) and rig.book.bars[1].source == "ticks"


def test_index_has_no_volume():
    r = Rig()
    r.trade(-1, 0, 25000, None)
    r.trade(0, 1, 25010, None)
    r.trade(0, 2, 25005, None)
    assert r.ours(0) == (25010, 25010, 25005, 25005, 0) and not r.count["merged"]


# Breaks in the connection


def test_first_partial_minute_is_incomplete():
    r = Rig()
    r.trade(10, 20, 100, 5000)
    r.trade(10, 40, 101, 5010)
    r.trade(11, 1, 102, 5020)
    r.book.close(10)
    r.book.close(11)
    assert not r.book.bars[10].whole and r.book.bars[10].ready_ms is None
    assert r.book.bars[11].whole and r.ours(11) == (102, 102, 102, 102, 10)


def test_volume_across_a_break_in_one_minute(rig):
    rig.trade(0, 10, 100, 1010)
    rig.book.lost()
    rig.trade(0, 40, 104, 1050)
    assert rig.ours(0) == (100, 104, 100, 104, 50)  # the volume is still right
    assert not rig.book.bars[0].whole  # but a high or low may have been missed


def test_volume_across_a_break_over_several_minutes(rig):
    rig.trade(0, 10, 100, 1010)
    rig.book.lost()
    rig.trade(3, 20, 104, 9000)
    rig.trade(3, 30, 105, 9010)
    rig.trade(4, 1, 106, 9030)
    assert rig.ours(3)[4] == 10 and not rig.book.bars[3].whole  # the 7,990 traded unseen are not put here
    assert rig.ours(4)[4] == 20 and rig.book.bars[4].whole
    for m in (1, 2):
        rig.book.close(m)
        assert m not in rig.book.bars  # not mistaken for minutes without trades


def test_exchange_candle_completes_the_minute_of_the_break(rig):
    rig.trade(0, 10, 100, 1010)
    rig.book.lost()
    rig.trade(0, 50, 104, 1050)
    rig.trade(1, 1, 104, 1060, finished=(0, 100, 109, 95, 104, 50))
    assert rig.book.bars[0].final == Ohlc(100, 109, 95, 104, 50) and rig.book.bars[0].ready_ms == 1500


def test_rest_fills_a_hole_but_never_replaces_the_exchange(rig):
    rest = Ohlc(1, 2, 1, 2, 5)
    rig.book.lost()
    rig.trade(2, 1, 100, 1100, finished=(1, 100, 101, 99, 100, 20))
    rig.book.settle(1, rest, ms(2, 25), "rest", rig.count)
    rig.book.settle(0, rest, ms(2, 25), "rest", rig.count)
    assert rig.book.bars[1].final.high == 101 and rig.book.bars[0].final == rest


def test_memory_stays_small(rig):
    for m in range(300):
        rig.trade(m, 1, 100 + m % 3, 2000 + m, finished=(m - 1, 1, 1, 1, 1, 1) if m else None)
        rig.book.take_changes(m)
    assert len(rig.book.bars) < 16


# The connection, with a fake socket


def message(prices, sent, snapshot=False):
    """prices: {key: (price, traded_ms, day_volume or None)}"""
    m = pb.FeedResponse(type=pb.initial_feed if snapshot else pb.live_feed, currentTs=sent)
    for key, (price, traded, volume) in prices.items():
        full = m.feeds[key].fullFeed
        part = full.indexFF if volume is None else full.marketFF
        part.ltpc.ltp, part.ltpc.ltt, part.ltpc.ltq = price, traded, 1
        if volume is not None:
            part.vtt = volume
            part.marketLevel.bidAskQuote.add(bidP=price - 0.1, askP=price + 0.1)
    return m.SerializeToString()


class Clock:
    def __init__(self, at):
        self.at = at / 1000

    def __call__(self):
        return self.at

    def ms(self):
        return int(self.at * 1000)


class Socket:
    """Plays a script: bytes are messages, an exception breaks the line, a number lets time pass."""

    def __init__(self, clock, script):
        self.clock, self.script, self.sent, self.closed = clock, list(script), [], False

    def send_binary(self, data):
        self.sent.append(json.loads(data))

    def recv_data(self, control_frame):
        step = self.script.pop(0) if self.script else ConnectionResetError("line cut")
        if callable(step):
            step = step()
        if isinstance(step, Exception):
            raise step
        if isinstance(step, (int, float)):
            self.clock.at += step
            raise websocket.WebSocketTimeoutException
        if step == "ping":
            return websocket.ABNF.OPCODE_PING, b""
        return websocket.ABNF.OPCODE_BINARY, step

    def close(self, timeout):
        self.closed = True


def feed_with(tmp_path, clock, keys, minutes=375):
    feed = wsfeed.Feed(tmp_path / "feed.sqlite", threading.Event(), minutes, clock=clock)
    feed.day, feed._keys, feed.open_ms = DAY, keys, OPEN
    feed.books = {k: Book(OPEN, minutes) for k in keys}
    return feed


def test_every_instrument_gets_its_own_prices(tmp_path):
    clock = Clock(ms(0, 5))
    feed = feed_with(tmp_path, clock, [A, B, INDEX])
    now = clock.ms()
    s = Socket(clock, [message({B: (200, now, 20), A: (100, now, 10), INDEX: (25000, now, None)}, now, True)])
    feed._connect = lambda: s
    with pytest.raises(ConnectionResetError):
        feed._follow([A, B, INDEX])
    assert {k: b.last.price for k, b in feed.books.items()} == {A: 100, B: 200, INDEX: 25000}
    assert s.sent[0]["data"] == {"mode": "full", "instrumentKeys": [A, B, INDEX]} and s.closed


def test_reconnects_subscribes_again_and_keeps_candles_right(tmp_path, monkeypatch):
    clock, sockets = Clock(ms(-1)), []
    feed = wsfeed.Feed(tmp_path / "feed.sqlite", threading.Event(), 5, clock=clock)
    feed.day, feed._keys = DAY, [A, B]
    monkeypatch.setattr(feed.stop, "wait", lambda s: setattr(clock, "at", clock.at + s))
    monkeypatch.setattr(market, "last_minutes", lambda keys: {})

    def at(minute, second, price, volume, snapshot=False):
        def send():
            clock.at = ms(minute, second) / 1000
            return message({k: (price, clock.ms(), volume) for k in (A, B)}, clock.ms(), snapshot)

        return send

    scripts = [
        [at(-1, 5, 99, 1000, True), at(0, 1, 100, 1010), at(0, 30, 101, 1020)],  # then the line is cut
        [ConnectionRefusedError()],
        [at(0, 40, 103, 1040, True), at(1, 5, 104, 1050), at(1, 50, 102, 1060), at(2, 1, 101, 1070), 600],
    ]

    def connect():
        sockets.append(Socket(clock, scripts[len(sockets)]))
        return sockets[-1]

    feed._connect = connect
    feed.run_day()
    assert len(sockets) == 3 and all(s.closed for s in sockets)
    assert all(s.sent[0]["method"] == "sub" and s.sent[0]["data"]["instrumentKeys"] == [A, B] for s in sockets)
    store = FeedStore(tmp_path / "feed.sqlite")
    rows = store.candles(A, DAY)
    assert (rows[0]["volume"], rows[0]["whole"]) == (40, 0)
    assert [rows[1][n] for n in ("open", "high", "low", "close", "volume", "whole")] == [104, 104, 102, 102, 20, 1]
    kinds = [r["kind"] for r in store.db.execute("SELECT kind FROM feed_events")]
    assert kinds == ["connected", "lost", "failed", "connected"]
    store.close()


@pytest.mark.parametrize(
    "script, reason",
    [
        ([5, 5, 6], "nothing received"),
        (["ping", 10, "ping", 10, "ping", 11, "ping"], "no prices"),
    ],
)
def test_dead_and_stalled_connections_are_dropped(tmp_path, script, reason):
    clock = Clock(ms(3))
    feed = feed_with(tmp_path, clock, [A])
    feed._connect = lambda: Socket(clock, script)
    with pytest.raises(wsfeed.Stalled, match=reason):
        feed._follow([A])


def test_quiet_night_is_not_a_stall(tmp_path):
    clock = Clock(ms(-10))
    feed = feed_with(tmp_path, clock, [A])
    feed._connect = lambda: Socket(clock, ["ping", 10, "ping", 10, "ping", 10, "ping", 10, "ping"])
    with pytest.raises(ConnectionResetError):  # the end of the script, not a stall
        feed._follow([A])


def test_instruments_without_a_price_are_subscribed_again(tmp_path):
    clock = Clock(ms(0, 5))
    feed = feed_with(tmp_path, clock, [A, B])
    now = clock.ms()
    first = message({A: (100, now, 10), B: (0, 0, 0)}, now, True)  # an unknown key is sent with no price
    s = Socket(clock, [first, "ping", 6, "ping", 6, lambda: message({B: (200, now, 5)}, now, True)])
    feed._connect = lambda: s
    with pytest.raises(ConnectionResetError):
        feed._follow([A, B])
    assert [(x["method"], x["data"]["instrumentKeys"]) for x in s.sent[1:]] == [("unsub", [B]), ("sub", [B])]
    assert feed._priced == {A, B}


def test_one_bad_message_is_skipped(tmp_path):
    clock = Clock(ms(0, 5))
    feed = feed_with(tmp_path, clock, [A])
    feed._message(b"\xff\xff\xff", clock.at)
    feed._message(message({A: (100, clock.ms(), 10)}, clock.ms()), clock.at)
    assert feed._count["unreadable"] == 1 and feed.books[A].last.price == 100


def test_socket_address_is_never_logged(tmp_path, monkeypatch, caplog):
    feed = wsfeed.Feed(tmp_path / "feed.sqlite", threading.Event(), 5, clock=(clock := Clock(ms(4, 50))))
    feed.day, feed._keys = DAY, [A]
    monkeypatch.setattr(feed.stop, "wait", lambda s: setattr(clock, "at", clock.at + s + 60))
    monkeypatch.setattr(market, "last_minutes", lambda keys: {})

    def refused():
        raise OSError("wss://example/?code=SECRET")

    feed._connect = refused
    feed.run_day()
    store = FeedStore(tmp_path / "feed.sqlite")
    events = [tuple(r) for r in store.db.execute("SELECT * FROM feed_events")]
    store.close()
    assert events and "SECRET" not in caplog.text + str(events)


def test_restart_does_not_replace_a_better_candle(tmp_path, rig):
    store = FeedStore(tmp_path / "f.sqlite")
    rig.trade(0, 10, 100, 1010)
    rig.trade(1, 1, 101, 1020, finished=(0, 99, 103, 98, 100, 12))
    store.save(DAY, {A: rig.book.take_changes(1)})
    again = Rig()
    again.trade(0, 10, 100, 1010, sent=ms(3))  # its last trade, in the snapshot after a restart
    store.save(DAY, {A: again.book.take_changes(3)})
    assert store.candles(A, DAY)[0]["source"] == "exchange"
    store.close()


# The production path


class FakeFeed:
    def __init__(self):
        self.ok, self.day, self.held = True, DAY, {}

    def healthy(self):
        return self.ok

    def bars(self, key):
        return self.held.get(key, {})

    def quote(self, key):
        return None


def bars(*candles, settled=True):
    """Bars for successive minutes from 0."""
    r = Rig()
    r.trade(-1, 0, 1, 0)
    for m, c in enumerate(candles):
        r.trade(m, 1, c.close, 0)
        if settled:
            r.book.settle(m, c, ms(m + 1, 1), "exchange", r.count)
    return dict(r.book.bars)


C = [Ohlc(100 + m, 101 + m, 99 + m, 100.5 + m, 10 * m + 10) for m in range(6)]


@pytest.fixture
def production(monkeypatch):
    # Neither key is due for its regular check against REST in the minutes tested.
    monkeypatch.setattr(pricesource.zlib, "crc32", lambda data: 14)
    store, feed, calls = Store(":memory:"), FakeFeed(), []
    rest = {}

    def last_minutes(keys):
        calls.append(sorted(keys))
        if isinstance(rest.get("error"), Exception):
            raise rest["error"]
        return {k: rest.get(k, {}) for k in keys}

    monkeypatch.setattr(market, "last_minutes", last_minutes)
    yield PriceSource(feed), Prices(store.db), feed, rest, calls
    store.close()


def stored(prices, key):
    return [Ohlc(c.open, c.high, c.low, c.close, c.volume) for c in prices.session(key, DAY)]


def test_websocket_candles_need_no_rest(production):
    source, prices, feed, _, calls = production
    feed.held = {A: bars(*C[:3])}
    assert source.fill(prices, {A}, DAY, 3) == set() and not calls
    assert stored(prices, A) == C[:3]


def test_one_rest_call_covers_candles_the_exchange_has_not_sent(production):
    source, prices, feed, rest, calls = production
    feed.held = {A: bars(*C[:3], settled=False), B: bars(*C[:2])}
    rest[A] = {ms(2): C[2]}
    assert source.fill(prices, {A, B}, DAY, 3) == set() and calls == [[A, B]]
    assert stored(prices, A)[2] == C[2]
    assert stored(prices, B)[2] == Ohlc(*[C[1].close] * 4, 0)  # no trades
    feed.held[A] = bars(*C[:4])  # the settled ones replace our own two
    source.fill(prices, {A}, DAY, 4)
    assert stored(prices, A) == C[:4]


def test_falls_back_to_rest_and_returns_to_the_websocket(production):
    source, prices, feed, rest, _ = production
    feed.held = {A: bars(*C[:2])}
    source.fill(prices, {A}, DAY, 2)
    feed.ok = False
    rest[A] = {ms(2): C[2]}
    assert source.fill(prices, {A}, DAY, 3) == set()
    feed.ok, feed.held = True, {A: bars(*C[:4])}
    assert source.fill(prices, {A}, DAY, 4) == set()
    assert stored(prices, A) == C[:4]


def test_when_both_fail_the_whole_day_is_loaded(production):
    source, prices, feed, rest, _ = production
    feed.ok, rest["error"] = False, requests.ConnectionError()
    assert source.fill(prices, {A, B}, DAY, 3) == {A, B}
    feed.ok, feed.bars = True, lambda key: 1 / 0
    assert source.fill(prices, {A, B}, DAY, 3) == {A, B}


def test_first_use_asks_for_the_earlier_minutes(production):
    source, prices, feed, rest, _ = production
    rest[A] = {ms(5): C[5]}
    assert source.fill(prices, {A}, DAY, 6) == {A} and stored(prices, A) == [C[5]]


UNIVERSE = Universe([Stock("A", "Alpha Works Limited", "Realty", "A")])


@pytest.fixture
def watched(monkeypatch):
    store = Store(":memory:")
    watcher = monitor.Watcher(store, UNIVERSE)
    monkeypatch.setattr(watcher, "days", lambda key, today: [])
    monkeypatch.setattr(watcher, "history", lambda key, today: {})
    loads = []
    monkeypatch.setattr(watcher.prices, "load_today", lambda key, **_: loads.append(key))
    yield watcher, loads
    store.close()


def measure_with(watcher, incomplete):
    source = type("Source", (), {"fill": lambda self, prices, keys, today, minute: incomplete})()
    monitor._measure_all(watcher, [{"symbol": "A"}], datetime(2026, 12, 31, 9, 18, 3, tzinfo=IST), None, None, source)


def test_whole_day_is_loaded_only_for_incomplete_instruments(watched):
    watcher, loads = watched
    measure_with(watcher, set())
    assert loads == []
    measure_with(watcher, {market.NIFTY})
    assert loads == [market.NIFTY]


def test_cached_rest_candles_do_not_replace_the_newest(monkeypatch):
    store = Store(":memory:")
    prices = Prices(store.db)
    old = [[f"2026-12-31T09:{15 + m}:00+05:30", 1, 1, 1, 1, 1] for m in range(4)]
    monkeypatch.setattr(market, "_candles", lambda path: old)
    with store.db:
        store.db.executemany(
            "INSERT INTO candles VALUES (?,?,?,?,?,?,?,?)", [(A, str(DAY), m, *C[m]) for m in (0, 2)]
        )
    prices.load_today(A, keep_from=2)
    one = Ohlc(1, 1, 1, 1, 1)
    assert stored(prices, A) == [one, one, C[2], one]  # held and new enough: kept; missing: filled
    prices.load_today(A)
    assert stored(prices, A) == [one] * 4
    store.close()


def test_signals_read_the_feed_and_rest_if_it_will_not_start(production):
    _, prices, _, rest, calls = production
    feed = type("F", (), {"watch": lambda self, keys, day: None})()
    assert service.start_feed(feed, UNIVERSE, DAY).feed is feed
    broken = type("F", (), {"watch": lambda self, keys, day: 1 / 0})()
    source = service.start_feed(broken, UNIVERSE, DAY)
    rest[A] = {ms(0): C[0]}
    assert not source.connected() and source.fill(prices, {A}, DAY, 1) == set()
    assert stored(prices, A) == [C[0]] and calls == [[A]]


# The comparison


def test_check_counts_matches_and_misses(tmp_path):
    r = Rig()
    r.trade(-1, 0, 1, 0)
    for m in (0, 1, 3):
        r.trade(m, 1, C[m].close, 5)
        r.book.close(m)
    r.book.settle(0, C[0], ms(1, 1), "exchange", r.count)
    r.book.settle(1, C[1], ms(2, 9), "exchange", r.count)  # right, but too late for the engine
    r.book.settle(3, C[3]._replace(high=999), ms(4, 1), "exchange", r.count)
    store = FeedStore(tmp_path / "f.sqlite")
    store.save(DAY, {A: r.book.take_changes(5)})
    result, differ = wscompare.check(store.candles(A, DAY), dict(enumerate(C[:4])), False)
    store.close()
    n = result["counts"]
    assert (n["traded"], n["missing"], n["final_compared"], n["final_all"]) == (4, 1, 3, 2)
    assert (n["ready_compared"], n["ready_all"], n["ready_close"]) == (3, 1, 3)
    assert list(differ) == [3]


def test_comparison_runs_once_after_the_close_and_reports(tmp_path, monkeypatch):
    store = FeedStore(tmp_path / "f.sqlite")
    store.begin(DAY, 375, [A, B])
    store.save(DAY, {k: list(bars(*C).values()) for k in (A, B)})
    monkeypatch.setattr(wscompare, "rest_candles", lambda key, day, minutes: dict(enumerate(C)))
    wscompare._next_try.clear()
    at = lambda h, m: datetime(2026, 12, 31, h, m, tzinfo=IST)  # noqa: E731
    assert wscompare.due(store, at(15, 44)) == [] and wscompare.due(store, at(15, 45)) == [DAY]
    assert wscompare.compare(store, DAY, threading.Event(), gap=0) == 2
    assert wscompare.due(store, at(16, 0)) == [] and wscompare.due(store, at(16, 0) + timedelta(days=1)) == []
    text = wscompare.report(store)
    store.close()
    assert "2 instruments, 12 traded minutes" in text and "100.00%" in text
    assert "FAIL  full session" in text and "Not all passed" in text


def test_check_covers_what_signals_read(tmp_path):
    r = Rig()
    r.trade(-1, 0, 1, 0)
    r.trade(0, 1, 1, 5)
    r.book.settle(0, C[0], ms(1, 1), "exchange", r.count)  # in time, so REST's wrong candle is not used
    store = FeedStore(tmp_path / "f.sqlite")
    store.save(DAY, {A: r.book.take_changes(5)})
    store.save_quick(DAY, 0, {A: C[0]._replace(close=999)})
    store.save_quick(DAY, 1, {A: C[1]})
    store.save_quick(DAY, 2, {A: None})  # REST did not have a minute that traded
    result, _ = wscompare.check(store.candles(A, DAY), dict(enumerate(C[:4])), False, quick=store.quick(A, DAY))
    store.close()
    n = result["counts"]
    assert (n["used_compared"], n["used_all"], n["quick_all"]) == (3, 2, 1)


def test_quick_rest_candles_are_one_request(tmp_path, monkeypatch):
    asked = []
    monkeypatch.setattr(market, "last_minutes", lambda keys: asked.append(keys) or {A: {ms(4): C[0], ms(5): C[1]}})
    store = FeedStore(tmp_path / "f.sqlite")
    feed = feed_with(tmp_path, Clock(ms(5, 3)), [A, INDEX])
    feed._read_quick(store, 4, [*(f"NSE_EQ|X{i}" for i in range(520)), A, INDEX][-502:])
    assert len(asked) == 1 and len(asked[0]) == 500 and asked[0][0] == INDEX
    feed._read_quick(store, 4, [A, INDEX])
    assert store.quick(A, DAY) == {4: C[0]} and store.quick(INDEX, DAY) == {4: None}
    store.close()
