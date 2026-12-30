from __future__ import annotations

import sqlite3
import threading
from concurrent.futures import FIRST_COMPLETED, wait
from dataclasses import replace
from datetime import date, datetime, timedelta

import pytest
from newstrade.feeds import IST, FetchResult, Item
from newstrade.market import NIFTY, Candle
from newstrade.store import Store
from newstrade.universe import Stock, Universe

from rallyscan import reasons, replay, scan, settings
from rallyscan.agent import Finding
from rallyscan.book import Book, table
from rallyscan.detect import Rally, Snapshot, check
from rallyscan.history import INDEX, History, average_volume, pack, unpack
from rallyscan.paper import follow
from rallyscan.reasons import Reason, best, classify
from rallyscan.web import Result

DAY = date(2026, 12, 30)
OPEN = datetime(2026, 12, 30, 9, 15, tzinfo=IST)
USUAL = [100_000.0 * (m + 1) for m in range(375)]
GOOD = Snapshot(price=104.0, previous_close=100.0, high=104.5, volume=100_000 * 60 * 4, vwap=102.0, upper_circuit=120.0)
RALLY = Rally(104.0, 4.0, 3.5, 4.0, 0.5, 245.0)
STOCK = Stock("ABC", "Abc Fluoro Ltd.", "Chemicals", "INE1")


def flat(price=100.0, volume=1000.0, start=0, end=375):
    return [Candle(m, price, price, price, price, volume) for m in range(start, end)]


def change(**kw):
    return Snapshot(**{**GOOD.__dict__, **kw})


def test_a_rally_on_volume_is_found():
    r = check(60, GOOD, USUAL, 0.5)
    assert r and r.move_pct == pytest.approx(4.0) and r.volume_ratio == pytest.approx(4.0) and r.vs_nifty == pytest.approx(3.5)


@pytest.mark.parametrize(
    "minute, snap, usual, nifty",
    [
        (60, change(price=102.5), USUAL, 0.0),  # move too small
        (60, GOOD, USUAL, 3.0),  # the whole market is up
        (60, change(volume=100_000 * 60 * 2), USUAL, 0.0),  # usual volume
        (60, change(high=108.0), USUAL, 0.0),  # already fading, as SUNTV was
        (60, change(vwap=105.0), USUAL, 0.0),  # below its average price
        (60, change(upper_circuit=104.0), USUAL, 0.0),  # locked at the limit
        (5, GOOD, USUAL, 0.0),  # opening spike
        (340, GOOD, USUAL, 0.0),  # too late
        (60, GOOD, None, 0.0),  # no history
        (60, GOOD, USUAL, None),  # no Nifty price
        (60, change(vwap=None), USUAL, 0.0),
    ],
)
def test_everything_else_is_not(minute, snap, usual, nifty):
    assert check(minute, snap, usual, nifty) is None


def test_candles_survive_storage_with_gaps():
    candles = [Candle(0, 1.05, 2.0, 1.0, 1.5, 10), Candle(374, 20400.05, 20400.05, 20400.0, 20400.05, 0)]
    assert unpack(pack(candles)) == candles


def test_usual_volume_uses_only_earlier_days():
    h = History(sqlite3.connect(":memory:"))
    days = [DAY - timedelta(days=n) for n in range(settings.MIN_VOLUME_DAYS + 1)]
    for d in days:
        h._store("ABC", {d: flat(volume=9999 if d == DAY else 100, end=3)})
    assert h.usual_volume("ABC", DAY)[:4] == pytest.approx([100, 200, 300, 300])
    assert h.usual_volume("ABC", DAY - timedelta(days=1)) is None  # one day too few
    assert average_volume([flat(volume=1, end=1), flat(volume=3, end=1)])[0] == 2


def test_replay_does_not_see_the_future():
    day = flat(end=60) + flat(price=105, volume=50_000_000, start=60)
    minute, rally = replay.first_rally(day, 100.0, [1000.0 * (m + 1) for m in range(375)], [0.0] * 375)
    assert minute == 61  # known only once the 60th candle has finished
    cut = [c for c in day if c.minute < 61]
    assert replay.first_rally(cut, 100.0, [1000.0 * (m + 1) for m in range(375)], [0.0] * 375) == (minute, rally)


def test_paper_trade_buys_after_the_alert_and_stops_out_with_costs():
    day = flat(end=62) + flat(price=98.0, start=62)
    r = follow(day, 60, 100.0)
    assert (r.outcome.status, r.outcome.filled_minute) == ("stopped", 60)
    assert r.net_r < -1 and r.at_close == pytest.approx(-2.0)


def test_paper_trade_is_open_until_its_result_is_known():
    r = follow(flat(), 60, 100.0, now=70)
    assert r.outcome.status == "open" and r.net_r is None and r.after_30 is None


@pytest.mark.parametrize(
    "title, expected",
    [
        ("Gujarat Fluorochemicals shares jump 7%, eye biggest single-day gain in 8 months: What triggered the surge?", "talk"),
        ("Sun TV Network share price surges 7%; stock still down 15% in a month", "talk"),
        ("Abc shares surge 9% after company bags Rs 800 crore order", "news"),
        ("Abc to open new plant in Gujarat", "news"),
        ("ABC: What Elliott Wave & AK Indicator Are Signalling Next!", "talk"),
        ("Strong Momentum Meets Stretched Valuations as Abc Ltd Reaches All-Time High", "talk"),
        ("Abc fined Rs 2 crore penalty", None),
        ("Abc appoints new CFO", None),
    ],
)
def test_price_talk_is_not_a_reason(title, expected):
    assert classify(title, publisher="Mint") == expected


def test_an_unknown_publisher_is_not_enough():
    assert classify("Abc wins order worth Rs 800 crore", publisher="Howl.Link") == "talk"


def test_routine_filings_are_not_a_reason():
    assert classify("Aditya Infotech Ltd", "Intimation - Closure of Trading Window", filing=True) is None


def test_best_reason():
    talk, old, new = Reason("talk", published_at="3"), Reason("news", "old", published_at="1"), Reason("news", "new", published_at="2")
    assert best([]).kind == "none" and best([talk, old, new]).text == "new"


def test_stored_news_is_read_only_and_ignores_later_news(tmp_path):
    path = tmp_path / "n.sqlite"
    store = Store(str(path))
    store.db.execute("CREATE TABLE analyses (event_id, analysed_at, sentiment, category, about_company, summary)")
    for n, hour in ((1, 9), (2, 12)):
        at = OPEN.replace(hour=hour, minute=30).isoformat()
        store.db.execute("INSERT INTO items VALUES (?,'s','Mint',0,0,?,'','l','',?,?,0)", (str(n), f"Abc wins order {n}", at, at))
        store.db.execute("INSERT INTO events VALUES (?,'ABC','order_win','t',?,'s',?,?,0)", (n, at, at, at))
        store.db.execute("INSERT INTO event_items VALUES (?,?)", (n, str(n)))
    store.db.commit()
    store.close()
    before = path.read_bytes()
    found = reasons.stored(path, "ABC", OPEN - timedelta(days=1), OPEN.replace(hour=11))
    assert [r.text for r in found] == ["Abc wins order 1"]
    ((kind, article),) = reasons.articles_stored(path, "ABC", OPEN - timedelta(days=1), OPEN.replace(hour=11))
    assert (kind, article.title, article.published_at.hour) == ("news", "Abc wins order 1", 9)
    assert path.read_bytes() == before


def test_search_goes_on_when_a_source_fails(monkeypatch, tmp_path):
    talk, news = (Result(n, n, "Mint", "", OPEN) for n in ("talk", "news"))
    monkeypatch.setattr(reasons, "from_upstox", lambda *a: (_ for _ in ()).throw(RuntimeError()))
    monkeypatch.setattr(reasons, "from_google", lambda *a: [("talk", talk), ("news", news), ("talk", news)])
    found, complete = reasons.candidates(STOCK, None, tmp_path / "missing.sqlite", OPEN, OPEN)
    assert found == [news, talk] and not complete and not (tmp_path / "missing.sqlite").exists()


def test_only_news_about_this_stock_in_time_counts():
    def item(symbols, at):
        return Item("i", "s", "Mint", False, False, "Abc wins order", "", "l", "", at, OPEN, symbols)

    items = [item(["XYZ"], OPEN), item(["ABC"], None), item(["ABC"], OPEN + timedelta(hours=2)), item(["ABC"], OPEN)]
    assert len(reasons.from_items(items, "ABC", OPEN - timedelta(hours=1), OPEN + timedelta(hours=1))) == 1


def test_google_is_left_alone_after_a_refusal(monkeypatch, tmp_path):
    calls = []

    def fetch(source, universe):
        calls.append(source.url)
        return FetchResult(source, OPEN, "failed", 429, error="HTTP 429")

    monkeypatch.setattr(reasons, "google", reasons.Gate(gap=0))
    monkeypatch.setattr(reasons.feeds, "fetch", fetch)
    monkeypatch.setattr(reasons, "articles_stored", lambda *a: [])
    monkeypatch.setattr(reasons, "from_upstox", lambda *a: [])
    for _ in range(3):
        assert reasons.candidates(STOCK, None, tmp_path, OPEN, OPEN) == ([], False)
    assert len(calls) == 1
    assert reasons.candidates(STOCK, None, tmp_path, OPEN, OPEN, use_google=False) == ([], True)


class FakeAlerts:
    def __init__(self):
        self.sent = []

    def send(self, text):
        self.sent.append(text)

    def problem(self, key, text):
        self.send(text)


AT = OPEN + timedelta(minutes=60)
ARTICLE = Result("Abc wins order", "https://m/1", "Mint", "text", OPEN)


def finding(verdict="none", source="quick", **kw):
    known = {"score": 80, "sentiment": "positive", "category": "order_win", "summary": f"From {source}.", "link": "l", "published_at": OPEN.isoformat()}
    return Finding(verdict, kw.pop("status", "CONFIRMED"), source=source, **{**known, **kw})


class FakeAgent:
    def __init__(self):
        self.quick, self.web, self.asked = finding(), finding(source="web"), []

    def judge(self, alert_id, stock, rally, found, since, until):
        self.asked.append(("quick", [r.link for r in found], until))
        return self.quick() if callable(self.quick) else self.quick

    def investigate(self, alert_id, stock, rally, since, until):
        self.asked.append(("web", None, until))
        return self.web() if callable(self.web) else self.web


def finish(s, now=AT):
    wait(list(s.jobs), timeout=5)
    s.collect(now)


@pytest.fixture
def scanner(monkeypatch):
    db = sqlite3.connect(":memory:")
    history, book = History(db), Book(db)
    monkeypatch.setattr(history, "usual_volume", lambda *a: USUAL)
    monkeypatch.setattr(scan, "snapshots", lambda keys, today: {NIFTY: change(price=100.0), "NSE_EQ|INE1": GOOD})
    monkeypatch.setattr(reasons, "candidates", lambda *a: ([ARTICLE], True))
    s = scan.Scanner(Universe([STOCK]), history, book, FakeAlerts(), OPEN, DAY, FakeAgent())
    yield s
    s.close()


def test_each_stock_is_followed_once_a_day_even_after_a_restart(scanner):
    assert scanner.look(AT) == ["ABC"] and scanner.look(AT + timedelta(minutes=1)) == []
    again = scan.Scanner(scanner.universe, scanner.history, scanner.book, FakeAlerts(), OPEN, DAY, FakeAgent())
    assert again.look(AT) == []
    again.close()


def test_both_checks_run_at_the_same_time(scanner):
    meet = threading.Barrier(2, timeout=5)  # each waits until the other has started
    scanner.agent.quick = lambda: meet.wait() is not None and finding()
    scanner.agent.web = lambda: meet.wait() is not None and finding(source="web")
    scanner.look(AT)
    finish(scanner)
    assert not meet.broken and scanner.alerts.sent == []


@pytest.mark.parametrize("verdict", ["none", "broker", "partly"])
def test_nothing_is_sent_without_a_confirmed_reason(scanner, verdict):
    scanner.agent.quick, scanner.agent.web = finding(verdict), finding(source="web")
    scanner.look(AT)
    finish(scanner)
    (row,) = scanner.book.of_day(DAY)
    assert scanner.alerts.sent == [] and (row["verdict"], row["sent_at"]) == (verdict, None)


@pytest.mark.parametrize("source", ["quick", "web"])
def test_a_reason_from_either_check_is_sent(scanner, source):
    setattr(scanner.agent, source, finding("reason", source))
    scanner.look(AT)
    finish(scanner, AT + timedelta(minutes=2))
    (text,) = scanner.alerts.sent
    assert "not a buy signal" in text and f"From {source}." in text and "Rally seen 10:15" in text and "Now 10:17" in text
    (row,) = scanner.book.of_day(DAY)
    assert row["verdict"] == "reason" and row["sent_at"].startswith("2026-12-30T10:17") and row["sent_price"] == 104.0


def test_the_first_reason_is_sent_at_once_and_only_once(scanner):
    release = threading.Event()
    scanner.agent.quick = finding("reason")
    scanner.agent.web = lambda: release.wait(5) and finding("reason", "web")
    scanner.look(AT)
    wait(list(scanner.jobs), timeout=5, return_when=FIRST_COMPLETED)
    scanner.collect(AT)
    assert len(scanner.alerts.sent) == 1 and scanner.jobs
    release.set()
    finish(scanner)
    finish(scanner, AT + timedelta(hours=1))
    assert len(scanner.alerts.sent) == 1 and not scanner.jobs


def test_only_new_articles_are_judged_later_and_the_web_is_not_searched_again(scanner, monkeypatch):
    scanner.look(AT)
    finish(scanner)
    later = AT + timedelta(minutes=settings.RECHECK_MINUTES)
    scanner.collect(later)
    finish(scanner, later)
    assert len(scanner.agent.asked) == 2
    monkeypatch.setattr(reasons, "candidates", lambda *a: ([ARTICLE, replace(ARTICLE, link="new")], True))
    scanner.agent.quick = finding("reason")
    later += timedelta(minutes=settings.RECHECK_MINUTES)
    scanner.collect(later)
    finish(scanner, later)
    assert scanner.agent.asked[2:] == [("quick", ["new"], later)] and len(scanner.alerts.sent) == 1


def test_a_failed_check_is_reported_and_tried_again(scanner):
    scanner.agent.web = finding(source="web", failed=True, status="LLM: HTTP 500")
    scanner.look(AT)
    finish(scanner)
    assert "news check failed for ABC: LLM: HTTP 500" in scanner.alerts.sent[0]
    scanner.agent.web = finding("reason", "web")
    later = AT + timedelta(minutes=settings.RECHECK_MINUTES)
    scanner.collect(later)
    finish(scanner, later)
    assert len(scanner.alerts.sent) == 2 and "WITH A REASON" in scanner.alerts.sent[1]
    assert scanner.agent.asked[-1][2] == AT  # still only news from before the rally


def test_checks_cut_short_by_a_restart_are_done_again(scanner):
    scanner.look(AT)
    again = scan.Scanner(scanner.universe, scanner.history, scanner.book, FakeAlerts(), OPEN, DAY, FakeAgent())
    again.agent.web = finding("reason", "web")
    again.collect(AT + timedelta(minutes=5))
    finish(again, AT + timedelta(minutes=6))
    assert sorted(a[0] for a in again.agent.asked) == ["quick", "web"] and len(again.alerts.sent) == 1
    again.close()


def test_a_sent_rally_is_also_traded_from_the_time_of_the_message(scanner):
    i = scanner.book.add("ABC", RALLY, AT)
    scanner.book.explain(i, finding("reason"))
    scanner.book.sent(i, AT + timedelta(minutes=5), 110.0)
    scanner.book.settle(lambda s, d: flat(price=104.0, end=65) + flat(price=110.0, start=65), DAY)
    row = scanner.book.of_day(DAY)[0]
    assert row["net_r"] > 1.5 and row["sent_net_r"] < 0  # the move was over by then
    assert "bought when the message went out" in scanner.book.results()


def test_book_settles_and_reports(scanner):
    scanner.book.add("ABC", RALLY, OPEN + timedelta(minutes=60))
    scanner.book.settle(lambda s, d: flat(price=104.0, end=70), DAY, 70)
    assert scanner.book.of_day(DAY)[0]["status"] == "open"
    scanner.book.settle(lambda s, d: flat(price=104.0), DAY)
    row = scanner.book.of_day(DAY)[0]
    assert row["status"] == "closed" and row["net_r"] < 0 and row["at_close"] == 0  # costs only
    assert "all" in table([dict(row)])


def test_index_has_its_own_key():
    from rallyscan.history import key_of

    assert key_of(INDEX) == NIFTY and key_of(STOCK) == "NSE_EQ|INE1"


def test_call_budget_waits_for_the_window(monkeypatch):
    from rallyscan import history

    clock, slept = [0.0], []

    def sleep(s):
        slept.append(s)
        clock[0] += s

    monkeypatch.setattr(history.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(history.time, "sleep", sleep)
    b = history.Budget(calls=2, seconds=100)
    for _ in range(3):
        b.spend()
    assert slept == [100]


def test_older_history_resumes_where_it_stopped(monkeypatch):
    from rallyscan import history

    asked = []
    monkeypatch.setattr(history, "candles", lambda path: asked.append(path) or [])
    h = History(sqlite3.connect(":memory:"))
    h._store("ABC", {date(2026, 12, 2): flat(end=1)})
    h.load_back_to([STOCK], date(2026, 10, 7), pause=0)
    minutes = [p.split("/")[-2:] for p in asked if "/minutes/" in p]
    assert sorted(minutes) == [["2026-11-03", "2026-10-07"], ["2026-12-01", "2026-11-04"]]
    h._store("ABC", {date(2026, 10, 7): flat(end=1)})
    asked.clear()
    assert h.load_back_to([STOCK], date(2026, 10, 7), pause=0) == 0 and not asked
