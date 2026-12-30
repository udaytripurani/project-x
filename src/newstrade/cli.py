"""Command line: collect news, analyse it and print the pre-market list."""

from __future__ import annotations

import argparse
import csv
import gzip
import json
import logging
import signal
import statistics
import threading
from datetime import date, datetime, timedelta
from pathlib import Path

import requests

from newstrade import alerts, config, monitor, service, trader, upstox, wscompare
from newstrade.analysis import Analyser, watchlist
from newstrade.collector import Collector
from newstrade.feeds import IST, USER_AGENT
from newstrade.signals import run_id
from newstrade.sources import SOURCES
from newstrade.store import Store
from newstrade.universe import ALL_EQUITIES_URL, BSE_CODES_URL, NIFTY500_URL, Universe
from newstrade.wsstore import FeedStore

log = logging.getLogger("newstrade")


def load_universe(data_dir: Path) -> Universe:
    universe = load_companies(data_dir)
    universe.add_bse_codes(load_bse_codes(data_dir / "bse_codes.csv"))
    return universe


def load_bse_codes(path: Path) -> dict[str, str]:
    """BSE code to ISIN, refreshed daily. Without it, BSE filings are matched on company name."""
    today = datetime.now(IST).date()
    if not path.exists() or datetime.fromtimestamp(path.stat().st_mtime, IST).date() != today:
        try:
            resp = requests.get(BSE_CODES_URL, headers={"User-Agent": USER_AGENT}, timeout=(5, 30))
            resp.raise_for_status()
            rows = json.loads(gzip.decompress(resp.content))
            codes = {str(r["exchange_token"]): r["isin"] for r in rows if r.get("segment") == "BSE_EQ" and r.get("isin")}
            if len(codes) < 2000:
                raise ValueError(f"only {len(codes)} BSE codes")
            with path.open("w", newline="") as f:
                csv.writer(f).writerows(codes.items())
        except (requests.RequestException, ValueError, KeyError, OSError) as exc:
            log.warning("could not refresh BSE codes: %s", type(exc).__name__)
    if not path.exists():
        return {}
    with path.open(newline="") as f:
        return dict(csv.reader(f))


def load_companies(data_dir: Path) -> Universe:
    """Load NSE's company lists, downloading them at most once a day."""
    data_dir.mkdir(parents=True, exist_ok=True)
    urls = {"nifty500.csv": NIFTY500_URL, "all_equities.csv": ALL_EQUITIES_URL}
    saved = [data_dir / name for name in urls]
    today = datetime.now(IST).date()
    if all(p.exists() and datetime.fromtimestamp(p.stat().st_mtime, IST).date() == today for p in saved):
        return Universe.from_csv(*saved)

    downloaded = [p.with_suffix(".tmp") for p in saved]
    try:
        for path, url in zip(downloaded, urls.values()):
            resp = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=(5, 20))
            resp.raise_for_status()
            path.write_bytes(resp.content)
        universe = Universe.from_csv(*downloaded)  # validate before replacing good copies
        for new, old in zip(downloaded, saved):
            new.replace(old)
        return universe
    except (requests.RequestException, ValueError, KeyError) as exc:
        if not all(p.exists() for p in saved):
            raise
        log.warning("could not refresh the company lists, using saved copies: %s", exc)
        return Universe.from_csv(*saved)
    finally:
        for path in downloaded:
            path.unlink(missing_ok=True)


def report(store: Store) -> str:
    lines = [f"{'source':24}{'polls':>6}{'failed':>7}{'items':>7}{'mapped':>7}{'live':>6}{'median delay':>14}{'worst':>9}"]
    for source in SOURCES:
        polls, failed = store.db.execute(
            "SELECT COUNT(*), COALESCE(SUM(status='failed'),0) FROM polls WHERE source=?", (source.name,)
        ).fetchone()
        rows = store.db.execute(
            "SELECT published_at, first_seen_at, backfill,"
            " EXISTS(SELECT 1 FROM event_items e WHERE e.item_id=items.id) AS mapped"
            " FROM items WHERE source=?",
            (source.name,),
        ).fetchall()
        delays = [
            (datetime.fromisoformat(r["first_seen_at"]) - datetime.fromisoformat(r["published_at"])).total_seconds()
            for r in rows
            if r["published_at"] and not r["backfill"]
        ]
        median = f"{statistics.median(delays) / 60:.1f} min" if delays else "-"
        worst = f"{max(delays) / 60:.0f} min" if delays else "-"
        live = sum(not r["backfill"] for r in rows)
        mapped = sum(r["mapped"] for r in rows)
        lines.append(f"{source.name:24}{polls:>6}{failed:>7}{len(rows):>7}{mapped:>7}{live:>6}{median:>14}{worst:>9}")
    events, official = store.db.execute(
        "SELECT COUNT(*), COALESCE(SUM(has_official),0) FROM events"
    ).fetchone()
    lines.append(f"\nevents: {events}, with an official source: {official}")
    lines.append(exchange_race(store))
    lines.append("Delay counts only items that appeared while polling was running.")
    monitor.Watcher.create_tables(store)
    checks, ready, worst = store.db.execute(
        "SELECT COUNT(*), COALESCE(SUM(minutes_late=0),0), MAX(minutes_late) FROM price_checks"
    ).fetchone()
    if checks:
        lines.append(f"\nUpstox prices: the last finished minute was ready on {ready} of {checks} checks; worst {worst} min late.")
    else:
        lines.append("\nUpstox prices: delay not measured yet; it needs a live session.")
    return "\n".join(lines)


def exchange_race(store: Store) -> str:
    """Which exchange published first, for filings we hold from both."""
    rows = store.db.execute(
        "SELECT MIN(CASE WHEN publisher='NSE' THEN published_at END) AS nse,"
        " MIN(CASE WHEN publisher='BSE' THEN published_at END) AS bse"
        " FROM event_items JOIN items ON items.id=item_id WHERE exchange_filing=1 GROUP BY event_id"
    ).fetchall()
    leads = [
        (datetime.fromisoformat(r["nse"]) - datetime.fromisoformat(r["bse"])).total_seconds() / 60
        for r in rows
        if r["nse"] and r["bse"]
    ]
    if not leads:
        return "\nNo filing seen on both exchanges yet."
    first = sum(x > 0 for x in leads)
    return (
        f"\nFilings on both exchanges: {len(leads)}. BSE first {first}, NSE first {sum(x < 0 for x in leads)}."
        f" Median BSE lead {statistics.median(leads):+.1f} min."
    )


def trading_holidays() -> set[date]:
    try:
        return upstox.nse_holidays()
    except (requests.RequestException, RuntimeError, KeyError) as exc:
        log.warning("could not load market holidays, assuming weekends only: %s", type(exc).__name__)
        return set()


def show_watchlist(store: Store, since: datetime) -> str:
    ranked, left_out = watchlist(store, since)
    lines = [f"\nNews since {since:%a %d %b %H:%M}. This is a watchlist, not a trade signal.\n"]
    if not ranked:
        lines.append("No stocks qualified.")
    for r in ranked:
        parts = json.loads(r["score"])["parts"]
        label = "CONFIRMED " if r["status"] == "CONFIRMED" else "WATCH ONLY"
        lines.append(f"{r['nqs']:>3}  {r['symbol']:<12}{label}  {r['summary']}")
        lines.append(f"     {' '.join(f'{k}={v}' for k, v in parts.items())}  published {r['first_published_at'][5:16]}")
        flags = json.loads(r["flags"])
        if flags:
            lines.append(f"     note: {'; '.join(flags)}")
        lines.append(f"     {r['link']}")
    if left_out:
        lines.append("\nLeft out: " + ", ".join(f"{n} {why}" for why, n in sorted(left_out.items())))
    return "\n".join(lines)


def premarket(store: Store, universe: Universe, limit: int, collect: bool) -> str:
    api_key = config.secret("ARCHITECT_API_KEY")
    if collect:
        Collector(store, universe).run(threading.Event(), once=True)
    now = datetime.now(IST)
    since = upstox.news_start(now, trading_holidays())
    analyser = Analyser(store, universe)
    symbols = sorted({c["event"]["symbol"] for c in analyser.candidates(since)})
    if symbols:
        analyser.refresh_financials(now, symbols)
    counts = analyser.analyse(since, now, api_key, limit)
    log.info("analysis: %s", ", ".join(f"{v} {k}" for k, v in counts.items()))
    text = show_watchlist(store, since)
    if counts["waiting"] or counts["failed"]:
        text += f"\nIncomplete: {counts['waiting']} events not analysed yet, {counts['failed']} failed."
    return text


def replay(store: Store, universe: Universe, symbol: str, news: datetime, day: date) -> str:
    if symbol not in universe.stocks:
        raise SystemExit(f"{symbol} is not in the Nifty 500 list")
    opening = datetime(day.year, day.month, day.day, 9, 15, tzinfo=IST)
    times = [opening + timedelta(minutes=m) for m in (5, 10, 15, 30, 45, 60, 90, 120, 180, 240, 300, 360)]
    lines = [f"{symbol}, news at {news:%d %b %H:%M}, session of {day:%d %b}", "       " + monitor.HEADER]
    for when, r in monitor.Watcher(store, universe).replay(symbol, news, times):
        lines.append(f"{when:%H:%M}  " + (monitor.describe(symbol, r) if r else "no data"))
        if r:
            lines.append("       percentiles: " + " ".join(f"{k}={v:.0f}" for k, v in r.percentiles.items()))
    lines += ["\nSetups, assuming confirmed news with a score of 80 and an acceptable spread:"]
    lines += trader.replay_setups(monitor.Watcher(store, universe), symbol, news, day)
    return "\n".join(lines)


def feed_report(data_dir: Path, day: date | None, compare: bool) -> str:
    path = data_dir / "feed.sqlite"
    if not path.exists():
        return "The WebSocket feed has not recorded anything yet."
    store = FeedStore(path)
    try:
        if compare:
            wscompare.compare(store, day or datetime.now(IST).date(), threading.Event())
        return wscompare.report(store, day)
    finally:
        store.close()


COMMANDS = (
    "run", "once", "report", "financials", "premarket", "monitor", "replay", "start", "results", "telegram", "feed",
)  # fmt: skip


def main() -> int:
    parser = argparse.ArgumentParser(prog="newstrade", description=__doc__)
    parser.add_argument("command", choices=COMMANDS)
    parser.add_argument("--data-dir", type=Path, default=Path("data"))
    parser.add_argument("--limit", type=int, default=100, help="most events to send to the LLM in one run")
    parser.add_argument("--no-collect", action="store_true", help="premarket: use the news already stored")
    parser.add_argument("--symbol", help="replay: NSE symbol")
    parser.add_argument("--news", type=datetime.fromisoformat, help="replay: news time, such as 2026-12-26T17:00")
    parser.add_argument("--day", type=date.fromisoformat, help="replay, feed: session, such as 2026-12-28")
    parser.add_argument("--compare", action="store_true", help="feed: check the day against REST now")
    parser.add_argument("--run", help="results: rules version to report; default is the current one")
    args = parser.parse_args()
    if args.command == "replay" and not (args.symbol and args.news and args.day):
        parser.error("replay needs --symbol, --news and --day")
    config.load_env()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    if args.command == "telegram":
        print(alerts.setup())
        return 0
    if args.command == "feed":
        print(feed_report(args.data_dir, args.day, args.compare))
        return 0
    store = Store(args.data_dir / "newstrade.sqlite")
    try:
        if args.command == "report":
            print(report(store))
            print("\nWebSocket feed: see `newstrade feed`.")
            return 0
        stop = threading.Event()
        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, lambda *_: stop.set())
        if args.command == "start":
            lock = service.only_one(args.data_dir)
            service.stay_awake()
            service.run(args.data_dir, load_universe, trading_holidays, stop)
            lock.close()
            return 0
        universe = load_universe(args.data_dir)
        if args.command == "financials":
            checked, failed = Analyser(store, universe).refresh_financials(datetime.now(IST))
            total, have = store.db.execute("SELECT COUNT(*), COUNT(revenue) FROM financials").fetchone()
            print(f"checked {checked}, failed {failed}; revenue on record for {have} of {total} stocks")
            return 0
        if args.command == "premarket":
            print(premarket(store, universe, args.limit, not args.no_collect))
            return 0
        if args.command == "monitor":
            since = upstox.news_start(datetime.now(IST), trading_holidays())
            monitor.run(store, universe, since, stop)
            return 0
        if args.command == "results":
            now = datetime.now(IST)
            since = upstox.news_start(now, trading_holidays())
            trader.Trader(store, monitor.Watcher(store, universe), since, None, alerts.Alerts()).settle_earlier(now.date())
            print(trader.results(store, args.run or run_id()))
            return 0
        if args.command == "replay":
            print(replay(store, universe, args.symbol.upper(), args.news.replace(tzinfo=IST), args.day))
            return 0
        Collector(store, universe).run(stop, once=args.command == "once")
        return 0
    finally:
        store.close()


if __name__ == "__main__":
    raise SystemExit(main())
