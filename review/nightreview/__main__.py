"""Commands: run, start, report."""

from __future__ import annotations

import argparse
import fcntl
import logging
import signal
import sqlite3
import threading
from datetime import date, datetime, time, timedelta
from functools import cache
from pathlib import Path

from newstrade import config
from newstrade.feeds import IST
from newstrade.universe import Universe

from nightreview import prices, report, review

log = logging.getLogger("nightreview")
ROOT = Path(__file__).resolve().parents[2]
NEWS_DATA, DATA = ROOT / "data", ROOT / "review" / "data"
READY = time(16, 0)  # newstrade has finished its own day by then
RETRY = timedelta(minutes=30)


def pending(news: sqlite3.Connection, db: sqlite3.Connection, now: datetime) -> list[tuple[date, date]]:
    """Finished trading days not reviewed yet, each with the trading day before it. Starts at the first reaction."""
    first = news.execute("SELECT MIN(substr(measured_at,1,10)) FROM reactions").fetchone()[0]
    if first is None:
        return []
    today = now.date()
    days = prices.sessions(date.fromisoformat(first), today)
    # Today is a trading day if Nifty has candles; Upstox lists it among the daily ones only from tomorrow.
    if now.time() >= READY and prices.minutes(prices.NIFTY, today, today):
        days.append(today)
    done = {r[0] for r in db.execute("SELECT day FROM days")}
    return [(day, before) for before, day in zip(days, days[1:]) if day.isoformat() not in done]


def run(db: sqlite3.Connection, now: datetime, only: date | None = None) -> int:
    news = review.open_news(NEWS_DATA / "newstrade.sqlite")
    try:
        if only:
            db.execute("DELETE FROM days WHERE day=?", (only.isoformat(),))
        jobs = [j for j in pending(news, db, now) if only in (None, j[0])]
        universe = Universe.from_csv(NEWS_DATA / "nifty500.csv", NEWS_DATA / "all_equities.csv")
        for day, before in jobs:
            minutes = cache(lambda key, day=day: prices.minutes(key, day, now.date()))
            moved, no_price = prices.moves(list(universe.stocks.values()), day, now.date())
            if len(no_price) > len(universe.stocks) / 10:
                raise RuntimeError(f"no prices for {len(no_price)} stocks on {day}")
            entries = review.entries(news, universe, day, minutes)
            risers = review.risers(news, day, before, moved)
            review.save(db, day, entries, risers, no_price)
            log.info("%s: %d entries and %d risers reviewed, %d stocks without a price", day, len(entries), len(risers), len(no_price))
        return len(jobs)
    finally:
        news.close()


def start(db: sqlite3.Connection, stop: threading.Event) -> None:
    """Review each day soon after the close. Days missed while the computer was off are caught up."""
    done: date | None = None
    while not stop.is_set():
        now = datetime.now(IST)
        # Before 16:00 the newest finished day is yesterday.
        wanted = now.date() if now.time() >= READY else now.date() - timedelta(days=1)
        wait = timedelta(minutes=1)
        if done != wanted:
            try:
                run(db, now)
                done = wanted
            except Exception:  # noqa: BLE001 - try again later; nothing was saved for the failed day
                log.exception("review failed; trying again in 30 minutes")
                wait = RETRY
        stop.wait(wait.total_seconds())


def main() -> None:
    parser = argparse.ArgumentParser(prog="nightreview", description="What newstrade rejected and missed. Places no orders.")
    commands = parser.add_subparsers(dest="command", required=True)
    p = commands.add_parser("run", help="review every finished day not reviewed yet")
    p.add_argument("--day", type=date.fromisoformat, help="review this day again")
    commands.add_parser("start", help="review every evening until stopped")
    commands.add_parser("report", help="results so far")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    config.load_env(ROOT / ".env")
    DATA.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(DATA / "review.sqlite", timeout=30)
    db.row_factory = sqlite3.Row
    db.executescript(review.SCHEMA)
    try:
        if args.command == "report":
            print(report.text(db))
            return
        lock = open(DATA / "review.lock", "w")  # noqa: SIM115 - held while running
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise SystemExit("the nightly review is already running") from None
        if args.command == "run":
            if not run(db, datetime.now(IST), args.day):
                print("No finished day is waiting for a review.")
            print(report.text(db))
            return
        stop = threading.Event()
        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, lambda *_: stop.set())
        log.info("nightly review started")
        start(db, stop)
    finally:
        db.close()


if __name__ == "__main__":
    main()
