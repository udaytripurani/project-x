"""The live scanner: one look at every stock just after each minute ends."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta

import requests
from newstrade import upstox
from newstrade.alerts import Alerts
from newstrade.feeds import IST
from newstrade.market import NIFTY, SESSION_MINUTES, minute_of, stock_key
from newstrade.universe import Stock, Universe

from rallyscan import agent, reasons, settings
from rallyscan.book import Book, table
from rallyscan.detect import Rally, Snapshot, check
from rallyscan.history import History, today_candles

log = logging.getLogger("rallyscan")
PREPARE_AT = time(8, 20)
QUOTES_PER_CALL = 500
SETTLE_EVERY = 5  # minutes
FAILURES_BEFORE_WARNING = 3
CHECKS_AT_ONCE = 4


def snapshots(keys: list[str], today: date) -> dict[str, Snapshot]:
    """Current state of each instrument. Those that have not traded today are left out."""
    found = {}
    for i in range(0, len(keys), QUOTES_PER_CALL):
        data = upstox.get("/v2/market-quote/quotes", {"instrument_key": ",".join(keys[i : i + QUOTES_PER_CALL])})
        for q in (data.get("data") or {}).values():
            key, price = q["instrument_token"], q.get("last_price")
            traded = int(q.get("last_trade_time") or 0)
            fresh = traded and datetime.fromtimestamp(traded / 1000, IST).date() == today
            if not price or q.get("net_change") is None or not (fresh or key == NIFTY):
                continue
            found[key] = Snapshot(
                price, price - q["net_change"], (q.get("ohlc") or {}).get("high") or price, q.get("volume") or 0,
                q.get("average_price"), q.get("upper_circuit_limit"),
            )  # fmt: skip
    return found


@dataclass
class Case:
    """A rally whose reason is being looked for."""

    id: int
    stock: Stock
    rally: Rally
    at: datetime
    seen: set[str] = field(default_factory=set)  # links the AI has already judged in the quick check
    running: int = 0
    web_due: bool = True
    due: datetime | None = None  # when to look again
    sent: bool = False


def message(c: Case, f: agent.Finding, now: datetime, price: float) -> str:
    r = c.rally
    by = {"quick": "quick news check", "web": "AI web search"}[f.source]
    return "\n".join(
        [
            f"RALLY WITH A REASON (paper only, not a buy signal): {c.stock.symbol}",
            c.stock.name,
            f"Reason: {f.summary}",
            f"News score {f.score}/100, {f.category.replace('_', ' ')}, {f.status.lower().replace('_', ' ')}, "
            f"published {datetime.fromisoformat(f.published_at):%d %b %H:%M}",
            f"Rally seen {c.at:%H:%M} at {r.price:.2f}: {r.move_pct:+.1f}% today, {r.vs_nifty:+.1f}% against Nifty, "
            f"volume {r.volume_ratio:.1f}x usual",
            f"Now {now:%H:%M}, price {price:.2f}",
            f"Found by {by}, checked by AI",
            f.link,
        ]
    )


class Scanner:
    def __init__(self, universe: Universe, history: History, book: Book, alerts: Alerts, since: datetime, today: date,
                 news_agent: agent.Agent):  # fmt: skip
        self.universe, self.history, self.book, self.alerts = universe, history, book, alerts
        self.since, self.today, self.agent = since, today, news_agent
        self.keys = {stock_key(s): s for s in universe.stocks.values()}
        self.usual = {s: history.usual_volume(s, today) for s in universe.stocks}
        self.alerted = {r["symbol"] for r in book.of_day(today)}
        self.prices: dict[str, float] = {}
        # Separate workers, so that neither check waits for the other and the scan waits for neither.
        self.quick_pool, self.web_pool = ThreadPoolExecutor(CHECKS_AT_ONCE), ThreadPoolExecutor(CHECKS_AT_ONCE)
        self.jobs: dict[Future, Case] = {}
        self.cases: list[Case] = []
        for r in book.of_day(today):  # a restart may have cut a check short
            if not r["sent_at"] and r["symbol"] in universe.stocks:
                rally = Rally(r["price"], r["move_pct"], r["vs_nifty"], r["volume_ratio"], 0.0, r["value_crore"])
                at = datetime.fromisoformat(r["at"])
                self.cases.append(Case(r["id"], universe.stocks[r["symbol"]], rally, at, web_due=not book.searched(r["id"]), due=at))

    def look(self, now: datetime) -> list[str]:
        """One scan. Returns the symbols rallying for the first time today."""
        found = snapshots([NIFTY, *self.keys], self.today)
        nifty = found.get(NIFTY)
        nifty_move = (nifty.price / nifty.previous_close - 1) * 100 if nifty else None
        hits = []
        for key, stock in self.keys.items():
            if key not in found:
                continue
            self.prices[stock.symbol] = found[key].price
            if stock.symbol not in self.alerted:
                if rally := check(minute_of(now), found[key], self.usual.get(stock.symbol), nifty_move):
                    hits.append((stock, rally))
        room = settings.MAX_ALERTS_PER_DAY - len(self.alerted)
        hits.sort(key=lambda h: -h[1].volume_ratio)
        if len(hits) > room:
            log.warning("daily limit reached, %d rallies not followed", len(hits) - max(room, 0))
        for stock, rally in hits[: max(room, 0)]:
            case = Case(self.book.add(stock.symbol, rally, now), stock, rally, now)
            self.alerted.add(stock.symbol)
            self.cases.append(case)
            log.info("rally: %s %+.1f%%, volume %.1fx; looking for a reason", stock.symbol, rally.move_pct, rally.volume_ratio)
            self._start(case, now, first=True)
        return [s.symbol for s, _ in hits[: max(room, 0)]]

    def _start(self, c: Case, until: datetime, first: bool) -> None:
        """Both checks at the same moment. Later rounds repeat the web search only if it had failed."""
        c.due = None
        self.jobs[self.quick_pool.submit(self._quick, c, until, first)] = c
        c.running += 1
        if c.web_due:
            c.web_due = False
            self.jobs[self.web_pool.submit(self.agent.investigate, c.id, c.stock, c.rally, self.since, c.at)] = c
            c.running += 1

    def _quick(self, c: Case, until: datetime, first: bool) -> agent.Finding | None:
        # Google only once per rally; it refuses frequent searches.
        found, complete = reasons.candidates(
            c.stock, self.universe, settings.NEWS_DATA / "newstrade.sqlite", self.since, until, first
        )
        fresh = [r for r in found if r.link not in c.seen]
        if not fresh and not first:
            return None  # nothing new to judge
        result = self.agent.judge(c.id, c.stock, c.rally, fresh, self.since, until)
        if not result.failed:
            c.seen |= {r.link for r in fresh}
        if not complete:
            log.info("quick check of %s was incomplete: a news source was unavailable", c.stock.symbol)
        return result

    def collect(self, now: datetime | None = None) -> None:
        """Take in finished checks. The first confirmed reason is sent, and nothing else is."""
        now = now or datetime.now(IST)
        for job in [j for j in self.jobs if j.done()]:
            c = self.jobs.pop(job)
            c.running -= 1
            try:
                f = job.result()
            except Exception as exc:  # noqa: BLE001 - one stock must not stop the others
                log.exception("news check of %s failed", c.stock.symbol)
                f = agent.Finding("none", f"check failed: {type(exc).__name__}", source="quick", failed=True)
            if f:
                self._take(c, f, now)
            if not c.running and not c.sent:
                c.due = now + timedelta(minutes=settings.RECHECK_MINUTES)
        self.cases = [c for c in self.cases if c.running or not c.sent]
        if minute_of(now) <= settings.LAST_MINUTE:
            for c in self.cases:
                if c.due and c.due <= now:
                    self._start(c, now, first=False)

    def _take(self, c: Case, f: agent.Finding, now: datetime) -> None:
        log.info("%s check of %s: %s (%s) %s", f.source, c.stock.symbol, f.verdict, f.status, f.summary)
        self.book.explain(c.id, f)
        if f.failed:  # otherwise silence would look like "no reason"
            c.web_due |= f.source == "web"
            self.alerts.problem(f"rally-news-{f.status}", f"rally news check failed for {c.stock.symbol}: {f.status}")
        elif f.verdict == "reason" and not c.sent:
            c.sent = True
            price = self.prices.get(c.stock.symbol, c.rally.price)
            self.book.sent(c.id, now, price)
            self.alerts.send(message(c, f, now, price))

    def settle(self, minute: int) -> None:
        def candles_of(symbol: str, day: date):
            try:
                return today_candles(self.universe.stocks[symbol])
            except (requests.RequestException, RuntimeError, ValueError) as exc:
                log.warning("candles for %s failed: %s", symbol, type(exc).__name__)
                return []

        self.book.settle(candles_of, self.today, minute)

    def run(self, stop: threading.Event) -> None:
        done, failures = None, 0
        while not stop.is_set():
            now = datetime.now(IST)
            minute = minute_of(now)
            if minute >= SESSION_MINUTES + 2:  # the last candles are out
                break
            if minute != done and 0 < minute < SESSION_MINUTES and now.second >= 2:
                done = minute
                try:
                    self.look(now)
                    failures = 0
                    if minute % SETTLE_EVERY == 0:
                        self.settle(minute)
                except (requests.RequestException, RuntimeError, KeyError, ValueError) as exc:
                    failures += 1
                    log.warning("scan failed: %s", type(exc).__name__)
                    if failures == FAILURES_BEFORE_WARNING:
                        self.alerts.problem("rally-scan", f"rally scan has failed {failures} times in a row")
            self.collect()
            stop.wait(1)
        if not stop.is_set():
            self.settle(SESSION_MINUTES)
            rows = [dict(r) for r in self.book.of_day(self.today)]
            sent = sum(r["sent_at"] is not None for r in rows)
            self.alerts.send(f"Rally scanner, {self.today:%d %b} (paper only): {len(rows)} rallies, {sent} with a reason\n{table(rows)}")

    def close(self) -> None:
        self.quick_pool.shutdown(wait=False, cancel_futures=True)
        self.web_pool.shutdown(wait=False, cancel_futures=True)


def trading_day(day: date, holidays: set[date]) -> bool:
    return day.weekday() < 5 and day not in holidays


def run(
    load_universe: Callable[[], Universe], history: History, book: Book, alerts: Alerts, stop: threading.Event,
    news_agent: agent.Agent,
) -> None:
    """Every trading day until stopped."""
    finished = None
    while not stop.is_set():
        now = datetime.now(IST)
        try:
            if finished != now.date() and PREPARE_AT <= now.time() and minute_of(now) < SESSION_MINUTES:
                holidays = upstox.nse_holidays()
                if trading_day(now.date(), holidays):
                    universe = load_universe()
                    log.info("loading volume history")
                    failed = history.load(universe.stocks.values(), now.date())
                    if failed > len(universe.stocks) / 10:
                        alerts.problem("rally-history", f"volume history failed for {failed} stocks; they are not scanned")
                    for day in book.unfinished_days(now.date()):
                        book.settle(history.session, day)
                    scanner = Scanner(universe, history, book, alerts, upstox.news_start(now, holidays), now.date(), news_agent)
                    log.info("ready: %d stocks have volume history", sum(v is not None for v in scanner.usual.values()))
                    try:
                        scanner.run(stop)
                    finally:
                        scanner.close()
                finished = now.date()
        except Exception as exc:  # noqa: BLE001 - tomorrow must still run
            log.exception("scanner step failed")
            alerts.problem("rally", f"{type(exc).__name__} in the rally scanner; trying again in a minute")
            stop.wait(60)
        stop.wait(20)
