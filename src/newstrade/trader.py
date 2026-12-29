"""Turn reactions into signals, record every decision, and follow signals to their result."""

from __future__ import annotations

import json
import logging
import statistics
from dataclasses import asdict
from datetime import date, datetime, timedelta

import requests

from newstrade import config, market
from newstrade.alerts import Alerts
from newstrade.analysis import qualifying
from newstrade.feeds import IST
from newstrade.market import NIFTY, SESSION_MINUTES, minute_of, stock_key
from newstrade.monitor import Watcher
from newstrade.reaction import Reaction
from newstrade.setups import Setup, detect
from newstrade.signals import Context, Market, market_condition, net_r, reasons_to_reject, run_id, settle, target_of
from newstrade.store import Store

log = logging.getLogger("newstrade")

SCHEMA = """
CREATE TABLE IF NOT EXISTS signals (
    id INTEGER PRIMARY KEY, kind TEXT NOT NULL, run_id TEXT NOT NULL, event_id INTEGER NOT NULL,
    symbol TEXT NOT NULL, sent_at TEXT NOT NULL, setup TEXT NOT NULL, entry REAL NOT NULL, stop REAL NOT NULL,
    target REAL NOT NULL, spread_pct REAL, nqs INTEGER NOT NULL, mrs INTEGER NOT NULL, detail TEXT NOT NULL,
    status TEXT NOT NULL, fill REAL, filled_minute INTEGER, exit REAL, exit_minute INTEGER, net_r REAL
);
CREATE INDEX IF NOT EXISTS signals_event ON signals(event_id, kind);
CREATE TABLE IF NOT EXISTS decisions (
    at TEXT NOT NULL, run_id TEXT NOT NULL, event_id INTEGER NOT NULL, symbol TEXT NOT NULL, setup TEXT NOT NULL,
    entry REAL NOT NULL, stop REAL NOT NULL, nqs INTEGER NOT NULL, mrs INTEGER NOT NULL, state TEXT NOT NULL,
    accepted INTEGER NOT NULL, reasons TEXT NOT NULL
);
"""
UNFINISHED = ("waiting", "open")
SAME_NEWS = timedelta(minutes=30)


def clock(minute: int) -> str:
    total = market.OPEN_MINUTE + minute
    return f"{total // 60}:{total % 60:02d}"


def _plain(text: str) -> str:
    return "".join(ch for ch in text.casefold() if ch.isalnum())


def news_window(event: dict, items: list, facts: dict, since: datetime, today: date) -> tuple[int, bool]:
    """(minute the two hours start from, whether the news was already old when first seen)."""
    published = datetime.fromisoformat(event["first_published_at"])
    seen = datetime.fromisoformat(event["first_seen_at"])
    overnight = published.date() < today or minute_of(published) < 0
    stale = not overnight and seen - published > timedelta(minutes=config.NEWS_VALID_MINUTES)
    stale = stale or published < since
    start = 0 if overnight else max(0, minute_of(seen))

    # Official confirmation restarts the window only when it brings a fact not reported before.
    official = [datetime.fromisoformat(i["first_seen_at"]) for i in items if i["official"]]
    if official and min(official) >= since:
        confirmed = min(official)
        earlier = [i for i in items if datetime.fromisoformat(i["first_seen_at"]) < confirmed]
        known = _plain(" ".join(f"{i['title']} {i['body']}" for i in earlier))
        added = [f for f in (facts["main_amount_quote"], facts["counterparty"]) if f and _plain(f) not in known]
        if earlier and added:
            during_session = confirmed.date() == today and minute_of(confirmed) >= 0
            return max(start, minute_of(confirmed)) if during_session else start, False
    return start, stale


class Trader:
    def __init__(
        self, store: Store, watcher: Watcher, since: datetime, surveillance: dict[str, str] | None, alerts: Alerts
    ):
        self.store, self.db, self.watcher, self.since, self.alerts = store, store.db, watcher, since, alerts
        self.surveillance = surveillance
        self.run = run_id()
        self.db.executescript(SCHEMA)
        self._checked: dict[int, int] = {}  # event to the last candle examined

    # What to watch

    def _items(self, event_id: int) -> list:
        return self.db.execute(
            "SELECT items.* FROM event_items JOIN items ON items.id=item_id WHERE event_id=?", (event_id,)
        ).fetchall()

    def rows(self, now: datetime) -> list[dict]:
        """One event per stock. News that can still signal comes before better news that has expired."""
        best: dict[str, tuple] = {}
        for row in qualifying(self.store, self.since)[0]:
            start, stale = news_window(row, self._items(row["event_id"]), json.loads(row["facts"]), self.since, now.date())
            row |= {"window_start": start, "stale": stale}
            expired = stale or minute_of(now) - start > config.NEWS_VALID_MINUTES
            order = (expired, row["status"] != "CONFIRMED", -row["nqs"])
            if row["symbol"] not in best or order < best[row["symbol"]][0]:
                best[row["symbol"]] = (order, row)
        return [row for _, row in sorted(best.values(), key=lambda pair: pair[0])]

    def open_symbols(self, today: date) -> set[str]:
        rows = self.db.execute(
            "SELECT DISTINCT symbol FROM signals WHERE status IN (?,?) AND sent_at LIKE ?", (*UNFINISHED, f"{today}%")
        )
        return {r[0] for r in rows if r[0] in self.watcher.universe.stocks}

    # Decisions

    def context(self, row: dict, reaction: Reaction, now: int, today: date, quote: market.Quote | None) -> Context:
        stock = self.watcher.universe.stocks[row["symbol"]]
        days = self.watcher.days(stock_key(stock), today)
        candles = self.watcher.prices.session(stock_key(stock), today, now)
        values = [d.close * d.volume / 1e7 for d in days[-20:]]
        age = (datetime.now(IST) - quote.last_trade_at).total_seconds() if quote and quote.last_trade_at else None
        return Context(
            now=now,
            status=row["status"],
            sentiment=row["sentiment"],
            nqs=row["nqs"],
            reaction=reaction,
            market=self.market(now, today),
            window_start=row["window_start"],
            arrived_stale=row["stale"],
            repeated=json.loads(row["score"])["parts"]["newness"] == 0,  # by the LLM or our own records
            quote=quote,
            quote_age=0.0,
            trade_age=age,
            traded_value_crore=statistics.median(values) if len(values) >= 15 else None,
            surveillance=(self.surveillance or {}).get(row["symbol"]),
            previous_close=days[-1].close,
            reference_current=days[-1].day == self.since.date(),
            resistance=(
                max((c.high for c in candles[:-1]), default=0.0), days[-1].high, max(d.high for d in days[-20:]),
            ),
        )  # fmt: skip

    def market(self, now: int, today: date) -> Market:
        try:
            days = self.watcher.days(NIFTY, today)
        except (requests.RequestException, RuntimeError):
            return Market("unknown", None)
        candles = self.watcher.prices.session(NIFTY, today, now)
        if not candles or candles[-1].minute < now - 3:
            return Market("unknown", None)
        return market_condition(candles, days)

    def _blocked_by_history(self, row: dict, today: date) -> str:
        earlier = self.db.execute(
            "SELECT event_id, signals.symbol, status, sent_at, first_published_at FROM signals"
            " LEFT JOIN events ON events.id=event_id WHERE kind='signal' AND (event_id=? OR signals.symbol=?)",
            (row["event_id"], row["symbol"]),
        ).fetchall()
        same = [r for r in earlier if r["event_id"] == row["event_id"]]
        if len(same) >= 2 or any(r["status"] != "unfilled" for r in same):
            return "this news has already given a signal"
        if any(r["status"] in UNFINISHED and r["sent_at"].startswith(str(today)) for r in earlier):
            return "a signal on this stock is still open"
        # Usually the other exchange's copy of one filing, when the letters could not be compared.
        published = datetime.fromisoformat(row["first_published_at"])
        if any(
            r["event_id"] != row["event_id"]
            and r["status"] != "unfilled"
            and r["first_published_at"]
            and abs(datetime.fromisoformat(r["first_published_at"]) - published) <= SAME_NEWS
            for r in earlier
        ):
            return "news published at about the same time has already given a signal"
        return ""

    def consider(self, row: dict, reaction: Reaction, now: datetime) -> None:
        """Look for a setup on the newest finished candle and signal if every check passes."""
        today, minute = now.date(), minute_of(now)
        stock = self.watcher.universe.stocks[row["symbol"]]
        candles = self.watcher.prices.session(stock_key(stock), today, minute)
        # A candle can arrive a minute late. Anything older is no longer worth acting on.
        if not candles or candles[-1].minute < minute - 2 or self._checked.get(row["event_id"]) == candles[-1].minute:
            return
        self._checked[row["event_id"]] = candles[-1].minute
        self._baseline(row, reaction, candles, now)

        ref = self.watcher.reference(row["symbol"], datetime.fromisoformat(row["first_published_at"]), today)
        seen = datetime.fromisoformat(row["first_seen_at"])
        seen_minute = minute_of(seen) if seen.date() == today else 0
        found = detect(
            candles, candles[-1].minute + 1, ref, reaction.adr_pct, seen_minute, reaction.state, reaction.relative_volume
        )
        if not found:
            return
        try:
            quote = market.quotes([stock_key(stock)]).get(stock_key(stock))
        except (requests.RequestException, RuntimeError, KeyError) as exc:
            log.warning("quote for %s failed: %s", row["symbol"], type(exc).__name__)
            quote = None
        context = self.context(row, reaction, minute, today, quote)
        for setup in found:
            reasons = reasons_to_reject(setup, context)
            if history := self._blocked_by_history(row, today):
                reasons.append(history)
            with self.db:
                self.db.execute(
                    "INSERT INTO decisions VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        now.isoformat(timespec="seconds"), self.run, row["event_id"], row["symbol"], setup.name,
                        setup.entry, setup.stop, row["nqs"], reaction.score, reaction.state, not reasons,
                        json.dumps(reasons),
                    ),
                )  # fmt: skip
            if reasons:
                log.info("%s %s rejected: %s", row["symbol"], setup.name, "; ".join(reasons))
                continue
            sent = datetime.now(IST)
            self._save("signal", row, reaction, sent, setup, quote.spread_pct)
            self.alerts.send(signal_text(row, setup, reaction, quote.spread_pct, sent))

    def _baseline(self, row: dict, reaction: Reaction, candles: list, now: datetime) -> None:
        """The simple rule the engine has to beat: confirmed good news plus volume, bought at once."""
        minute = minute_of(now)
        if (
            row["status"] != "CONFIRMED"
            or row["stale"]
            or (reaction.relative_volume or 0) < config.BASELINE_MIN_RVOL
            or not 0 <= minute - row["window_start"] <= config.NEWS_VALID_MINUTES
            or minute > config.LAST_SIGNAL_MINUTE
            or self.db.execute(
                "SELECT 1 FROM signals WHERE kind='baseline' AND event_id=?", (row["event_id"],)
            ).fetchone()
        ):
            return
        price = candles[-1].close
        low = min(c.low for c in candles if c.minute >= candles[-1].minute - 9)
        # The same stop limits as the engine, or costs alone would sink the comparison.
        stop = min(max(low, price * (1 - config.MAX_STOP_PCT / 100)), price * (1 - config.MIN_STOP_PCT / 100))
        self._save("baseline", row, reaction, datetime.now(IST), Setup("baseline", price, stop, price, minute), None)

    def _save(
        self, kind: str, row: dict, reaction: Reaction, sent: datetime, setup: Setup, spread: float | None
    ) -> None:
        with self.db:
            self.db.execute(
                "INSERT INTO signals (kind, run_id, event_id, symbol, sent_at, setup, entry, stop, target, spread_pct,"
                " nqs, mrs, detail, status) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,'waiting')",
                (
                    kind, self.run, row["event_id"], row["symbol"], sent.isoformat(timespec="seconds"), setup.name,
                    setup.entry, setup.stop, target_of(setup), spread, row["nqs"], reaction.score,
                    json.dumps({"setup": asdict(setup), "reaction": asdict(reaction)}),
                ),
            )  # fmt: skip

    # Results

    def settle_day(self, day: date, now_minute: int, again: bool = False) -> None:
        """Update signals sent on `day` from stored candles. `again` redoes finished ones too."""
        rows = self.db.execute("SELECT * FROM signals WHERE sent_at LIKE ?", (f"{day}%",)).fetchall()
        for r in rows:
            stock = self.watcher.universe.stocks.get(r["symbol"])
            if stock is None or (r["status"] not in UNFINISHED and not again):
                continue
            candles = self.watcher.prices.session(stock_key(stock), day, now_minute)
            if not candles:
                continue
            sent = minute_of(datetime.fromisoformat(r["sent_at"]))
            result = settle(candles, sent, r["entry"], r["stop"], r["target"], now_minute, r["kind"] == "baseline")
            # Risk is what was planned; for the baseline that is known only once it has bought.
            risk = (result.fill if r["kind"] == "baseline" and result.fill else r["entry"]) - r["stop"]
            with self.db:
                self.db.execute(
                    "UPDATE signals SET status=?, fill=?, filled_minute=?, exit=?, exit_minute=?, net_r=? WHERE id=?",
                    (
                        result.status, result.fill, result.filled_minute, result.exit, result.exit_minute,
                        net_r(result, risk, r["spread_pct"]), r["id"],
                    ),
                )  # fmt: skip

    def settle_earlier(self, today: date) -> None:
        """Finish signals left open by a stop or crash, once that day's candles are published."""
        rows = self.db.execute(
            "SELECT DISTINCT substr(sent_at,1,10) AS day, symbol FROM signals WHERE status IN (?,?) AND sent_at<?",
            (*UNFINISHED, str(today)),
        ).fetchall()
        for r in rows:
            if stock := self.watcher.universe.stocks.get(r["symbol"]):
                self.watcher.prices.load_history(stock_key(stock), today)
        for day in {r["day"] for r in rows}:
            self.settle_day(date.fromisoformat(day), SESSION_MINUTES)


def signal_text(row: dict, setup: Setup, r: Reaction, spread: float, sent: datetime) -> str:
    risk = (setup.entry - setup.stop) / setup.entry * 100
    volume = f"{r.relative_volume:.1f}x usual volume" if r.relative_volume is not None else "volume unknown"
    versus = f", {r.vs_nifty:+.1f}% against Nifty" if r.vs_nifty is not None else ""
    return "\n".join(
        [
            f"SIGNAL: {row['symbol']} (buy, intraday)",
            f"Setup: {setup.name.replace('_', ' ')}",
            "",
            f"Entry: {setup.entry:.2f}",
            f"Stop: {setup.stop:.2f} (-{risk:.2f}%)",
            f"Target: {target_of(setup):.2f} (+{risk * config.TARGET_R:.2f}%)",
            f"Expires: {sent + timedelta(minutes=config.ENTRY_EXPIRY_MINUTES):%H:%M}, "
            f"or if price passes {setup.entry + config.RUNAWAY_R * (setup.entry - setup.stop):.2f} first",
            "",
            f"News score {row['nqs']}, market score {r.score}, price state: {r.state}",
            f"Expected slippage: {spread / 2:.2f}%",
            f"Why: {row['summary']}",
            f"Price {r.move_pct:+.1f}% since the news on {volume}{versus}.",
            f"Sent {sent:%H:%M:%S}. Paper signal; no order was placed.",
            row["link"] or "",
        ]
    )


def day_summary(store: Store, day: date) -> str:
    rows = store.db.execute(
        "SELECT * FROM signals WHERE kind='signal' AND sent_at LIKE ? ORDER BY sent_at", (f"{day}%",)
    ).fetchall()
    tried, near = store.db.execute(
        "SELECT COUNT(*), COALESCE(SUM(json_array_length(reasons)=1),0) FROM decisions WHERE at LIKE ? AND NOT accepted",
        (f"{day}%",),
    ).fetchone()
    lines = [f"Results for {day:%d %b}: {len(rows)} signals"]
    for r in rows:
        result = f"{r['net_r']:+.2f}R after costs" if r["net_r"] is not None else ""
        lines.append(f"{r['sent_at'][11:16]} {r['symbol']} {r['setup'].replace('_', ' ')}: {r['status']} {result}".rstrip())
    lines.append(f"Rejected setups: {tried}, of which {near} failed only one check.")
    return "\n".join(lines)


def results(store: Store, run: str) -> str:
    """Engine against baseline for one test run."""
    lines = [f"Run {run} (changing any rule, prompt or setting starts a new run)\n"]
    lines.append(f"{'':26}{'sent':>6}{'filled':>8}{'done':>6}{'won':>6}{'average':>10}{'± error':>9}")

    def line(label: str, rows: list) -> None:
        filled = [r for r in rows if r["fill"] is not None]
        done = [r["net_r"] for r in rows if r["net_r"] is not None]
        average = f"{statistics.mean(done):+.2f}R" if done else "-"
        error = f"{statistics.stdev(done) / len(done) ** 0.5:.2f}R" if len(done) > 1 else "-"
        won = f"{sum(x > 0 for x in done) / len(done):.0%}" if done else "-"
        lines.append(f"{label:26}{len(rows):>6}{len(filled):>8}{len(done):>6}{won:>6}{average:>10}{error:>9}")

    rows = store.db.execute("SELECT * FROM signals WHERE run_id=?", (run,)).fetchall()
    sent = [r for r in rows if r["kind"] == "signal"]
    line("engine", sent)
    line("baseline", [r for r in rows if r["kind"] == "baseline"])
    for name in sorted({r["setup"] for r in sent}):
        line(f"  {name}", [r for r in sent if r["setup"] == name])

    finished = sum(r["net_r"] is not None for r in sent)
    lines.append(f"\n{finished} of {config.TEST_SIGNALS} filled signals.")
    if finished < config.TEST_SIGNALS:
        lines.append("Too few to judge. Do not change the rules because of these numbers.")
    else:
        lines.append("Continue only if the engine's average is clearly above zero and above the baseline.")
    reasons = store.db.execute(
        "SELECT value, COUNT(*) AS n FROM decisions, json_each(reasons) WHERE run_id=? GROUP BY value ORDER BY n DESC LIMIT 10",
        (run,),
    ).fetchall()
    if reasons:
        lines.append("\nMost common reasons for rejecting a setup:")
        lines += [f"{r['n']:>6}  {r['value']}" for r in reasons]
    return "\n".join(lines)


def replay_setups(watcher: Watcher, symbol: str, published: datetime, day: date) -> list[str]:
    """Setups a past session would have shown, assuming good confirmed news and a normal spread."""
    key = stock_key(watcher.universe.stocks[symbol])
    days = watcher.days(key, day)
    if not days:
        return ["no data"]
    since = datetime(days[-1].day.year, days[-1].day.month, days[-1].day.day, 15, 30, tzinfo=IST)
    trader = Trader.__new__(Trader)  # reads prices only: nothing is recorded or sent
    trader.watcher, trader.since, trader.surveillance = watcher, since, {symbol: ""}
    overnight = published.date() < day or minute_of(published) < 0
    seen = 0 if overnight else minute_of(published)
    row = {
        "symbol": symbol, "status": "CONFIRMED", "sentiment": "positive", "nqs": 80, "window_start": seen,
        "stale": published < since, "score": '{"parts": {"newness": 20}}',
    }  # fmt: skip
    ref = watcher.reference(symbol, published, day)
    full = watcher.prices.session(key, day)
    lines = []
    for m in range(max(1, seen + 1), SESSION_MINUTES):
        candles = [c for c in full if c.minute < m]
        if not candles or candles[-1].minute != m - 1 or ref is None:
            continue
        now = datetime(day.year, day.month, day.day, 9, 15, tzinfo=IST) + timedelta(minutes=m)
        # Cheap price patterns first; the full reaction is measured only where one could trigger.
        if not detect(candles, m, ref, 1.0, seen, "fresh", 99.0) and not detect(candles, m, ref, 6.0, seen, "fresh", 99.0):
            continue
        reaction = watcher.measure(symbol, published, now)
        if reaction is None:
            continue
        for s in detect(candles, m, ref, reaction.adr_pct, seen, reaction.state, reaction.relative_volume):
            reasons = [r for r in reasons_to_reject(s, trader.context(row, reaction, m, day, None)) if r != "no current quote"]
            result = settle(full, m, s.entry, s.stop, target_of(s), SESSION_MINUTES)
            r_net = net_r(result, s.entry - s.stop, None)
            verdict = "; ".join(reasons) or f"SIGNAL, {result.status}" + (f" {r_net:+.2f}R" if r_net is not None else "")
            lines.append(f"{clock(m)}  {s.name:<23}entry {s.entry:>9.2f}  stop {s.stop:>9.2f}  MRS {reaction.score:>3}  {verdict}")
    return lines or ["no setup formed"]
