"""Command line: collect news continuously, once, or report on what was collected."""

from __future__ import annotations

import argparse
import logging
import signal
import statistics
import threading
import time
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from datetime import datetime
from pathlib import Path

import requests

from newstrade.feeds import IST, USER_AGENT, FetchResult, fetch
from newstrade.sources import SOURCES, Source
from newstrade.store import Store
from newstrade.universe import ALL_EQUITIES_URL, NIFTY500_URL, Universe

log = logging.getLogger("newstrade")
FAILURES_BEFORE_WARNING = 3


def load_universe(data_dir: Path) -> Universe:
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


class Collector:
    def __init__(self, store: Store, universe: Universe, sources: tuple[Source, ...] = SOURCES):
        self.store, self.universe, self.sources = store, universe, sources
        self.failures = dict.fromkeys((s.name for s in sources), 0)

    def handle(self, result: FetchResult) -> None:
        name = result.source.name
        new = self.store.save(result, self.universe)
        if result.status == "failed":
            self.failures[name] += 1
            level = logging.WARNING if self.failures[name] == FAILURES_BEFORE_WARNING else logging.INFO
            log.log(level, "%s failed (%d in a row): %s", name, self.failures[name], result.error)
            return
        if self.failures[name] >= FAILURES_BEFORE_WARNING:
            log.warning("%s recovered", name)
        self.failures[name] = 0
        if new:
            mapped = sum(bool(i.symbols) for i in new)
            log.info("%s: %d new, %d on Nifty 500 stocks", name, len(new), mapped)

    def run(self, stop: threading.Event, once: bool = False) -> None:
        """Poll each source on its own schedule. Only this thread touches the database."""
        due = {s: 0.0 for s in self.sources}
        started: dict[Source, float] = {}
        running: dict[Future[FetchResult], Source] = {}
        with ThreadPoolExecutor(max_workers=8) as pool:
            while not stop.is_set():
                now = time.monotonic()
                for source in [s for s, t in due.items() if t <= now]:
                    del due[source]
                    etag, modified = self.store.feed_state(source.name)
                    running[pool.submit(fetch, source, self.universe, etag, modified)] = source
                    started[source] = now
                if not running and once:
                    return
                if running:
                    done, _ = wait(running, timeout=1, return_when=FIRST_COMPLETED)
                else:
                    stop.wait(1)
                    done = set()
                for future in done:
                    source = running.pop(future)
                    self.handle(future.result())
                    # Rescheduled only after finishing, so polls of one source never overlap.
                    if not once:
                        due[source] = started.pop(source) + source.poll_seconds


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
    lines.append("Delay counts only items that appeared while polling was running.")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(prog="newstrade", description=__doc__)
    parser.add_argument("command", choices=("run", "once", "report"))
    parser.add_argument("--data-dir", type=Path, default=Path("data"))
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    store = Store(args.data_dir / "newstrade.sqlite")
    try:
        if args.command == "report":
            print(report(store))
            return 0
        stop = threading.Event()
        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, lambda *_: stop.set())
        universe = load_universe(args.data_dir)
        Collector(store, universe).run(stop, once=args.command == "once")
        return 0
    finally:
        store.close()


if __name__ == "__main__":
    raise SystemExit(main())
