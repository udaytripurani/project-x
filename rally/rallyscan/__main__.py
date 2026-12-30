"""Commands: load, replay, start, results."""

from __future__ import annotations

import argparse
import fcntl
import logging
import signal
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta

from newstrade import config, upstox
from newstrade.alerts import Alerts
from newstrade.feeds import IST
from newstrade.market import SESSION_MINUTES, minute_of
from newstrade.universe import Universe

from rallyscan import agent, reasons, replay, scan, settings
from rallyscan.book import Book, table
from rallyscan.detect import Rally
from rallyscan.history import INDEX, History


def load_universe() -> Universe:
    """newstrade's stock list, as it last downloaded it."""
    return Universe.from_csv(settings.NEWS_DATA / "nifty500.csv", settings.NEWS_DATA / "all_equities.csv")


def load(history: History, universe: Universe) -> str:
    now, stocks = datetime.now(IST), [*universe.stocks.values(), INDEX]
    failed = history.load(stocks, now.date(), closes=True, pause=0.05)
    if scan.trading_day(now.date(), upstox.nse_holidays()) and minute_of(now) >= SESSION_MINUTES + 5:
        failed += history.load_finished_day(stocks, now.date())
    days = history.days()
    return f"{len(days)} sessions stored, {days[0]} to {days[-1]}; {failed} requests failed" if days else "nothing stored"


def show_replay(history: History, universe: Universe, only: date | None) -> str:
    days = [only] if only else history.days()[settings.MIN_VOLUME_DAYS :]
    rows = replay.run(history, list(universe.stocks), days)
    lines = []
    if only:
        opening = datetime(only.year, only.month, only.day, 9, 15, tzinfo=IST)
        since = upstox.news_start(opening, upstox.nse_holidays())
    for r in rows:
        at = datetime(r["day"].year, r["day"].month, r["day"].day, 9, 15, tzinfo=IST) + timedelta(minutes=r["minute"])
        note = ""
        if only:  # newstrade's stored news covers recent days only
            reason = reasons.best(reasons.stored(settings.NEWS_DATA / "newstrade.sqlite", r["symbol"], since, at))
            r["first_kind"], note = reason.kind, f"  {reason.kind}: {reason.text[:70]}"
        result = f"{r['net_r']:+.2f}R" if r["net_r"] is not None else "-"
        lines.append(
            f"{at:%d %b %H:%M}  {r['symbol']:<12}{r['rally'].price:>10.2f}{r['rally'].move_pct:>+6.1f}%"
            f"{r['rally'].volume_ratio:>6.1f}x  {r['status']:<9}{result:>7}{note}"
        )
    return "\n".join([*(lines if only else []), f"\nReplay of {len(days)} sessions, rules {settings.rules()}",
                      table(rows, "first_kind", ("news", "talk", "none"))])


def new_agent() -> agent.Agent:
    return agent.Agent(settings.DATA / "rally.sqlite", settings.NEWS_DATA / "newstrade.sqlite")


def ask_agent(universe: Universe, symbol: str) -> str:
    if symbol not in universe.stocks:
        return f"{symbol} is not in the Nifty 500 list"
    stock, now = universe.stocks[symbol], datetime.now(IST)
    quote = scan.snapshots([scan.stock_key(stock)], now.date()).get(scan.stock_key(stock))
    move = (quote.price / quote.previous_close - 1) * 100 if quote else 0.0
    since = upstox.news_start(now.replace(hour=9, minute=15) if now.hour >= 15 else now, upstox.nse_holidays())
    rally, ai = Rally(0, move, move, 1, 0, 0), new_agent()

    def quick() -> agent.Finding:
        found, _ = reasons.candidates(stock, universe, settings.NEWS_DATA / "newstrade.sqlite", since, now)
        return ai.judge(None, stock, rally, found, since, now)

    lines = []
    with ThreadPoolExecutor(2) as pool:
        jobs = {"Quick check": pool.submit(quick), "Web search": pool.submit(ai.investigate, None, stock, rally, since, now)}
        for name, job in jobs.items():
            f = job.result()
            lines += [f"== {name}", agent.text(symbol, f), f"Steps: {'; '.join(f.steps) or '-'}", "Articles seen:"]
            lines += [
                f"{n}. [{r.published_at:%d %b %H:%M}] {r.publisher}: {r.title}" if r.published_at else f"{n}. [no date] {r.publisher}: {r.title}"
                for n, r in enumerate(f.articles, 1)
            ] + [""]
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(prog="rallyscan", description="Paper-only rally scanner. Places no orders.")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("load", help="fetch about a month of candles for replays")
    p = commands.add_parser("replay", help="run the rules over stored sessions")
    p.add_argument("--day", type=date.fromisoformat, help="one day, listing every alert")
    p = commands.add_parser("start", help="scan every trading day until stopped")
    p.add_argument("--telegram", action="store_true", help="also send rallies with a confirmed reason to newstrade's Telegram chat")
    p = commands.add_parser("news", help="run both news checks on one stock now")
    p.add_argument("symbol")
    commands.add_parser("results", help="paper results so far")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    config.load_env(settings.ROOT / ".env")
    settings.DATA.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(settings.DATA / "rally.sqlite", timeout=30)
    history, book = History(db), Book(db)
    if args.command == "load":
        print(load(history, load_universe()))
    elif args.command == "replay":
        print(show_replay(history, load_universe(), args.day))
    elif args.command == "news":
        print(ask_agent(load_universe(), args.symbol.upper()))
    elif args.command == "results":
        print(book.results())
    else:
        config.secret("ARCHITECT_API_KEY")  # without the AI no reason can be confirmed, so nothing would be sent
        lock = open(settings.DATA / "rally.lock", "w")  # noqa: SIM115 - held while running
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise SystemExit("the rally scanner is already running") from None
        stop = threading.Event()
        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, lambda *_: stop.set())
        alerts = Alerts()
        if not args.telegram:
            alerts.token = ""  # print only
        logging.info("rally scanner started, paper only, rules %s", settings.rules())
        try:
            scan.run(load_universe, history, book, alerts, stop, new_agent())
        finally:
            alerts.close()
    db.close()


if __name__ == "__main__":
    main()
