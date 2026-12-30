"""Live prices over Upstox's Market Data Feed V3 WebSocket.

Runs in its own threads and writes only to its own database, so a fault here cannot reach the
live path. PRICE_FEED in .env says what it is used for:

- shadow (default): record candles and compare them with REST after the close;
- live: signals read its candles first and REST fills whatever it lacks (see pricesource.py);
- off: do not connect.

Documentation: https://upstox.com/developer/api-documentation/v3/get-market-data-feed
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import random
import threading
import time
from collections import Counter
from collections.abc import Callable
from datetime import date, datetime
from pathlib import Path

import requests

from newstrade import market, upstox
from newstrade.feeds import IST
from newstrade.market import OPEN_MINUTE, SESSION_MINUTES
from newstrade.universe import Universe
from newstrade.wscandles import GRACE_MS, Bar, Book, Ohlc, Tick
from newstrade.wsstore import FeedStore

log = logging.getLogger("newstrade")

MAX_KEYS = 2000  # Upstox's limit for Full mode on its own
START_MINUTE = -20  # 8:55, to be connected before the 9:00 pre-open session
AFTER_MINUTES = 6  # stay on after the close: the last candle comes with the next trade
SILENT_SECONDS = 15  # Upstox pings every 5 seconds, so silence this long means a dead connection
STALLED_SECONDS = 30  # pings but no prices during the session
SNAPSHOT_SECONDS = 10  # every instrument should have sent its first price by then
QUIET_SECONDS = 180  # an instrument silent this long in the session is subscribed again
CONNECT_SECONDS = 10
RETRIES = (1, 2, 5, 10, 15)  # seconds between connection attempts
REFUSED_SECONDS = 300  # after a 401 or 403, which a quick retry will not fix
SAVE_SECONDS = 5
REPAIR_SECOND = 25  # when in the minute to use REST: the live path does its work in the first 20 seconds
QUICK_SECOND = 3  # when the engine reads candles (monitor.SETTLE_SECONDS)
QUICK_KEYS = 500  # one request, so the live path is not held up
AUTHORISE = "/v3/feed/market-data-feed/authorize"


def mode() -> str:
    value = os.environ.get("PRICE_FEED", "shadow").strip().lower()
    if value not in ("shadow", "live", "off"):
        log.error("PRICE_FEED must be shadow, live or off; using shadow")
        return "shadow"
    return value


def keys_for(universe: Universe) -> list[str]:
    """Every instrument the engine can read: all stocks, their sector indices and Nifty."""
    stocks = universe.stocks.values()
    return sorted({market.stock_key(s) for s in stocks} | {market.sector_key(s) for s in stocks} | {market.NIFTY})


def connect():
    """Open an authorised socket. The address holds a one-time code: never log it."""
    import websocket  # here, so that a missing package stops the feed and not the engine

    address = upstox.get(AUTHORISE)["data"]["authorized_redirect_uri"]
    ws = websocket.create_connection(address, timeout=CONNECT_SECONDS)
    ws.settimeout(1)  # so the reader looks at the clock at least once a second
    return ws


def request(method: str, keys: list[str]) -> bytes:
    return json.dumps(
        {"guid": f"{random.getrandbits(64):x}", "method": method, "data": {"mode": "full", "instrumentKeys": keys}}
    ).encode()


def decode(data: bytes) -> tuple[bool, int, dict[str, Tick]]:
    """(whether this is a snapshot, time Upstox sent it, prices by instrument)."""
    from newstrade import upstox_feed_pb2

    message = upstox_feed_pb2.FeedResponse.FromString(data)
    found = {}
    for key, feed in message.feeds.items():
        kind = feed.fullFeed.WhichOneof("FullFeedUnion")
        if kind is None:
            continue
        full = getattr(feed.fullFeed, kind)
        stock = kind == "marketFF"
        minute_ms, finished = 0, None
        for o in full.marketOHLC.ohlc:
            if o.interval == "I1":
                minute_ms, finished = o.ts, Ohlc(o.open, o.high, o.low, o.close, o.vol)
        best = full.marketLevel.bidAskQuote[0] if stock and full.marketLevel.bidAskQuote else None
        found[key] = Tick(
            full.ltpc.ltp, full.ltpc.ltt, full.ltpc.ltq, full.vtt if stock else None, minute_ms, finished,
            best.bidP or None if best else None, best.askP or None if best else None, full.atp or None if stock else None,
        )  # fmt: skip
    return message.type == upstox_feed_pb2.initial_feed, message.currentTs, found


def bucket(ms: float) -> str:
    """Times are counted in steps, so a day of them takes no memory: 10 ms at first, then 100 ms, then 1 s."""
    step = 10 if ms < 1000 else 100 if ms < 10_000 else 1000
    return str(int(ms // step * step))


class Feed:
    def __init__(
        self,
        path: Path,
        stop: threading.Event,
        minutes: int = SESSION_MINUTES,
        connect: Callable = connect,
        clock: Callable[[], float] = time.time,
    ):
        self.path, self.stop, self.minutes, self._connect, self._clock = path, stop, minutes, connect, clock
        self.books: dict[str, Book] = {}
        self.day: date | None = None
        self.open_ms = 0
        self.connected = False
        self._lock = threading.Lock()  # guards the books and the counts
        self._keys: list[str] = []
        self._heard: dict[str, float] = {}
        self._asked: dict[str, float] = {}  # instruments subscribed again, and when
        self._priced: set[str] = set()
        self._last_frame = self._last_price = 0.0
        self._skew: float | None = None  # exchange clock minus ours, in ms
        self._closed = -1
        self._events: list[tuple[str, str, str]] = []
        self._reset_counts()
        self._thread: threading.Thread | None = None
        self._new = threading.Event()  # there are instruments to follow: do not wait for the next round

    def _reset_counts(self) -> None:
        self._count, self._latency, self._fresh, self._best = Counter(), Counter(), Counter(), None

    # Used by the service

    def watch(self, keys: list[str], day: date) -> None:
        """Follow these instruments today. Returns at once."""
        if len(keys) > MAX_KEYS:
            raise ValueError(f"{len(keys)} instruments is over Upstox's limit of {MAX_KEYS}")
        self.day, self._keys = day, list(keys)
        self._new.set()
        self.start()

    def start(self) -> None:
        """Without instruments it only finishes checks left over from earlier days."""
        if self._thread is None:
            # A daemon, so that a stuck feed cannot keep the engine from stopping.
            self._thread = threading.Thread(target=self._forever, name="price-feed", daemon=True)
            self._thread.start()

    def join(self, seconds: float) -> None:
        if self._thread:
            self._thread.join(seconds)

    def _forever(self) -> None:
        from newstrade import wscompare

        while not self.stop.is_set():
            try:
                if self._keys and self.day == datetime.now(IST).date():
                    self.run_day()
                wscompare.run_due(self.path, self.stop)
            except Exception as exc:  # noqa: BLE001 - never let a fault here reach the engine
                # Only the type: a message could hold the socket address.
                log.error("price feed failed: %s; trying again", type(exc).__name__)
                self.stop.wait(30)
            for _ in range(20):
                if self.stop.is_set() or self._new.wait(1):
                    break
            self._new.clear()

    # Times

    def now_ms(self) -> int:
        """The exchange's clock, judged from its fastest message in the last minute or so."""
        return int(self._clock() * 1000 + (self._skew or 0))

    def minute(self) -> int:
        return (self.now_ms() - self.open_ms) // 60_000

    def in_session(self) -> bool:
        return 0 <= self.minute() < self.minutes

    # One day

    def run_day(self) -> None:
        keys, midnight = self._keys, datetime.combine(self.day, datetime.min.time(), IST)
        self.open_ms = int(midnight.timestamp() * 1000) + OPEN_MINUTE * 60_000
        while self.minute() < START_MINUTE:
            if self.stop.wait(5):
                return
        if self.minute() >= self.minutes:
            return
        with self._lock:
            self.books = {k: Book(self.open_ms, self.minutes) for k in keys}
            self._closed = self.minute() - 1
        finished = threading.Event()
        worker = threading.Thread(target=self._work, args=(finished, keys), name="price-feed-saver", daemon=True)
        worker.start()
        failures = 0
        try:
            while not self._over():
                began, wait = self._clock(), 0.0
                try:
                    self._follow(keys)
                    reason = "finished"
                except Exception as exc:  # noqa: BLE001 - whatever broke, connect again
                    reason = type(exc).__name__ + (f" ({exc})" if isinstance(exc, Stalled) else "")
                    status = getattr(exc, "status_code", None) or getattr(getattr(exc, "response", None), "status_code", None)
                    if status:
                        reason += f" HTTP {status}"
                    failures = 0 if self._clock() - began > 60 else failures + 1
                    wait = REFUSED_SECONDS if status in (401, 403) else RETRIES[min(failures, len(RETRIES)) - 1]
                    if failures == 0:
                        wait = RETRIES[0]
                if not self._over():
                    self._lost(reason)
                    log.warning("price feed lost: %s; connecting again in %d s", reason, wait)
                    self.stop.wait(wait + random.random() / 2)
        finally:
            self.connected = False
            finished.set()
            worker.join(15)

    def _over(self) -> bool:
        return self.stop.is_set() or self.minute() >= self.minutes + AFTER_MINUTES

    def _lost(self, reason: str) -> None:
        with self._lock:
            was, self.connected = self.connected, False
            for book in self.books.values():
                book.lost()
            self._count["disconnects" if was else "failed_connections"] += 1
        self._note("lost" if was else "failed", reason)

    def _note(self, kind: str, detail: str) -> None:
        self._events.append((datetime.now(IST).isoformat(timespec="milliseconds"), kind, detail))

    def _follow(self, keys: list[str]) -> None:
        """One connection, from subscribing until it ends or breaks."""
        import websocket

        ws = self._connect()
        try:
            started = checked = self._last_frame = self._last_price = self._clock()
            self._priced, self._asked, self._heard = set(), {}, dict.fromkeys(keys, started)
            tries = 0
            ws.send_binary(request("sub", keys))
            while not self._over():
                try:
                    code, data = ws.recv_data(control_frame=True)  # this also answers pings
                except websocket.WebSocketTimeoutException:
                    code = None
                now = self._clock()
                if code == websocket.ABNF.OPCODE_CLOSE:
                    raise Stalled("closed by Upstox")
                if code is not None:
                    self._last_frame = now
                if code == websocket.ABNF.OPCODE_BINARY:
                    self._message(data, now)
                    if not self.connected and self._priced:
                        self.connected = True
                        self._note("connected", f"{len(self._priced)} of {len(keys)} instruments in the first snapshot")
                        log.info("price feed connected: %d of %d instruments", len(self._priced), len(keys))
                if now - self._last_frame > SILENT_SECONDS:
                    raise Stalled("nothing received")
                if self.in_session() and now - self._last_price > STALLED_SECONDS:
                    raise Stalled("pings but no prices")
                if now - checked >= 1:
                    checked = now
                    if tries < 3 and now - started > SNAPSHOT_SECONDS * (tries + 1):
                        tries += 1
                        if missing := [k for k in keys if k not in self._priced]:
                            # Upstox accepts an unknown key without an error and sends it a price of zero.
                            self._note("no_price", f"{len(missing)}: {', '.join(missing[:10])}")
                            log.warning("price feed: no price for %d instruments; subscribing again", len(missing))
                            self._again(ws, missing, now)
                    self._wake_quiet(ws, now)
        finally:
            with contextlib.suppress(Exception):
                ws.close(timeout=1)

    def _again(self, ws, keys: list[str], now: float) -> None:
        """Subscribe again. Upstox ignores a repeated "sub", so unsubscribe first; that brings a new snapshot."""
        self._asked.update(dict.fromkeys(keys, now))
        ws.send_binary(request("unsub", keys))
        ws.send_binary(request("sub", keys))
        self._count["resubscribed"] += len(keys)

    def _wake_quiet(self, ws, now: float) -> None:
        if not self.in_session():
            return
        quiet = [
            k for k, heard in self._heard.items()
            if now - heard > QUIET_SECONDS and now - self._asked.get(k, 0) > 3 * QUIET_SECONDS and k in self._priced
        ]  # fmt: skip
        if quiet:
            self._again(ws, quiet, now)

    def _message(self, data: bytes, now: float) -> None:
        try:
            snapshot, sent_ms, ticks = decode(data)
        except ImportError:
            raise
        except Exception:  # noqa: BLE001 - one bad message is not worth a reconnect
            self._count["unreadable"] += 1
            return
        late = now * 1000 - sent_ms
        with self._lock:
            self._best = -late if self._best is None else max(self._best, -late)
            self._skew = self._best if self._skew is None else max(self._skew, self._best)
            self._count["messages"] += 1
            self._latency[bucket(late)] += 1
            if ticks:
                self._last_price = now
            for key, tick in ticks.items():
                book = self.books.get(key)
                if book is None:
                    self._count["unknown"] += 1
                    continue
                before = book.last
                if snapshot and key in self._asked and before and tick.traded_ms > before.traded_ms:
                    # It had traded and we were not told, so its candles have a hole.
                    self._count["missed_updates"] += 1
                    book.lost()
                book.update(tick, sent_ms, self._count)
                self._count["ticks"] += 1
                self._heard[key] = now
                if tick.price > 0:
                    self._priced.add(key)
                if not snapshot and before and tick.traded_ms > before.traded_ms:
                    self._fresh[bucket(now * 1000 - tick.traded_ms)] += 1

    # Saving, in the second thread

    def _work(self, finished: threading.Event, keys: list[str]) -> None:
        store = saved = None
        counted, repaired, quick = self.minute(), None, self.minute()
        while True:
            last = finished.wait(0.5)
            try:
                if store is None:
                    store = FeedStore(self.path)
                    store.begin(self.day, self.minutes, keys)
                minute, second = self.minute(), (self.now_ms() - self.open_ms) // 1000 % 60
                with self._lock:
                    self._close_due()
                if minute != counted or last:
                    self._save_minute(store, counted)
                    counted = minute
                if last or saved is None or self._clock() - saved >= SAVE_SECONDS:
                    saved = self._clock()
                    self._save(store, minute)
                if QUICK_SECOND <= second < QUICK_SECOND + 5 and quick != minute and not last:
                    quick = minute
                    self._read_quick(store, minute - 1, keys)
                if second >= REPAIR_SECOND and repaired != minute and not last:
                    repaired = minute
                    self._repair(minute - 1)
            except Exception as exc:  # noqa: BLE001 - keep saving whatever can be saved
                log.error("price feed could not save: %s", type(exc).__name__)
                if not last:
                    finished.wait(5)
            if last:
                if store:
                    store.close()
                return

    def _close_due(self) -> None:
        newest = (self.now_ms() - GRACE_MS - self.open_ms) // 60_000 - 1
        while self._closed < newest:
            self._closed += 1
            if 0 <= self._closed < self.minutes:
                for book in self.books.values():
                    book.close(self._closed)

    def _save(self, store: FeedStore, minute: int) -> None:
        with self._lock:
            changed = {k: bars for k, b in self.books.items() if (bars := b.take_changes(minute))}
        store.save(self.day, changed)
        while self._events:
            store.event(*self._events[0])
            self._events.pop(0)

    def _save_minute(self, store: FeedStore, minute: int) -> None:
        now = self._clock()
        with self._lock:
            counts, latency, fresh = self._count, self._latency, self._fresh
            # Let the clock estimate follow a slow drift, one minute at a time.
            self._skew = self._best if self._best is not None else self._skew
            self._reset_counts()
            whole = self.connected and not counts["disconnects"]
            silent = sum(now - heard > 60 for heard in self._heard.values())
        store.save_minute(self.day, minute, whole, silent, counts, latency, fresh)
        if minute % 10 == 0:
            log.info(
                "price feed: %d updates last minute, median latency %s ms, %d instruments silent, %d dropped",
                counts["ticks"], quantile(latency, 0.5), silent, dropped(counts),
            )  # fmt: skip

    def _read_quick(self, store: FeedStore, minute: int, keys: list[str]) -> None:
        """Record what REST would give the engine now, to test the fallback of pricesource.py as well."""
        if not 0 <= minute < self.minutes or mode() != "shadow":
            return
        asked = sorted(keys, key=lambda k: "_INDEX|" not in k)[:QUICK_KEYS]  # indices first: there are few
        try:
            found = market.last_minutes(asked)
        except (requests.RequestException, RuntimeError, KeyError, ValueError) as exc:
            log.warning("price feed could not read quick REST candles: %s", type(exc).__name__)
            return
        start = self.open_ms + minute * 60_000
        store.save_quick(self.day, minute, {k: found.get(k, {}).get(start) for k in asked})

    def _repair(self, minute: int) -> None:
        """Fill the last minute from REST where a break in the connection left a hole."""
        if not 0 <= minute < self.minutes:
            return
        with self._lock:
            holes = [k for k, b in self.books.items() if not _usable(b, minute)]
        if not holes:
            return
        try:
            found = market.last_minutes(holes)
        except (requests.RequestException, RuntimeError, KeyError, ValueError) as exc:
            log.warning("price feed could not repair from REST: %s", type(exc).__name__)
            return
        start = self.open_ms + minute * 60_000
        with self._lock:
            for key, by_start in found.items():
                if start in by_start and key in self.books:
                    self.books[key].settle(minute, by_start[start], self.now_ms(), "rest", self._count)
                    self._count["repaired"] += 1

    # Used by pricesource.py

    def healthy(self) -> bool:
        return self.connected and self._clock() - self._last_frame < SILENT_SECONDS

    def bars(self, key: str) -> dict[int, Bar]:
        """Finished candles of the last few minutes that have no hole."""
        with self._lock:
            self._close_due()
            book = self.books.get(key)
            return {m: b for m, b in book.bars.items() if m <= self._closed and _usable(book, m)} if book else {}

    def quote(self, key: str) -> market.Quote | None:
        """The latest price. Circuit limits are not in this feed."""
        with self._lock:
            book = self.books.get(key)
            if not self.healthy() or book is None or book.last is None or book.watched_from is None:
                return None
            t = book.last
            traded = datetime.fromtimestamp(t.traded_ms / 1000, IST)
            return market.Quote(t.price, t.bid, t.ask, t.day_volume or 0, t.vwap, None, None, traded)


class Stalled(ConnectionError):
    """The connection is open but useless, or was closed politely."""


def _usable(book: Book, minute: int) -> bool:
    bar = book.bars.get(minute)
    if bar is not None:
        return bar.final is not None or bar.whole
    return book.watched_from is not None and book.watched_from <= book.end(minute) - 60_000


def quantile(counts: Counter | dict, share: float) -> int | None:
    total, seen = sum(counts.values()), 0
    for value in sorted(counts, key=int):
        seen += counts[value]
        if seen >= share * total:
            return int(value)
    return None


def dropped(counts: Counter | dict) -> int:
    """Messages or prices received but not used. Upstox numbers no messages, so ones never sent cannot be counted."""
    return sum(counts.get(k, 0) for k in ("unreadable", "rejected", "late", "unknown"))
