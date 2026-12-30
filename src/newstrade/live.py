"""One trading day: collect, analyse, list, watch and signal."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from datetime import datetime, time, timedelta
from pathlib import Path

from newstrade import config, monitor, surveillance
from newstrade.alerts import Alerts
from newstrade.analysis import Analyser, watchlist
from newstrade.collector import Collector
from newstrade.feeds import IST
from newstrade.market import SESSION_MINUTES, minute_of, stock_key
from newstrade.pricesource import PriceSource
from newstrade.store import Store
from newstrade.trader import Trader, day_summary
from newstrade.universe import Universe

log = logging.getLogger("newstrade")
ANALYSE_EVERY = 120
QUIET_AFTER = timedelta(minutes=60)
LIST_AT = time(9, 0)


def keep_running(name: str, work: Callable[[], None], stop: threading.Event, alerts: Alerts) -> threading.Thread:
    """Run `work` in a thread, reporting and restarting it if it crashes."""

    def loop() -> None:
        while not stop.is_set():
            try:
                work()
                return
            except Exception as exc:  # noqa: BLE001 - report any crash and carry on
                log.exception("%s crashed", name)
                alerts.problem(f"crash:{name}", f"{name} crashed ({type(exc).__name__}) and is restarting")
                stop.wait(30)

    thread = threading.Thread(target=loop, name=name)
    thread.start()
    return thread


def analyse_often(path: Path, universe: Universe, since: datetime, stop: threading.Event, alerts: Alerts) -> None:
    store = Store(path)
    api_key = config.secret("ARCHITECT_API_KEY")
    try:
        analyser = Analyser(store, universe)
        while not stop.is_set():
            now = datetime.now(IST)
            symbols = sorted({c["event"]["symbol"] for c in analyser.candidates(since)})
            if symbols:
                analyser.refresh_financials(now, symbols)
            counts = analyser.analyse(since, now, api_key, config.LLM_DAILY_CALL_LIMIT)
            if counts["analysed"] or counts["failed"]:
                log.info("analysis: %s", ", ".join(f"{v} {k}" for k, v in counts.items()))
            if counts["no_funds"]:
                alerts.problem("funds", "the LLM account has no balance; news is not being analysed")
            elif counts["waiting"]:
                alerts.problem("cap", f"daily LLM limit reached; {counts['waiting']} events are not analysed")
            elif counts["failed"] >= 3:
                alerts.problem("llm", f"the LLM failed on {counts['failed']} events")
            stop.wait(ANALYSE_EVERY)
    finally:
        store.close()


def collect(path: Path, universe: Universe, stop: threading.Event, alerts: Alerts) -> None:
    store = Store(path)
    try:
        Collector(store, universe, alerts=alerts).run(stop)
    finally:
        store.close()


def list_text(store: Store, since: datetime) -> str:
    ranked, _ = watchlist(store, since)
    lines = ["Watchlist (not trade signals)"]
    for r in ranked[:15]:
        label = "confirmed" if r["status"] == "CONFIRMED" else "unconfirmed, watch only"
        when = datetime.fromisoformat(r["first_published_at"])
        lines.append(f"\n{r['symbol']}: {r['nqs']} ({label})\n{r['summary']}\nNews {when:%d %b %H:%M}  {r['link']}")
    if not ranked:
        lines.append("No stocks qualified.")
    return "\n".join(lines)


def check_quiet(store: Store, now: datetime, alerts: Alerts) -> None:
    """Filings arrive all through market hours, so an hour without one means a fault."""
    if minute_of(now) < 60:
        return
    for exchange in ("NSE", "BSE"):
        source = f"{exchange.lower()}_announcements"
        last = store.db.execute("SELECT MAX(first_seen_at) FROM items WHERE source=?", (source,)).fetchone()[0]
        if last is None or now - datetime.fromisoformat(last) > QUIET_AFTER:
            alerts.problem(f"quiet:{exchange}", f"no {exchange} announcement for over an hour")


def run(
    path: Path, universe: Universe, since: datetime, stop: threading.Event, source: PriceSource
) -> None:
    alerts, store = Alerts(), Store(path)
    threads, finished = [], threading.Event()
    try:
        today = datetime.now(IST).date()
        flagged = surveillance.load(today, since.date())
        watcher = monitor.Watcher(store, universe)
        trader = Trader(store, watcher, since, flagged, alerts)
        alerts.send(f"Trading day {today:%d %b}: preparing. Rules version {trader.run}.")
        if flagged is None:
            alerts.problem("surveillance", "NSE surveillance list is unavailable; all signals are blocked")
        trader.settle_earlier(today)
        threads = [
            keep_running("collector", lambda: collect(path, universe, finished, alerts), finished, alerts),
            keep_running("analysis", lambda: analyse_often(path, universe, since, finished, alerts), finished, alerts),
        ]
        shown = ""

        def each_minute(now: datetime) -> None:
            nonlocal shown
            if now.time() >= LIST_AT and (not shown or minute_of(now) < 0):
                text = list_text(store, since)
                if text != shown:
                    shown = text
                    alerts.send(text)
            check_quiet(store, now, alerts)
            if minute_of(now) > 0 and not source.connected():
                alerts.problem("price feed", "the live price feed is down; using REST prices until it is back")
            if trader.surveillance is None and now.minute % 10 == 0:
                trader.surveillance = surveillance.load(today, since.date())

        while not stop.is_set():
            try:
                monitor.run(store, universe, since, stop, watcher, trader, alerts, each_minute, source)
                break
            except Exception as exc:  # noqa: BLE001 - keep the service up through any fault
                log.exception("monitor crashed")
                alerts.problem("crash:monitor", f"the monitor crashed ({type(exc).__name__}) and is restarting")
                stop.wait(10)

        if not stop.is_set():
            # Redo the day from complete candles, since live ones can be revised.
            symbols = {r[0] for r in store.db.execute("SELECT symbol FROM signals WHERE sent_at LIKE ?", (f"{today}%",))}
            stop.wait(60)
            for symbol in symbols & set(universe.stocks):
                try:
                    watcher.prices.load_today(stock_key(universe.stocks[symbol]))
                except Exception as exc:  # noqa: BLE001 - the stored candles still give a result
                    log.warning("final prices for %s failed: %s", symbol, type(exc).__name__)
            trader.settle_day(today, SESSION_MINUTES, again=True)
            alerts.send(day_summary(store, today))
    finally:
        finished.set()
        for thread in threads:
            thread.join()
        store.close()
        alerts.close()

