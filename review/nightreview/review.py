"""Work out what happened after each entry newstrade found, and why it missed the day's risers."""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Callable
from datetime import date, datetime, time, timedelta
from pathlib import Path

from newstrade import config
from newstrade.feeds import IST
from newstrade.market import NIFTY, SESSION_MINUTES, Candle, minute_of, sector_key, stock_key
from newstrade.scoring import CONFIDENCE
from newstrade.signals import net_r, settle
from newstrade.universe import Universe

from nightreview.prices import Move

log = logging.getLogger("nightreview")
WIDE_STOP_PCT = 2.0
RISER_PCT = 3.0  # up this much at the close
SPREAD_SECONDS = 60  # how old a stored spread may be

SCHEMA = """
CREATE TABLE IF NOT EXISTS days (day TEXT PRIMARY KEY, reviewed_at TEXT NOT NULL, no_price TEXT NOT NULL);
-- One row for every entry newstrade found, accepted or not. Percentages are of the entry price.
CREATE TABLE IF NOT EXISTS entries (
    day TEXT NOT NULL, at TEXT NOT NULL, run_id TEXT NOT NULL, event_id INTEGER NOT NULL, symbol TEXT NOT NULL,
    setup TEXT NOT NULL, entry REAL NOT NULL, accepted INTEGER NOT NULL, reasons TEXT NOT NULL,
    nqs INTEGER NOT NULL, mrs INTEGER NOT NULL, state TEXT NOT NULL,
    spread_pct REAL, nifty_day_pct REAL, sector_day_pct REAL,
    stop_pct REAL NOT NULL, status TEXT NOT NULL, net_pct REAL, net_r REAL,
    wide_stop_pct REAL NOT NULL, wide_status TEXT NOT NULL, wide_net_pct REAL, wide_net_r REAL,
    best_pct REAL, worst_pct REAL, close_pct REAL, nifty_after_pct REAL, sector_after_pct REAL
);
CREATE INDEX IF NOT EXISTS entries_day ON entries(day);
-- Every Nifty 500 stock up at least 3% at the close, and how far newstrade got with it.
CREATE TABLE IF NOT EXISTS risers (
    day TEXT NOT NULL, symbol TEXT NOT NULL, close_pct REAL NOT NULL, high_pct REAL NOT NULL,
    reason TEXT NOT NULL, detail TEXT NOT NULL, event_id INTEGER, PRIMARY KEY (day, symbol)
);
"""
Minutes = Callable[[str], list[Candle]]


def open_news(path: Path) -> sqlite3.Connection:
    """newstrade's database, which this program can only read."""
    db = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=30)
    db.row_factory = sqlite3.Row
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='analysis_versions'").fetchone():
        # Until newstrade has run with versions, the latest analysis is the only one there is.
        db.execute(
            "CREATE TEMP VIEW analysis_versions AS SELECT event_id AS id, analysed_at AS saved_at, event_id, status,"
            " sentiment, category, about_company, summary, nqs FROM analyses"
        )
    return db


def change(candles: list[Candle], start: int, end: int = config.CLOSE_OUT_MINUTE) -> float | None:
    """Percent change from the last price before `start` to the last before `end`."""
    before = [c.close for c in candles if c.minute < start]
    until = [c.close for c in candles if c.minute < end]
    return (until[-1] / before[-1] - 1) * 100 if before and until else None


def follow(day: list[Candle], minute: int, entry: float, stop: float, spread: float | None) -> tuple[str, float | None, float | None]:
    """(status, net percent, net R) by newstrade's own rules for filling, stopping and closing."""
    risk = entry - stop
    out = settle(day, minute, entry, stop, entry + config.TARGET_R * risk, SESSION_MINUTES)
    r = net_r(out, risk, spread)
    return out.status, None if r is None else r * risk / out.fill * 100, r


def _spread(news: sqlite3.Connection, symbol: str, at: datetime) -> float | None:
    row = news.execute(
        "SELECT spread_pct FROM quotes WHERE symbol=? AND at BETWEEN ? AND ? ORDER BY at DESC LIMIT 1",
        (symbol, (at - timedelta(seconds=SPREAD_SECONDS)).isoformat(), at.isoformat()),
    ).fetchone()
    return row[0] if row else None


def entries(news: sqlite3.Connection, universe: Universe, day: date, minutes: Minutes) -> list[dict]:
    found = []
    for d in news.execute("SELECT * FROM decisions WHERE at LIKE ? ORDER BY at", (f"{day}%",)).fetchall():
        stock = universe.stocks.get(d["symbol"])
        if stock is None:
            log.warning("%s has left the stock list; its entry is not reviewed", d["symbol"])
            continue
        candles = minutes(stock_key(stock))
        if not candles:
            raise RuntimeError(f"no candles for {d['symbol']} on {day}")
        at, entry = datetime.fromisoformat(d["at"]), d["entry"]
        minute, spread = minute_of(at), _spread(news, d["symbol"], at)
        now = follow(candles, minute, entry, d["stop"], spread)
        wide = follow(candles, minute, entry, entry * (1 - WIDE_STOP_PCT / 100), spread)
        after = [c for c in candles if minute < c.minute < config.CLOSE_OUT_MINUTE]
        nifty, sector = minutes(NIFTY), minutes(sector_key(stock))

        def from_entry(price: float) -> float:
            return (price / entry - 1) * 100  # noqa: B023 - used only inside this pass

        found.append(
            {
                "day": day.isoformat(), "at": d["at"], "run_id": d["run_id"], "event_id": d["event_id"],
                "symbol": d["symbol"], "setup": d["setup"], "entry": entry, "accepted": d["accepted"],
                "reasons": d["reasons"], "nqs": d["nqs"], "mrs": d["mrs"], "state": d["state"], "spread_pct": spread,
                "nifty_day_pct": change(nifty, 1, minute), "sector_day_pct": change(sector, 1, minute),
                "stop_pct": (entry - d["stop"]) / entry * 100, "status": now[0], "net_pct": now[1], "net_r": now[2],
                "wide_stop_pct": WIDE_STOP_PCT, "wide_status": wide[0], "wide_net_pct": wide[1], "wide_net_r": wide[2],
                "best_pct": from_entry(max(c.high for c in after)) if after else None,
                "worst_pct": from_entry(min(c.low for c in after)) if after else None,
                "close_pct": from_entry(after[-1].close) if after else None,
                "nifty_after_pct": change(nifty, minute), "sector_after_pct": change(sector, minute),
            }
        )  # fmt: skip
    return found


def _unusable(a: sqlite3.Row) -> str:
    """Why newstrade would not watch this news; the same checks as its `qualifying`. "" if it would."""
    if not a["about_company"]:
        return "not mainly about the company"
    if a["status"] not in CONFIDENCE:
        return a["status"].lower()
    if a["sentiment"] != "positive":
        return f"{a['sentiment']} news"
    if a["category"] in ("analyst_view", "price_commentary"):
        return "opinion or price commentary"
    return ""


def why_missed(news: sqlite3.Connection, symbol: str, day: date, previous: date) -> tuple[str, str, int | None]:
    """(reason, detail, event). The furthest step newstrade reached with this stock by 15:30."""
    today = f"{day}%"
    sent = news.execute("SELECT event_id, setup FROM signals WHERE kind='signal' AND symbol=? AND sent_at LIKE ?", (symbol, today)).fetchone()
    if sent:
        return "signal sent", sent["setup"], sent["event_id"]
    tried = news.execute("SELECT * FROM decisions WHERE symbol=? AND at LIKE ? ORDER BY json_array_length(reasons)", (symbol, today)).fetchone()
    if tried:
        return "entry rejected", "; ".join(json.loads(tried["reasons"])), tried["event_id"]
    watched = news.execute("SELECT event_id, MAX(mrs) AS mrs FROM reactions WHERE symbol=? AND measured_at LIKE ?", (symbol, today)).fetchone()
    if watched["event_id"] is not None:
        return "watched, no entry pattern", f"best market score {watched['mrs']}", watched["event_id"]

    close = datetime.combine(day, time(15, 30), IST).isoformat()
    since = (datetime.combine(previous, time(9, 15), IST) + timedelta(minutes=config.LATE_NEWS_MINUTE)).isoformat()
    # The version in force at the close: a later one was not known then.
    rows = news.execute(
        "SELECT e.id, e.text, v.* FROM events e LEFT JOIN analysis_versions v ON v.id=("
        "   SELECT id FROM analysis_versions WHERE event_id=e.id AND saved_at<:close ORDER BY saved_at DESC, id DESC LIMIT 1)"
        " WHERE e.symbol=:symbol AND e.first_seen_at<:close AND EXISTS (SELECT 1 FROM event_items x JOIN items i ON i.id=x.item_id"
        "   WHERE x.event_id=e.id AND i.published_at>=:since AND i.first_seen_at<:close)",
        {"symbol": symbol, "close": close, "since": since},
    ).fetchall()
    judged = [r for r in rows if r["nqs"] is not None]
    if judged:
        # News that could have been used says more than news that could not.
        best = min(judged, key=lambda r: (bool(_unusable(r)), -r["nqs"]))
        why = _unusable(best)
        return ("news not usable" if why else "news not watched"), f"{why or 'score ' + str(best['nqs'])}: {best['summary']}", best["event_id"]
    if rows:
        return "news not analysed", rows[0]["text"][:200], rows[0]["id"]
    return "no news", "", None


def risers(news: sqlite3.Connection, day: date, previous: date, moves: dict[str, Move]) -> list[dict]:
    found = []
    for symbol, m in sorted(moves.items(), key=lambda pair: -pair[1].close_pct):
        if m.close_pct >= RISER_PCT:
            reason, detail, event = why_missed(news, symbol, day, previous)
            found.append(
                {"day": day.isoformat(), "symbol": symbol, "close_pct": m.close_pct, "high_pct": m.high_pct,
                 "reason": reason, "detail": detail, "event_id": event}
            )  # fmt: skip
    return found


def save(db: sqlite3.Connection, day: date, entry_rows: list[dict], riser_rows: list[dict], no_price: list[str]) -> None:
    """Replace the day's results in one step, so a second run never counts anything twice."""
    with db:
        for table, rows in (("entries", entry_rows), ("risers", riser_rows)):
            db.execute(f"DELETE FROM {table} WHERE day=?", (day.isoformat(),))
            for r in rows:
                db.execute(f"INSERT INTO {table} ({','.join(r)}) VALUES ({','.join(':' + k for k in r)})", r)
        db.execute(
            "INSERT OR REPLACE INTO days VALUES (?,?,?)",
            (day.isoformat(), datetime.now(IST).isoformat(timespec="seconds"), json.dumps(no_price)),
        )
