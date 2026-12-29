from __future__ import annotations

from datetime import datetime

import pytest

from newstrade import analysis, filings, llm
from newstrade.cli import exchange_race
from newstrade.feeds import IST, FetchResult, parse_feed
from newstrade.sources import SOURCES
from newstrade.store import Store
from newstrade.universe import Stock, Universe

BSE, NSE = (next(s for s in SOURCES if s.name == f"{x}_announcements") for x in ("bse", "nse"))
NOW = datetime(2026, 12, 30, 12, 0, tzinfo=IST)
SINCE = datetime(2026, 12, 29, 15, 30, tzinfo=IST)
LETTER = (
    "To {to} Dear Sir or Madam pursuant to Regulation 30 of the listing regulations we wish to inform you that the"
    " company has received a letter of award from Rajasthan Metro for construction works valued at Rs {amount} crore"
    " to be executed within 36 months. This is for your information and records. Yours faithfully company secretary"
)
TO_BSE = LETTER.format(to="BSE Limited Dalal Street Mumbai 400001 scrip code 500114", amount="2,758.31")
TO_NSE = LETTER.format(to="National Stock Exchange Bandra Kurla Complex Mumbai 400051 symbol TITAN", amount="2,758.31")
OTHER = LETTER.format(to="National Stock Exchange Bandra Kurla Complex Mumbai 400051 symbol TITAN", amount="96")


@pytest.fixture
def universe():
    u = Universe([Stock("TITAN", "Titan Company Ltd.", "Consumer Durables", "INE280A01028")])
    u.add_bse_codes({"500114": "INE280A01028", "999999": "INE000000000"})
    return u


@pytest.fixture
def store():
    s = Store(":memory:")
    yield s
    s.close()


def parsed(universe, source, title, body, link, when, code=""):
    tag = f"<scripcode>{code}</scripcode>" if code else ""
    feed = (
        f"<rss><item><title>{title}</title><link>{link}</link>{tag}<description>{body}</description>"
        f"<pubDate>30-Dec-2026 {when}</pubDate></item></rss>"
    )
    return parse_feed(feed.encode(), source, universe, NOW)


def bse(universe, when="11:00:00", body="Please find attached", link="https://www.bseindia.com/a.pdf"):
    return parsed(universe, BSE, "Titan Co Ltd (500114)", body, link, when, "500114")


def nse(universe, when="11:07:00", body="Titan has informed the Exchange regarding an award", link="https://nsearchives.nseindia.com/TITAN_1.pdf"):
    return parsed(universe, NSE, "Titan Company Limited", body, link, when)


def test_bse_code_identifies_the_stock_and_fund_prices_are_dropped(universe):
    (item,) = bse(universe)
    assert (item.symbols, item.title, item.official) == (["TITAN"], "Titan Co Ltd", True)
    assert parsed(universe, BSE, "Some Fund (9011289)", "NAV", "https://x/1", "11:00:00", "9011289") == []


def test_same_letter_to_both_exchanges():
    assert filings.same_document(TO_BSE, TO_NSE)
    assert not filings.same_document(TO_BSE, OTHER)  # a different order in the same wording
    assert not filings.same_document("short", "short")
    assert not filings.same_document(TO_BSE, TO_NSE, same_exchange=True)
    assert filings.same_document(TO_BSE, TO_BSE, same_exchange=True)


@pytest.fixture
def run(store, universe, monkeypatch):
    letters = {"a.pdf": TO_BSE, "TITAN_1.pdf": TO_NSE, "TITAN_2.pdf": OTHER}
    monkeypatch.setattr(filings, "fetch_text", lambda link: (letters[link.rsplit("/", 1)[-1]], ""))
    asked = []

    def extract(prompt, key):
        asked.append(prompt)
        return llm.Reply(None, "", "not needed here", 0.0, "", 0)

    monkeypatch.setattr(llm, "extract", extract)
    analyser = analysis.Analyser(store, universe)

    def go(*batches):
        for source, items in batches:
            store.save(FetchResult(source, NOW, "ok", 200, items), universe)
        analyser.join_copies(SINCE)
        return store.db.execute("SELECT * FROM events ORDER BY id").fetchall()

    go.analyser = analyser
    go.asked = asked
    return go


@pytest.mark.parametrize("nse_time, first, source", [("11:07:00", "11:00", BSE.name), ("10:55:00", "10:55", NSE.name)])
def test_copies_become_one_event_with_the_earliest_time(run, universe, nse_time, first, source):
    """Whichever exchange published first counts, even when we saw the other one first."""
    (event,) = run((BSE, bse(universe)), (NSE, nse(universe, nse_time)))
    assert event["first_published_at"][11:16] == first and event["first_published_source"] == source


def test_different_filings_stay_apart(run, universe):
    assert len(run((BSE, bse(universe)), (NSE, nse(universe, link="https://nsearchives.nseindia.com/TITAN_2.pdf")))) == 2


def test_late_copy_does_not_repeat_the_analysis(run, store, universe):
    (event,) = run((BSE, bse(universe)))
    items = run.analyser.candidates(SINCE)[0]["items"]
    store.db.execute(
        "INSERT INTO analyses VALUES (?,?,'','CONFIRMED','high','positive','order_win',1,'',80,'{}','{}','[]')",
        (event["id"], run.analyser._digest(items)),
    )
    assert len(run((NSE, nse(universe)))) == 1
    assert run.analyser.analyse(SINCE, NOW, "k", 10)["unchanged"] == 1 and run.asked == []


def test_vague_routine_filing_is_not_sent_to_the_model(run, universe, monkeypatch):
    monkeypatch.setattr(filings, "fetch_text", lambda link: ("Sub: Closure of Trading Window " + "word " * 60, ""))
    run((BSE, bse(universe)))
    assert run.analyser.analyse(SINCE, NOW, "k", 10)["routine"] == 1 and run.asked == []


def test_report_shows_which_exchange_was_first(run, store, universe):
    assert "No filing seen on both" in exchange_race(store)
    run((BSE, bse(universe)), (NSE, nse(universe)))
    assert "BSE first 1, NSE first 0. Median BSE lead +7.0 min" in exchange_race(store)
