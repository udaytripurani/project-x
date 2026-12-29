"""Poll every news source on its own schedule."""

from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait

from newstrade.alerts import Alerts
from newstrade.feeds import FetchResult, fetch
from newstrade.sources import SOURCES, Source
from newstrade.store import Store
from newstrade.universe import Universe

log = logging.getLogger("newstrade")
FAILURES_BEFORE_WARNING = 3


class Collector:
    def __init__(self, store: Store, universe: Universe, sources: tuple[Source, ...] = SOURCES, alerts: Alerts | None = None):
        self.store, self.universe, self.sources = store, universe, sources
        self.alerts = alerts
        self.failures = dict.fromkeys((s.name for s in sources), 0)

    def handle(self, result: FetchResult) -> None:
        name = result.source.name
        new = self.store.save(result, self.universe)
        if result.status == "failed":
            self.failures[name] += 1
            level = logging.WARNING if self.failures[name] == FAILURES_BEFORE_WARNING else logging.INFO
            log.log(level, "%s failed (%d in a row): %s", name, self.failures[name], result.error)
            if self.alerts and self.failures[name] == FAILURES_BEFORE_WARNING:
                self.alerts.problem(f"feed:{name}", f"feed {name} has failed {FAILURES_BEFORE_WARNING} times in a row")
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
