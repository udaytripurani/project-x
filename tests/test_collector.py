from __future__ import annotations

import threading
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from newstrade import collector, feeds
from newstrade.events import event_type, same_event
from newstrade.feeds import IST, FetchResult, fetch, parse_feed, parse_time
from newstrade.sources import SOURCES, Source
from newstrade.store import Store
from newstrade.universe import Stock, Universe

NOW = datetime(2026, 12, 30, 11, 0, tzinfo=IST)
NSE = Source("nse", "NSE", "https://nse.test/a.xml", official=True, exchange_filing=True, poll_seconds=60)
MEDIA = Source("media", "Media", "https://media.test/a.xml")
NAMES = {
    "BEL": "Bharat Electronics Ltd.",
    "TITAN": "Titan Company Ltd.",
    "HDFCBANK": "HDFC Bank Ltd.",
    "HDFCLIFE": "HDFC Life Insurance Company Ltd.",
    "M&M": "Mahindra & Mahindra Ltd.",
    "OLECTRA": "Olectra Greentech Ltd.",
    "BSE": "BSE Ltd.",
    "BANKINDIA": "Bank of India",
    "CYIENT": "Cyient Ltd.",
    "SBIN": "State Bank of India",
    "DRREDDY": "Dr. Reddy's Laboratories Ltd.",
    "SOLARINDS": "Solar Industries India Ltd.",
}


@pytest.fixture
def universe() -> Universe:
    return Universe(
        (Stock(s, n, "Sector", "ISIN") for s, n in NAMES.items()),
        ["Cyient DLM Limited", "Olectra Greentech Limited"],
    )


@pytest.fixture
def store():
    s = Store(":memory:")
    yield s
    s.close()


def rss(*items: tuple[str, str, str, str]) -> bytes:
    nodes = "".join(
        f"<item><title><![CDATA[{t}]]></title><description><![CDATA[{d}]]></description>"
        f"<link>{link}</link><pubDate>{p}</pubDate></item>"
        for t, d, link, p in items
    )
    return f"<rss><channel>{nodes}</channel></rss>".encode()


def save(store, universe, source, *items, at=NOW):
    parsed = parse_feed(rss(*items), source, universe, at)
    return store.save(FetchResult(source, at, "ok", 200, parsed), universe)


def events(store):
    return store.db.execute("SELECT * FROM events ORDER BY id").fetchall()


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("30-Dec-2026 10:00:00", "2026-12-30T10:00:00+05:30"),
        ("30-Dec-2026 16:46", "2026-12-30T16:46:00+05:30"),
        ("Wed, 30 Dec 2026 10:00:00", "2026-12-30T10:00:00+05:30"),  # RBI: was read as UTC
        ("2026-12-30T10:00:00", "2026-12-30T10:00:00+05:30"),
        ("Wed, 30 Dec 2026 04:30:00 GMT", "2026-12-30T10:00:00+05:30"),
        ("Wed, 30 Dec 2026 10:00:00 +0530", "2026-12-30T10:00:00+05:30"),
    ],
)
def test_times_become_ist(raw, expected):
    assert parse_time(raw).isoformat() == expected


@pytest.mark.parametrize("raw", ["", "nonsense", "29 Dec, 2026 +0530", "2026-12-30"])
def test_missing_or_date_only_time_is_unknown(raw):
    assert parse_time(raw) is None


def test_missing_and_future_publish_times_are_not_replaced_with_now(universe):
    items = parse_feed(
        rss(("A", "", "https://x/1", ""), ("B", "", "https://x/2", "30-Dec-2026 15:00:00")), MEDIA, universe, NOW
    )
    assert [i.published_at for i in items] == [None, None]


def test_untrusted_source_times_are_dropped_but_raw_kept(universe):
    source = Source("s", "S", "u", reliable_times=False)
    (item,) = parse_feed(rss(("A", "", "https://x/1", "30-Dec-2026 06:12:17")), source, universe, NOW)
    assert item.published_at is None
    assert item.published_raw == "30-Dec-2026 06:12:17"


def test_filing_is_official_and_mapped_by_company_name(universe):
    (item,) = parse_feed(
        rss(("Bharat Electronics Limited", "Order", "https://x/OLD_1.pdf", "30-Dec-2026 10:00:00")),
        NSE,
        universe,
        NOW,
    )
    assert item.official and item.symbols == ["BEL"]


def test_filing_falls_back_to_attachment_symbol(universe):
    assert universe.match_filing("Renamed Company Limited", "https://x/OLECTRA_3012.pdf") == ["OLECTRA"]
    assert universe.match_filing("Unknown Limited", "https://x/UNKNOWN_3012.pdf") == []


@pytest.mark.parametrize(
    "text, expected",
    [
        ("HDFC Life Insurance Company posts record premium", ["HDFCLIFE"]),
        ("HDFC Bank and Olectra Greentech in focus", ["HDFCBANK", "OLECTRA"]),
        ("Mahindra & Mahindra unveils SUV", ["M&M"]),
        ("Titan submersible inquiry ends", []),
        ("Titan shares rise on jewellery demand", ["TITAN"]),
        ("BEL wins defence order", ["BEL"]),
        ("The bel canto season opens", []),
        ("Stocks to watch on NSE and BSE today", []),
        ("BSE shares jump on volumes", ["BSE"]),
        ("Reserve Bank of India issues new directions", []),
        ("Bank of India raises funds", ["BANKINDIA"]),
        ("State Bank of India raises funds", ["SBIN"]),
        ("Cyient DLM cuts guidance", []),
        ("Dr Reddy\u2019s CEO resigns", ["DRREDDY"]),
        ("Solar Industries bags defence export orders", ["SOLARINDS"]),
        ("Cyient wins contract", ["CYIENT"]),
        ("SBI Funds to manage new scheme", []),
        ("HDFC Life posts record premium", ["HDFCLIFE"]),
        ("Olectra Greentech among 4 stocks showing RSI Trending Up", []),
        ("Stocks to Watch for December 29: HDFC Bank, Cyient", []),
        ("HDFC Bank, Cyient, Titan Company and Olectra Greentech gain", []),
    ],
)
def test_text_mapping(universe, text, expected):
    assert universe.match_headline(text) == expected


@pytest.mark.parametrize(
    "text, expected",
    [
        ("INDIAN HOTELS SIGNS 5 NEW PROPERTIES", ["INDHOTEL"]),
        ("INFOSYS WINS DEAL", ["INFY"]),
        ("CYIENT DLM CUTS GUIDANCE", []),  # still another company
        ("TITAN SUBMERSIBLE INQUIRY ENDS", []),  # still needs context
        ("YES Bank board to weigh fundraise", ["YESBANK"]),
        ("RailTel Corporation of India bags order", ["RAILTEL"]),
        ("Lloyds Metals and Energy signs deal", ["LLOYDSME"]),
        ("Indian Hotels to open 10 hotels", ["INDHOTEL"]),
        ("Indian Hotels Co. to open 10 hotels", ["INDHOTEL"]),
        ("Indian Hotels Company to open 10 hotels", ["INDHOTEL"]),
        ("Dixon Technologies ends venture", ["DIXON"]),
        ("Indian Oil raises prices", ["IOC"]),
        ("Indian oil imports rise", []),
        ("Clean energy push gathers pace", []),
        ("Clean Science and Technology wins order", ["CLEAN"]),
        ("Crisil sees growth at 7%", []),  # a rating agency's opinion, not news about CRISIL
    ],
)
def test_names_written_differently_from_the_list(text, expected):
    names = {
        "INDHOTEL": "Indian Hotels Co. Ltd.",
        "INFY": "Infosys Ltd.",
        "CYIENT": "Cyient Ltd.",
        "TITAN": "Titan Company Ltd.",
        "YESBANK": "Yes Bank Ltd.",
        "RAILTEL": "Railtel Corporation Of India Ltd.",
        "LLOYDSME": "Lloyds Metals And Energy Ltd.",
        "DIXON": "Dixon Technologies (India) Ltd.",
        "IOC": "Indian Oil Corporation Ltd.",
        "CLEAN": "Clean Science and Technology Ltd.",
        "CRISIL": "CRISIL Ltd.",
    }
    universe = Universe((Stock(s, n, "Sector", "ISIN") for s, n in names.items()), ["Cyient DLM Limited"])
    assert universe.match_headline(text) == expected


FNO_NAMES = {
    "CUPID": "Cupid Ltd.",
    "GROWW": "Billionbrains Garage Ventures Ltd.",
    "HBLENGINE": "HBL Engineering Ltd.",
    "LENSKART": "Lenskart Solutions Ltd.",
    "LLOYDSME": "Lloyds Metals And Energy Ltd.",
    "TDPOWERSYS": "TD Power Systems Ltd.",
    "WOCKPHARMA": "Wockhardt Ltd.",
    "OLAELEC": "Ola Electric Mobility Ltd.",
}
FNO_BODY = (
    "The new F&O entrants are Cupid, Billionbrains Garage Ventures (Groww), HBL Engineering, Lenskart Solutions, "
    "Lloyds Metals and Energy, TD Power Systems and Wockhardt."
)
FNO_ALL = ["CUPID", "GROWW", "HBLENGINE", "LENSKART", "LLOYDSME", "TDPOWERSYS", "WOCKPHARMA"]


@pytest.fixture
def fno_universe() -> Universe:
    return Universe(Stock(s, n, "Sector", "ISIN") for s, n in FNO_NAMES.items())


@pytest.mark.parametrize(
    "title",
    [
        "Lenskart, Groww, Cupid, four others enter F&O segment from today - Check lot size and other details",
        "NSE F&O stocks list with lot size: Groww, Cupid, Lenskart and others join Futures and Options segment from today",
        "New F&O inclusions: Seven new stocks join from the January series; Check full list",
        "Nifty Next 50 rejig: Lenskart and Groww to be included",
    ],
)
def test_list_event_maps_every_company_in_the_body(fno_universe, title):
    assert sorted(fno_universe.match_headline(title, FNO_BODY)) == FNO_ALL


@pytest.mark.parametrize(
    "title, expected",
    [
        ("Lenskart, Groww among 5 stocks to buy", []),
        ("Lenskart, Groww among 5 stocks to enter F&O ban list", []),
        ("BSE to levy 15% additional margin on 22 F&O stocks, others to join", []),
        ("Sensex, Nifty join global rally; Lenskart gains", []),
        ("Cupid shares begin trading with futures and options contracts today", ["CUPID"]),  # body still unread
        ("Groww Mutual Fund launches ETF", []),
    ],
)
def test_other_headlines_do_not_read_the_body(fno_universe, title, expected):
    assert fno_universe.match_headline(title, FNO_BODY) == expected


def test_list_event_creates_one_event_per_company(store, fno_universe):
    title = "Lenskart, Groww, Cupid, four others enter F&O segment from today"
    save(store, fno_universe, MEDIA, (title, FNO_BODY, "https://x/1", "30-Dec-2026 07:41:00"))
    assert sorted(e["symbol"] for e in events(store)) == FNO_ALL


def test_google_news_body_is_never_read(fno_universe):
    google = Source("g", "Google News", "u")
    title = "New F&O inclusions: 7 new stocks join the January series; check the full list"
    (item,) = parse_feed(rss((title, "Ola Electric shares soar on F&O news", "https://x/1", "")), google, fno_universe, NOW)
    assert item.symbols == []


def test_corporate_action_title_with_ex_date(universe):
    assert universe.match_filing("Bharat Electronics Limited - Ex-Date: 31-Dec-2026", "https://x/a") == ["BEL"]


def test_body_mentions_do_not_map(universe):
    (item,) = parse_feed(rss(("Paper mills rally", "HDFC Bank says", "https://x/1", "")), MEDIA, universe, NOW)
    assert item.symbols == []


def test_google_publisher_suffix_is_removed(universe):
    feed = b"<rss><item><title>Cyient wins deal - Mint</title><source>Mint</source></item></rss>"
    (item,) = parse_feed(feed, MEDIA, universe, NOW)
    assert (item.title, item.publisher) == ("Cyient wins deal", "Mint")


@pytest.mark.parametrize(
    "text, expected",
    [
        ("Olectra bags \u20b9800 crore order for 700 e-buses", "order_win"),
        ("RVNL gets order of the court", "general"),
        ("Insurer gets \u20b9138 crore GST demand order", "general"),
        ("Company to acquire rival", "acquisition"),
    ],
)
def test_event_type(text, expected):
    assert event_type(text) == expected


def test_two_filings_same_day_same_title_are_both_kept(store, universe):
    title = "Bharat Electronics Limited"
    new = save(
        store,
        universe,
        NSE,
        (title, "Informed about order worth Rs 500 crore", "https://x/1.pdf", "30-Dec-2026 10:00:00"),
        (title, "Informed about resignation of director", "https://x/2.pdf", "30-Dec-2026 10:05:00"),
    )
    assert len(new) == 2 and len(events(store)) == 2


def test_identically_worded_filings_stay_separate_events(store, universe):
    row = ("Bharat Electronics Limited", "Press release dated December 30 2026")
    save(
        store,
        universe,
        NSE,
        (*row, "https://x/1.pdf", "30-Dec-2026 10:00:00"),
        (*row, "https://x/2.pdf", "30-Dec-2026 10:05:00"),
    )
    assert len(events(store)) == 2


def test_repolling_adds_nothing_and_keeps_first_seen(store, universe):
    row = ("Titan shares rise", "", "https://x/1", "30-Dec-2026 10:00:00")
    assert len(save(store, universe, MEDIA, row)) == 1
    edited = ("Titan shares rise 3%", *row[1:])
    assert save(store, universe, MEDIA, edited, at=NOW + timedelta(minutes=2)) == []
    assert store.db.execute("SELECT first_seen_at FROM items").fetchone()[0] == NOW.isoformat()


def test_next_day_filing_confirms_earlier_report(store, universe):
    save(
        store,
        universe,
        MEDIA,
        ("Olectra Greentech bags order worth Rs 500 crore for electric buses", "", "https://x/1", "29-Dec-2026 18:00:00"),
        at=NOW - timedelta(hours=17),
    )
    assert events(store)[0]["has_official"] == 0
    save(
        store,
        universe,
        NSE,
        (
            "Olectra Greentech Limited",
            "Olectra Greentech Limited has informed the Exchange regarding order worth Rs 500 crore for electric buses",
            "https://x/1.pdf",
            "30-Dec-2026 10:00:00",
        ),
    )
    (event,) = events(store)
    assert event["has_official"] == 1
    assert event["first_published_at"] == "2026-12-29T18:00:00+05:30"
    assert event["first_published_source"] == "media"


def test_sharing_only_a_company_name_does_not_link():
    company = "Olectra Greentech Ltd."
    assert not same_event("Olectra Greentech bags bus order", "Olectra Greentech chairman resigns", company)
    assert not same_event("Olectra Greentech Q2", "Olectra Greentech Q3", company)


def test_backfill_flag(store, universe):
    def flag(link, at):
        save(store, universe, MEDIA, ("News", "", link, "30-Dec-2026 10:00:00"), at=at)
        return store.db.execute("SELECT backfill FROM items WHERE link=?", (link,)).fetchone()[0]

    assert flag("https://x/1", NOW) == 1
    assert flag("https://x/2", NOW + timedelta(minutes=2)) == 0
    assert flag("https://x/3", NOW + timedelta(hours=2)) == 1


def test_cut_off_feed_is_fetched_again(universe, monkeypatch):
    waits = []
    monkeypatch.setattr(feeds.time, "sleep", waits.append)
    whole = rss(("Titan Company Ltd", "x", "https://x/1", ""))
    replies = [whole[:-20], whole]
    result = fetch(NSE, universe, get=lambda *a, **k: SimpleNamespace(status_code=200, content=replies.pop(0), headers={}))
    assert result.status == "ok" and len(result.items) == 1 and len(waits) == 1


def test_fetch_reports_failures_instead_of_raising(universe, monkeypatch):
    monkeypatch.setattr(feeds.time, "sleep", lambda s: None)

    def boom(*_, **__):
        raise ConnectionError("down")

    assert fetch(MEDIA, universe, get=boom).status == "failed"
    blocked = SimpleNamespace(status_code=403, content=b"", headers={})
    assert fetch(MEDIA, universe, get=lambda *a, **k: blocked).error == "HTTP 403"
    page = SimpleNamespace(status_code=200, content=b"<html><p>hi", headers={})
    assert fetch(MEDIA, universe, get=lambda *a, **k: page).status == "failed"


def test_fetch_sends_cache_headers_and_handles_304(universe):
    sent = {}

    def get(url, headers, timeout):
        sent.update(headers)
        return SimpleNamespace(status_code=304, content=b"", headers={})

    assert fetch(MEDIA, universe, "tag", "date", get=get).status == "unchanged"
    assert (sent["If-None-Match"], sent["If-Modified-Since"]) == ("tag", "date")


def test_one_failing_source_does_not_stop_others(store, universe, monkeypatch):
    def fake(source, universe, etag, modified):
        if source is MEDIA:
            return FetchResult(source, NOW, "failed", 500, error="HTTP 500")
        items = parse_feed(rss(("Titan Company Ltd", "x", "https://x/1", "")), source, universe, NOW)
        return FetchResult(source, NOW, "ok", 200, items)

    monkeypatch.setattr(collector, "fetch", fake)
    collector.Collector(store, universe, (MEDIA, NSE)).run(threading.Event(), once=True)
    assert store.db.execute("SELECT COUNT(*) FROM items").fetchone()[0] == 1
    assert store.db.execute("SELECT COUNT(*) FROM polls").fetchone()[0] == 2


def test_excluded_sources_stay_out():
    urls = " ".join(s.url for s in SOURCES)
    for blocked in ("api.bseindia", "nseindia.com/api", "BseIndiaAPI", "moneycontrol", "financialexpress", "ndtvprofit", "business-standard", "theprint"):
        assert blocked not in urls
