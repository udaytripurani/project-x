"""The single switch: out-of-hours collection and the trading day, every day, until stopped."""

from __future__ import annotations

import fcntl
import logging
import os
import shutil
import subprocess
import sys
import threading
from collections.abc import Callable
from datetime import date, datetime, time, timedelta
from pathlib import Path

from newstrade import live, upstox, wsfeed
from newstrade.alerts import Alerts
from newstrade.collector import Collector
from newstrade.feeds import IST
from newstrade.pricesource import PriceSource
from newstrade.store import Store
from newstrade.universe import Universe

log = logging.getLogger("newstrade")
DAY_START, DAY_END = time(8, 0), time(15, 30)
# NSE's filings feed appears to clear at midnight, hence 23:55.
COLLECT_AT = (time(3, 0), time(6, 0), time(18, 0), time(21, 0), time(23, 55))


def last_slot(now: datetime) -> datetime:
    """The latest collection time that has passed."""
    slots = [datetime.combine(now.date() - timedelta(days=d), t, IST) for d in (0, 1) for t in COLLECT_AT]
    return max(s for s in slots if s <= now)


def next_step(now: datetime, holidays: set[date], collected: datetime | None, day_done: date | None) -> str:
    """What to do now: "day", "collect" or "wait"."""
    trading = now.weekday() < 5 and now.date() not in holidays
    if trading and DAY_START <= now.time() < DAY_END and day_done != now.date():
        return "day"
    # A run missed while the computer slept happens as soon as it wakes.
    return "collect" if collected is None or collected < last_slot(now) else "wait"


def only_one(data_dir: Path):
    """Hold a lock for as long as this process lives, so two copies cannot send the same signal."""
    data_dir.mkdir(parents=True, exist_ok=True)
    handle = open(data_dir / "newstrade.lock", "w")  # noqa: SIM115 - kept open on purpose
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        raise SystemExit("newstrade is already running.") from None
    return handle


def stay_awake() -> None:
    """Stop a Mac from sleeping while this runs. Closing the lid still puts it to sleep."""
    if sys.platform == "darwin" and shutil.which("caffeinate"):
        subprocess.Popen(["caffeinate", "-i", "-w", str(os.getpid())])


def start_feed(feed: wsfeed.Feed | None, universe: Universe, today: date) -> PriceSource | None:
    """Start the WebSocket feed for the day. Returns it only if signals are to read it."""
    if feed is None:
        return None
    try:
        feed.watch(wsfeed.keys_for(universe), today)
        return PriceSource(feed) if wsfeed.mode() == "live" else None
    except Exception as exc:  # noqa: BLE001 - the day goes ahead without it
        log.error("WebSocket feed not started: %s", type(exc).__name__)
        return None


def run(
    data_dir: Path,
    load_universe: Callable[[Path], Universe],
    load_holidays: Callable[[], set[date]],
    stop: threading.Event,
) -> None:
    path = data_dir / "newstrade.sqlite"
    alerts = Alerts()
    alerts.send("Started. Collecting news day and night; signals on trading days from 9:15. No orders are placed.")
    collected = day_done = known = None
    holidays: set[date] = set()
    feed = None
    if wsfeed.mode() != "off":
        feed = wsfeed.Feed(data_dir / "feed.sqlite", stop)
        feed.start()
    try:
        while not stop.is_set():
            now = datetime.now(IST)
            try:
                if known != now.date():
                    holidays, known = load_holidays(), now.date()
                step = next_step(now, holidays, collected, day_done)
                if step == "day":
                    universe = load_universe(data_dir)
                    source = start_feed(feed, universe, now.date())
                    live.run(path, universe, upstox.news_start(now, holidays), stop, source)
                    if datetime.now(IST).time() >= DAY_END:
                        day_done = now.date()
                elif step == "collect":
                    log.info("collecting news")
                    store = Store(path)
                    try:
                        Collector(store, load_universe(data_dir), alerts=alerts).run(stop, once=True)
                    finally:
                        store.close()
                    collected = now
                    log.info("collection finished")
            except Exception as exc:  # noqa: BLE001 - the switch stays on through any fault
                log.exception("service step failed")
                alerts.problem("service", f"{type(exc).__name__} in the service; trying again in a minute")
                stop.wait(60)
            stop.wait(20)
    finally:
        if feed and stop.is_set():
            feed.join(5)
        alerts.close()
