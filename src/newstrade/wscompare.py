"""Check the WebSocket feed's candles against settled REST candles, and report on a day."""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
from collections import Counter
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import quote

import requests

from newstrade import market, upstox
from newstrade.feeds import IST
from newstrade.market import minute_of
from newstrade.wscandles import Ohlc
from newstrade.wsfeed import dropped, quantile
from newstrade.wsstore import FeedStore, settled

log = logging.getLogger("newstrade")

GAP_SECONDS = 1.0  # one request a second: every instrument takes about 9 minutes and leaves room for the engine
SETTLE_MINUTES = 15  # wait this long after the close, so REST's own candles are final
QUIET_FROM = -75  # from 8:00 until 15:45 the live path needs the request limit, and the feed this thread
USE_MS = 3000  # the engine reads candles this long after the minute ends (monitor.SETTLE_SECONDS)
FIELDS = ("open", "high", "low", "close", "volume")
VIEWS = {
    "ours": "our own candles, from prices alone",
    "used": "what signals would read after 3 s in live mode",
    "quick": "the uncached REST candle read at 3 s",
    "ready": "best available 3 s after the minute",
    "exchange": "the exchange's candles, whenever they came",
    "final": "final: the exchange's, or ours if none came",
}

# Every one of these must hold over a full session before PRICE_FEED=live is worth considering.
MIN_CONNECTED = 0.99  # of the session's minutes
MIN_FINAL_MATCH = 0.995  # open, high, low, close and volume all equal
MIN_EACH_MATCH = 0.98  # for the worst instrument, which would show a wrong subscription
MIN_USED_MATCH = 0.995  # what signals would have read, including REST where the exchange's candle was not in yet
MIN_USED_CHECKED = 0.90  # traded minutes on which that was tested
MIN_READY = 0.99  # traded minutes with a candle within 3 s
MAX_MISSING = 0.001  # traded minutes we have nothing for
MAX_REPAIRED = 0.01  # traded minutes that only REST could fill
MAX_LATENCY_P95 = 1000  # ms
MAX_DROPPED = 0.0001  # of updates
MAX_OUTAGE = 60  # seconds


def rest_candles(key: str, day: date, minutes: int) -> dict[int, Ohlc]:
    today = day == datetime.now(IST).date()
    where = f"intraday/{quote(key)}/minutes/1" if today else f"{quote(key)}/minutes/1/{day}/{day}"
    rows = upstox.get(f"/v3/historical-candle/{where}")["data"]["candles"]
    found = {}
    for ts, o, h, low, c, v, *_ in rows:
        when = datetime.fromisoformat(ts).astimezone(IST)
        if when.date() == day and 0 <= minute_of(when) < minutes:
            found[minute_of(when)] = Ohlc(o, h, low, c, v)
    return found


def _same(a: float, b: float) -> bool:
    return abs(a - b) < 0.0051 if abs(b) > 1000 else abs(a - b) < 1e-4  # index values can be rounded


def views(row: sqlite3.Row) -> dict[str, Ohlc]:
    """What the feed offered for one minute: see VIEWS. Candles copied from REST prove nothing, so they are left out."""
    found = {}
    ours = Ohlc(*(row[n] for n in FIELDS))
    if row["whole"] and row["ticks"]:
        found["ours"] = ours
    exchange = settled(row) if row["source"] == "exchange" else None
    if row["ready_ms"] is not None and row["ready_ms"] <= USE_MS:
        if exchange and row["settled_ms"] is not None and row["settled_ms"] <= USE_MS:
            found["ready"] = exchange
        elif row["whole"]:
            found["ready"] = ours
    if exchange or row["whole"]:
        found["final"] = exchange or ours
    if exchange:
        found["exchange"] = exchange
    return found


def check(
    rows: dict[int, sqlite3.Row], rest: dict[int, Ohlc], index: bool, span: range | None = None,
    quick: dict[int, Ohlc | None] | None = None,
) -> tuple[dict, dict]:
    """Counts for one instrument, and the minutes whose final candle differs. `span` limits a partial test."""
    n: Counter = Counter()
    ready, settle, differ = Counter(), Counter(), {}
    for minute, true in sorted(rest.items()):
        if span and minute not in span:
            continue
        row = rows.get(minute)
        offered = views(row) if row else {}
        if not index and not true.volume:
            n["untraded"] += 1
            if "final" in offered and offered["final"].volume:
                n["extra"] += 1
            continue
        n["traded"] += 1
        if quick and minute in quick:
            # As pricesource.py: the exchange's candle if it is in, else REST. None here means REST missed a traded minute.
            early = row and row["source"] == "exchange" and row["settled_ms"] is not None and row["settled_ms"] <= USE_MS
            nothing = Ohlc(0, 0, 0, 0, -1)
            offered["quick"] = quick[minute] or nothing
            offered["used"] = settled(row) if early else offered["quick"]
        repaired = bool(row and row["source"] == "rest")
        n["repaired"] += repaired
        n["missing"] += "final" not in offered and not repaired
        if row and row["ready_ms"] is not None:
            ready[str(row["ready_ms"] // 100 * 100)] += 1
        if row and row["settled_ms"] is not None:
            settle[str(row["settled_ms"] // 100 * 100)] += 1
        for view, ours in offered.items():
            good = [_same(a, b) for a, b in zip(ours, true)]
            if index:
                good[4] = True  # an index has no volume
            n[f"{view}_compared"] += 1
            n[f"{view}_all"] += all(good)
            for name, ok in zip(FIELDS, good):
                n[f"{view}_{name}"] += ok
            if view == "final" and not all(good):
                differ[minute] = (ours, true)
    return {"counts": n, "ready": ready, "settled": settle}, differ


def compare(store: FeedStore, day: date, stop: threading.Event, span: range | None = None, gap: float = GAP_SECONDS) -> int:
    """Fetch and check every instrument not checked yet. Returns how many were done."""
    info = store.db.execute("SELECT * FROM feed_days WHERE day=?", (str(day),)).fetchone()
    if info is None:
        return 0
    done = {r[0] for r in store.db.execute("SELECT key FROM feed_checks WHERE day=?", (str(day),))}
    count = failed = 0
    for key in json.loads(info["keys"]):
        if key in done:
            continue
        if stop.wait(gap):
            break
        try:
            rest = rest_candles(key, day, info["minutes"])
            failed = 0
        except (requests.RequestException, RuntimeError, KeyError, ValueError) as exc:
            failed += 1
            log.warning("feed check: REST candles for %s failed: %s", key, type(exc).__name__)
            if failed >= 5:
                raise RuntimeError("REST is not answering") from None  # leaves the rest for a later try
            continue
        result, differ = check(store.candles(key, day), rest, "_INDEX|" in key, span, store.quick(key, day))
        with store.db:
            store.db.execute("INSERT OR REPLACE INTO feed_checks VALUES (?,?,?)", (str(day), key, json.dumps(result)))
            store.db.executemany(
                "INSERT OR REPLACE INTO feed_differences VALUES (?,?,?,?,?)",
                [(str(day), key, m, json.dumps(a), json.dumps(b)) for m, (a, b) in differ.items()],
            )
        count += 1
    return count


_next_try: dict[str, datetime] = {}


def due(store: FeedStore, now: datetime) -> list[date]:
    """Recent days recorded but not fully checked, once their candles are final."""
    if QUIET_FROM <= minute_of(now) < market.SESSION_MINUTES + SETTLE_MINUTES:
        return []
    found = []
    since = (now.date() - timedelta(days=5)).isoformat()
    for r in store.db.execute("SELECT * FROM feed_days WHERE day>=?", (since,)).fetchall():
        if r["day"] == str(now.date()) and minute_of(now) < r["minutes"] + SETTLE_MINUTES:
            continue
        done = store.db.execute("SELECT COUNT(*) FROM feed_checks WHERE day=?", (r["day"],)).fetchone()[0]
        if done < len(json.loads(r["keys"])) and now >= _next_try.get(r["day"], now):
            found.append(date.fromisoformat(r["day"]))
    return found


def run_due(path: Path, stop: threading.Event) -> None:
    if not path.exists():
        return
    store = FeedStore(path)
    try:
        for day in due(store, datetime.now(IST)):
            _next_try[str(day)] = datetime.now(IST) + timedelta(minutes=30)  # for any that fail
            log.info("checking the WebSocket feed of %s against REST", day)
            compare(store, day, stop)
            log.info("feed check done:\n%s", report(store, day))
    finally:
        store.close()


def outages(store: FeedStore, day: date, minutes: int) -> list[float]:
    """Seconds without prices for each break during the session."""
    opening = datetime.combine(day, datetime.min.time(), IST) + timedelta(minutes=market.OPEN_MINUTE)
    closing = opening + timedelta(minutes=minutes)
    found, start = [], None
    for r in store.db.execute("SELECT * FROM feed_events WHERE at LIKE ? ORDER BY at", (f"{day}%",)):
        at = min(max(datetime.fromisoformat(r["at"]), opening), closing)
        if r["kind"] == "lost" and start is None:
            start = at
        elif r["kind"] == "connected" and start is not None:
            found.append((at - start).total_seconds())
            start = None
    if start is not None:
        found.append((closing - start).total_seconds())
    return [s for s in found if s > 0]


def report(store: FeedStore, day: date | None = None, worst: int = 8) -> str:
    if day is None:
        row = store.db.execute("SELECT MAX(day) FROM feed_days").fetchone()
        if row[0] is None:
            return "The WebSocket feed has not recorded a day yet."
        day = date.fromisoformat(row[0])
    info = store.db.execute("SELECT * FROM feed_days WHERE day=?", (str(day),)).fetchone()
    if info is None:
        return f"The WebSocket feed recorded nothing on {day}."
    keys, minutes = json.loads(info["keys"]), info["minutes"]

    session = store.db.execute(
        "SELECT * FROM feed_minutes WHERE day=? AND minute>=0 AND minute<?", (str(day), minutes)
    ).fetchall()
    counts, latency, fresh = Counter(), Counter(), Counter()
    for r in session:
        for total, name in ((counts, "counts"), (latency, "latency"), (fresh, "freshness")):
            total.update(json.loads(r[name]))
    connected = sum(r["connected"] for r in session)
    breaks = outages(store, day, minutes)

    def times(c: Counter) -> str:
        return f"median {quantile(c, 0.5)}, 95% within {quantile(c, 0.95)}, 99% within {quantile(c, 0.99)}" if c else "-"

    lines = [
        f"WebSocket feed on {day}: {len(keys)} instruments, connected for {connected} of {minutes} minutes",
        f"messages {counts['messages']}, updates {counts['ticks']}, repeats {counts['duplicates']}",
        f"latency, Upstox to us (ms; below 0 means this computer's clock is behind): {times(latency)}",
        f"age of a new trade on arrival (ms): {times(fresh)}",
        f"reconnects {counts['disconnects']}, failed attempts {counts['failed_connections']}, "
        f"longest break {max(breaks, default=0):.0f} s, subscribed again {counts['resubscribed']}",
        f"dropped {dropped(counts)} (unreadable {counts['unreadable']}, rejected {counts['rejected']}, late {counts['late']}, "
        f"unknown {counts['unknown']}); out of order but used {counts['out_of_order']}",
        f"missed updates found {counts['missed_updates']}, minutes filled from REST {counts['repaired']}, "
        f"exchange candles revised {counts['revised']}",
        f"snapshots covering several trades {counts['merged']} (the feed sends about one update a second, not every trade)",
    ]

    results = {
        r["key"]: json.loads(r["result"])
        for r in store.db.execute("SELECT * FROM feed_checks WHERE day=?", (str(day),))
    }
    if not results:
        return "\n".join([*lines, "\nNot compared with REST yet. That runs by itself from 15:45, or use --compare."])
    n, ready, settle = Counter(), Counter(), Counter()
    for r in results.values():
        n.update(r["counts"])
        ready.update(r["ready"])
        settle.update(r["settled"])
    traded = n["traded"]

    def share(part: int, whole: int) -> float:
        return part / whole if whole else 0.0

    lines += [
        f"\nAgainst REST: {len(results)} instruments, {traded} traded minutes; missing {n['missing']}, "
        f"filled only by REST {n['repaired']}, extra {n['extra']}",
        f"{'share equal to REST':52}{'minutes':>9}{'all five':>10}" + "".join(f"{f:>9}" for f in FIELDS),
    ]
    for view, label in VIEWS.items():
        total = n[f"{view}_compared"]
        rates = "".join(f"{share(n[f'{view}_{f}'], total):>9.2%}" for f in FIELDS)
        lines.append(f"{label:52}{total:>9}{share(n[f'{view}_all'], total):>10.2%}{rates}")
    lines += [
        f"candle ready after the minute ends (ms): {times(ready)}",
        f"exchange candle received (ms): {times(settle)}",
    ]

    def rate(r: dict) -> float:
        return share(r["counts"].get("final_all", 0), r["counts"].get("final_compared", 0))

    ranked = sorted((k for k in results if results[k]["counts"].get("traded")), key=lambda k: rate(results[k]))
    lines.append("\nInstruments that matched least (final candle):")
    lines += [
        f"  {rate(results[k]):>8.2%}  {k}  ({results[k]['counts']['traded']} minutes, {results[k]['counts']['missing']} missing)"
        for k in ranked[:worst]
    ]

    early = share(sum(v for ms, v in ready.items() if int(ms) < USE_MS), traded)
    p95 = quantile(latency, 0.95)
    tests = [
        ("full session recorded", minutes == market.SESSION_MINUTES and len(session) == minutes, f"{len(session)} minutes"),
        (f"connected at least {MIN_CONNECTED:.0%}", share(connected, minutes) >= MIN_CONNECTED, f"{share(connected, minutes):.1%}"),
        ("every instrument compared", len(ranked) == len(keys), f"{len(ranked)} of {len(keys)}"),
        (
            f"final candles equal at least {MIN_FINAL_MATCH:.1%}",
            share(n["final_all"], n["final_compared"]) >= MIN_FINAL_MATCH, f"{share(n['final_all'], n['final_compared']):.2%}",
        ),
        (
            f"what signals would read equal at least {MIN_USED_MATCH:.1%}",
            share(n["used_all"], n["used_compared"]) >= MIN_USED_MATCH, f"{share(n['used_all'], n['used_compared']):.2%}",
        ),
        (
            f"and tested on at least {MIN_USED_CHECKED:.0%} of minutes",
            share(n["used_compared"], traded) >= MIN_USED_CHECKED, f"{share(n['used_compared'], traded):.1%}",
        ),
        (f"worst instrument at least {MIN_EACH_MATCH:.0%}", bool(ranked) and rate(results[ranked[0]]) >= MIN_EACH_MATCH,
         f"{rate(results[ranked[0]]):.2%}" if ranked else "-"),
        (f"ready within 3 s at least {MIN_READY:.0%}", early >= MIN_READY, f"{early:.2%}"),
        (f"missing at most {MAX_MISSING:.1%}", share(n["missing"], traded) <= MAX_MISSING, f"{share(n['missing'], traded):.3%}"),
        (f"filled only by REST at most {MAX_REPAIRED:.0%}", share(n["repaired"], traded) <= MAX_REPAIRED, f"{share(n['repaired'], traded):.2%}"),
        (f"95% of messages within {MAX_LATENCY_P95} ms", p95 is not None and p95 <= MAX_LATENCY_P95, f"{p95} ms"),
        (f"dropped at most {MAX_DROPPED:.2%}", share(dropped(counts), counts["ticks"]) <= MAX_DROPPED, f"{share(dropped(counts), counts['ticks']):.3%}"),
        (f"no break over {MAX_OUTAGE} s", max(breaks, default=0) <= MAX_OUTAGE, f"{max(breaks, default=0):.0f} s"),
    ]  # fmt: skip
    lines.append("\nReady to go live?")
    lines += [f"  {'pass' if ok else 'FAIL'}  {name}: {value}" for name, ok, value in tests]
    lines.append(
        "All passed. PRICE_FEED=live in .env would turn it on; that is your decision."
        if all(ok for _, ok, _ in tests)
        else "Not ready. Keep PRICE_FEED=shadow."
    )
    return "\n".join(lines)
