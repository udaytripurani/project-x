from __future__ import annotations

from datetime import date, datetime, timedelta

import pytest

from newstrade import market, monitor
from newstrade.feeds import IST
from newstrade.market import SESSION_MINUTES, Candle, Day, Prices, Quote, minute_of
from newstrade.reaction import Normal, Reference, average_range, closes_by_minute, measure, relative_volume
from newstrade.store import Store
from newstrade.universe import Stock, Universe

TODAY = date(2026, 12, 28)


def session(path, volume=100.0):
    """Candles from a function of the minute giving the closing price."""
    out, last = [], path(0)
    for m in range(SESSION_MINUTES):
        close = path(m)
        out.append(Candle(m, last, max(last, close) + 0.1, min(last, close) - 0.1, close, volume))
        last = close
    return out


def calm(day):
    """Sessions that drift about 1% either way around 100."""
    return session(lambda m: 100 + (1 if day % 2 else -1) * (m % 100) / 100)


HISTORY = {TODAY - timedelta(days=60 - i): calm(i) for i in range(40)}
NORMAL = Normal.build([HISTORY])
OVERNIGHT = Reference(0, 100.0, True)


def react(path, now, ref=OVERNIGHT, volume=100.0, nifty=0.0, sector=0.0):
    return measure(session(path, volume), now, ref, 1.2, NORMAL, HISTORY, nifty, sector)


def test_later_candles_cannot_change_an_earlier_result():
    crash_later = lambda m: 100.5 if m < 60 else 50.0  # noqa: E731
    assert react(crash_later, 60) == react(lambda m: 100.5, 60)


def test_calm_day_is_fresh_and_scores_low():
    r = react(lambda m: 100 + (m % 10) / 100, 60)
    assert r.state == "fresh" and r.kind == "absorption" and r.score < 40


def test_steady_buying_on_volume_scores_high():
    r = react(lambda m: 100 + m / 30, 60, volume=400)
    assert r.kind == "strong_buying" and r.score >= 80
    assert r.relative_volume == pytest.approx(4)


def test_big_gap_is_extended_then_exhausted_when_it_fades():
    assert react(lambda m: 107 + m / 100, 20).state == "extended"
    assert react(lambda m: 107 - m / 50, 60).state == "exhausted"


def test_brief_spike_does_not_mark_the_rest_of_the_day():
    spike = lambda m: 100.9 if 20 <= m < 23 else 100 - m / 1000  # noqa: E731
    assert react(spike, 200).state != "exhausted"


def test_falling_price_is_negative():
    r = react(lambda m: 100 - m / 60, 60, volume=400)
    assert r.kind == "negative" and r.parts["return"] == 0


def test_quiet_start_then_buying_is_delayed_momentum():
    r = react(lambda m: 100.0 if m < 40 else 100 + (m - 40) / 20, 60, volume=300)
    assert r.kind == "delayed_momentum"


def test_strength_needs_the_stock_to_beat_the_indices():
    rise = lambda m: 100 + m / 60  # noqa: E731
    assert react(rise, 60).parts["strength"] == 20
    assert react(rise, 60, nifty=2.0, sector=2.0).parts["strength"] == 0


def test_move_before_live_news_is_not_counted():
    rise_then_flat = lambda m: 100 + min(m, 60) / 30  # noqa: E731
    r = react(rise_then_flat, 90, ref=Reference(61, 102.0, False))
    assert r.move_pct == pytest.approx(0) and r.parts["return"] == 0


def test_no_candles_gives_no_result():
    assert react(lambda m: 100, 0) is None


def test_unknown_state_without_history():
    r = measure(session(lambda m: 107), 30, OVERNIGHT, 1.2, Normal(), {}, 0.0, 0.0)
    assert r.state == "unknown" and r.relative_volume is None and len(r.flags) == 2


def test_relative_volume_uses_the_same_minutes():
    history = {TODAY - timedelta(days=i): [Candle(m, 1, 1, 1, 1, 100 if m < 10 else 10) for m in range(20)] for i in range(1, 7)}
    today = [Candle(m, 1, 1, 1, 1, 20) for m in range(20)]
    assert relative_volume(today, history, 10, 20) == pytest.approx(2)


def test_minutes_without_trades_carry_the_last_price():
    assert closes_by_minute([Candle(1, 5, 5, 5, 5, 1)], 4) == [None, 5, 5, 5]


def test_average_range_needs_a_few_days():
    days = [Day(TODAY + timedelta(days=i), 102, 100, 100) for i in range(7)]
    assert average_range(days) == pytest.approx(2) and average_range(days[:4]) is None


# Prices and references

OLECTRA = Stock("OLECTRA", "Olectra Greentech Ltd.", "Automobile and Auto Components", "I1")
KEY = "NSE_EQ|I1"


@pytest.fixture
def watcher(monkeypatch):
    store = Store(":memory:")
    days = [Day(date(2026, 12, d), 102, 98, price) for d, price in ((22, 97.0), (23, 98.0), (24, 99.0))]
    monkeypatch.setattr(market, "daily", lambda key, before: [d for d in days if d.day < before])
    w = monitor.Watcher(store, Universe([OLECTRA]))
    rows = [[f"2026-12-28T{9 + (15 + m) // 60:02}:{(15 + m) % 60:02}:00+05:30", 100, 101, 99, 100 + m, 10, 0] for m in range(30)]
    w.prices._store(KEY, rows)
    yield w
    store.close()


def at(day, hour, minute):
    return datetime(2026, 12, day, hour, minute, tzinfo=IST)


@pytest.mark.parametrize(
    "published, minute, price, overnight, sessions_ago",
    [
        (at(26, 17, 0), 0, 99.0, True, 1),  # weekend
        (at(28, 8, 0), 0, 99.0, True, 1),  # this morning
        (at(24, 16, 0), 0, 99.0, True, 1),  # after the last close
        (at(24, 11, 0), 0, 98.0, True, 2),  # during the last session: reacted to already
        (at(28, 9, 25), 10, 109.0, False, 1),  # live: last finished candle before the news
        (at(28, 9, 15), 0, 99.0, False, 1),
    ],
)
def test_reference_price(watcher, published, minute, price, overnight, sessions_ago):
    assert watcher.reference("OLECTRA", published, TODAY) == Reference(minute, price, overnight, sessions_ago)


def test_late_news_is_measured_from_just_before_it(watcher, monkeypatch):
    monkeypatch.setattr(market, "_candles", lambda path: [])
    for key, start in ((KEY, 100.0), (market.NIFTY, 1000.0)):
        rows = [[f"2026-12-24T15:{m:02}:00+05:30", 1, 1, 1, start + m, 10, 0] for m in range(30)]
        watcher.prices._store(key, rows)
    ref = watcher.reference("OLECTRA", at(24, 15, 16), TODAY)
    assert ref == Reference(0, 115.0, True, 1, late_minute=361)
    assert watcher._price_before(market.NIFTY, date(2026, 12, 24), ref.late_minute, TODAY) == 1015.0
    # Without that day's candles, fall back to the close before the news.
    watcher.db.execute("DELETE FROM candles WHERE day='2026-12-24'")
    assert watcher.reference("OLECTRA", at(24, 15, 16), TODAY).price == 98.0


def test_session_hides_unfinished_candles(watcher):
    now = at(28, 9, 25)
    candles = watcher.prices.session(KEY, TODAY, minute_of(now))
    assert candles[-1].minute == 9  # the 9:24 candle; the 9:25 one is still forming


def test_nothing_is_measured_before_the_open_or_before_the_news(watcher):
    assert watcher.measure("OLECTRA", at(26, 17, 0), at(28, 9, 10)) is None
    assert watcher.measure("OLECTRA", at(28, 9, 40), at(28, 9, 30)) is None


def test_candles_outside_the_session_are_dropped(watcher):
    watcher.prices._store("K", [["2026-12-28T09:07:00+05:30", 1, 1, 1, 1, 1, 0], ["2026-12-28T15:31:00+05:30", 1, 1, 1, 1, 1, 0]])
    assert watcher.prices.session("K", TODAY) == []


def test_history_is_loaded_once_and_retries_a_late_day(monkeypatch):
    store, calls = Store(":memory:"), []

    def fake(path):
        calls.append(path)
        return [["2026-12-24T09:15:00+05:30", 1, 1, 1, 1, 1, 0]]

    monkeypatch.setattr(market, "_candles", fake)
    prices = Prices(store.db)
    prices.load_history("K", TODAY)
    first = len(calls)
    prices.load_history("K", TODAY)  # 25 to 27 December are still missing
    assert first == 4 and len(calls) == 5 and "2026-12-25" in calls[-1]


def test_spread():
    q = lambda bid, ask: Quote(100, bid, ask, 0, None, None, None, None).spread_pct  # noqa: E731
    assert q(99.95, 100.05) == pytest.approx(0.1)
    assert q(None, 100) is None and q(101, 100) is None


def test_every_sector_has_an_index():
    assert market.sector_key(OLECTRA) == "NSE_INDEX|Nifty Auto"
    assert market.sector_key(Stock("X", "X", "Diversified", "I")) == "NSE_INDEX|Nifty 500"
