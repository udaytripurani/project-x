from __future__ import annotations

import json
import sqlite3
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pytest
from newstrade.analysis import Analyser
from newstrade.feeds import IST
from newstrade.market import Candle
from newstrade.monitor import Watcher
from newstrade.store import Store
from newstrade.trader import SCHEMA as TRADER_SCHEMA
from newstrade.universe import Stock, Universe

from nightreview import __main__ as cli
from nightreview import prices, report, review
from nightreview.prices import Move

DAY, BEFORE = date(2026, 12, 30), date(2026, 12, 29)
STOCK = Stock("AAA", "Aaa Ltd.", "Power", "I1")
UNIVERSE = Universe([STOCK])


@pytest.fixture
def news(tmp_path):
    """A database with newstrade's own tables, opened the way the review opens it."""
    store = Store(tmp_path / "n.sqlite")
    Analyser(store, UNIVERSE)
    Watcher.create_tables(store)
    store.db.executescript(TRADER_SCHEMA)
    yield store.db, review.open_news(tmp_path / "n.sqlite")
    store.close()


@pytest.fixture
def db():
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.executescript(review.SCHEMA)
    return db


def candles(dip_at=65, dip=99.0, rise_at=100, rise=105.0):
    """Flat at 100, one dip, then a rise that stays."""
    out = []
    for m in range(375):
        price = rise if m >= rise_at else 100.0
        out.append(Candle(m, price, price, dip if m == dip_at else price, price, 10))
    return out


def decide(db, reasons=("news score 65 is below 70",), stop=99.5, at="2026-12-30T10:15:03+05:30"):
    with db:
        db.execute(
            "INSERT INTO decisions VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (at, "run", 1, "AAA", "vwap_reclaim", 100.0, stop, 65, 80, "fresh", not reasons, json.dumps(reasons)),
        )


def event(db, id=1, published="2026-12-30T09:00:00+05:30", analysed="2026-12-30T09:05:00+05:30", nqs=80, **changes):
    a = {"status": "CONFIRMED", "sentiment": "positive", "category": "order_win", "about": 1} | changes
    with db:
        db.execute("INSERT INTO events VALUES (?,?,?,?,?,?,?,?,1)", (id, "AAA", "x", "order", published, "s", published, published))
        db.execute("INSERT INTO items VALUES (?,?,?,1,1,'t','b','l','',?,?,0)", (f"i{id}", "s", "NSE", published, published))
        db.execute("INSERT INTO event_items VALUES (?,?)", (id, f"i{id}"))
        if analysed:
            db.execute(
                "INSERT INTO analysis_versions (saved_at, prompt_version, event_id, input_hash, status, sentiment, category,"
                " about_company, summary, nqs, facts, score, flags) VALUES (?,'4',?,'',?,?,?,?,'won an order',?,'{}','{}','[]')",
                (analysed, id, a["status"], a["sentiment"], a["category"], a["about"], nqs),
            )


def test_rejected_entry_is_followed_with_both_stops(news):
    write, read = news
    decide(write)
    with write:
        write.execute("INSERT INTO quotes VALUES ('AAA','2026-12-30T10:14:55+05:30',100,0,0.06,1,100)")
        write.execute("INSERT INTO quotes VALUES ('AAA','2026-12-30T10:16:00+05:30',100,0,0.50,1,100)")
    (row,) = review.entries(read, UNIVERSE, DAY, lambda key: candles())
    assert (row["status"], row["wide_status"]) == ("stopped", "target")
    assert row["spread_pct"] == 0.06  # not the later one
    assert row["net_pct"] == pytest.approx(-0.5 - 0.16) and row["wide_net_pct"] == pytest.approx(4 - 0.16)
    assert row["wide_net_r"] == pytest.approx((4 - 0.16) / 2)
    assert row["best_pct"] == pytest.approx(5) and row["worst_pct"] == pytest.approx(-1)


def test_missing_candles_stop_the_review_instead_of_looking_like_no_trade(news):
    decide(news[0])
    with pytest.raises(RuntimeError, match="no candles"):
        review.entries(news[1], UNIVERSE, DAY, lambda key: [])


def missed(read):
    return review.why_missed(read, "AAA", DAY, BEFORE)[0]


def test_why_missed_names_the_furthest_step(news):
    write, read = news
    assert missed(read) == "no news"
    event(write, 1, analysed=None)
    assert missed(read) == "news not analysed"
    event(write, 2, sentiment="neutral")
    assert review.why_missed(read, "AAA", DAY, BEFORE) == ("news not usable", "neutral news: won an order", 2)
    event(write, 3, nqs=10)
    assert missed(read) == "news not watched"
    with write:
        write.execute("INSERT INTO reactions VALUES ('2026-12-30T10:00:00+05:30',3,'AAA',55,'x','fresh','{}')")
    assert missed(read) == "watched, no entry pattern"
    decide(write)
    assert missed(read) == "entry rejected"


def test_news_and_scores_from_after_the_close_do_not_count(news):
    write, read = news
    event(write, 1, published="2026-12-30T16:00:00+05:30")
    event(write, 2, published="2026-12-29T14:00:00+05:30")  # before the last session's cut-off
    assert missed(read) == "no news"
    event(write, 3, analysed="2026-12-30T18:00:00+05:30")
    assert missed(read) == "news not analysed"


def test_only_stocks_up_three_percent_at_the_close_are_risers(news):
    moves = {"AAA": Move(100, 106, 103.1), "BBB": Move(100, 109, 102.9)}
    assert [r["symbol"] for r in review.risers(news[1], DAY, BEFORE, moves)] == ["AAA"]


def test_second_review_replaces_the_first(news, db):
    decide(news[0])
    rows = review.entries(news[1], UNIVERSE, DAY, lambda key: candles())
    for _ in range(2):
        review.save(db, DAY, rows, [], [])
    assert db.execute("SELECT COUNT(*) FROM entries").fetchone()[0] == 1
    text = report.text(db)
    assert "2% stop" in text and "news score is below 70" in text and "too few" in text


@pytest.mark.parametrize(
    "reason, name",
    [
        ("stop is too close (0.35%)", "stop is too close"),
        ("resistance at 102.00 is below the target", "resistance at is below the target"),
        ("combined score 67.5 is below 70", "combined score is below 70"),
        ("news window has expired", "news window has expired"),
    ],
)
def test_rule_name_leaves_out_the_numbers(reason, name):
    assert report.rule(reason) == name


def test_pending_days(news, db, monkeypatch):
    write, read = news
    with write:
        write.execute("INSERT INTO reactions VALUES ('2026-12-30T10:00:00+05:30',3,'AAA',55,'x','fresh','{}')")
    daily = [["2026-12-29T00:00:00+05:30"], ["2026-12-30T00:00:00+05:30"], ["2026-12-31T00:00:00+05:30"]]
    monkeypatch.setattr(prices, "_candles", lambda path: daily)
    monkeypatch.setattr(prices, "minutes", lambda key, day, today: [1])
    at = lambda day, hour: datetime(2026, 12, day, hour, tzinfo=IST)  # noqa: E731
    assert cli.pending(read, db, at(30, 15)) == []
    assert cli.pending(read, db, at(30, 17)) == [(DAY, BEFORE)]
    assert cli.pending(read, db, at(31, 9)) == [(DAY, BEFORE)]
    review.save(db, DAY, [], [], [])
    assert cli.pending(read, db, at(31, 17)) == [(DAY + timedelta(days=1), DAY)]


def test_prices_of_today_and_of_earlier_days(monkeypatch):
    asked = []

    def get(path, params=None):
        asked.append(path)
        if "quotes" in path:
            return {"data": {"x": {"instrument_token": "NSE_EQ|I1", "last_price": 103, "net_change": 3, "ohlc": {"high": 104}}}}
        return {"data": {"candles": [["2026-12-30T00:00:00+05:30", 0, 110, 0, 106, 1], ["2026-12-29T00:00:00+05:30", 0, 0, 0, 100, 1]]}}

    monkeypatch.setattr(prices, "upstox", SimpleNamespace(get=get))
    today, failed = prices.moves([STOCK, Stock("BBB", "B", "", "I2")], DAY, DAY)
    assert today["AAA"].close_pct == pytest.approx(3) and failed == ["BBB"]
    assert prices.moves([STOCK], DAY, DAY + timedelta(days=1))[0]["AAA"].close_pct == pytest.approx(6)
    prices.minutes("K", DAY, DAY), prices.minutes("K", DAY, DAY + timedelta(days=1))
    assert "intraday" in asked[-2] and "intraday" not in asked[-1]
