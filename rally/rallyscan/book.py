"""Alerts and their paper results, in the scanner's own database."""

from __future__ import annotations

import sqlite3
import statistics
from collections.abc import Callable
from datetime import date, datetime

from newstrade.market import SESSION_MINUTES, Candle, minute_of

from rallyscan import settings
from rallyscan.agent import Finding
from rallyscan.detect import Rally
from rallyscan.paper import follow

SCHEMA = """
CREATE TABLE IF NOT EXISTS alerts (
    id INTEGER PRIMARY KEY, rules TEXT NOT NULL, day TEXT NOT NULL, symbol TEXT NOT NULL, at TEXT NOT NULL,
    price REAL NOT NULL, move_pct REAL NOT NULL, vs_nifty REAL NOT NULL, volume_ratio REAL NOT NULL,
    value_crore REAL NOT NULL,
    verdict TEXT, reason TEXT, reason_link TEXT, reason_published_at TEXT,  -- the best the AI has confirmed so far
    sent_at TEXT, sent_price REAL, sent_net_r REAL,  -- the message, and the trade if bought only then
    status TEXT NOT NULL DEFAULT 'waiting', fill REAL, exit REAL, net_r REAL, after_30 REAL, after_60 REAL, at_close REAL,
    UNIQUE (day, symbol)
);
"""
VERDICTS = ("reason", "partly", "broker", "none")  # best first
UNFINISHED = "status IN ('waiting','open')"


class Book:
    def __init__(self, db: sqlite3.Connection):
        self.db = db
        db.row_factory = sqlite3.Row
        db.executescript(SCHEMA)

    def add(self, symbol: str, r: Rally, at: datetime) -> int:
        with self.db:
            return self.db.execute(
                "INSERT INTO alerts (rules, day, symbol, at, price, move_pct, vs_nifty, volume_ratio, value_crore)"
                " VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    settings.rules(), at.date().isoformat(), symbol, at.isoformat(timespec="seconds"), r.price,
                    r.move_pct, r.vs_nifty, r.volume_ratio, r.value_crore,
                ),
            ).lastrowid  # fmt: skip

    def explain(self, alert_id: int, f: Finding) -> None:
        """Keep the finding if it is better than what is known. A check that failed says nothing."""
        known = self.db.execute("SELECT verdict FROM alerts WHERE id=?", (alert_id,)).fetchone()[0]
        if f.failed or (known and VERDICTS.index(known) <= VERDICTS.index(f.verdict)):
            return
        with self.db:
            self.db.execute(
                "UPDATE alerts SET verdict=?, reason=?, reason_link=?, reason_published_at=? WHERE id=?",
                (f.verdict, f.summary, f.link, f.published_at, alert_id),
            )

    def sent(self, alert_id: int, at: datetime, price: float) -> None:
        with self.db:
            self.db.execute(
                "UPDATE alerts SET sent_at=?, sent_price=? WHERE id=?", (at.isoformat(timespec="seconds"), price, alert_id)
            )

    def searched(self, alert_id: int) -> bool:
        """Whether the web search for this alert was finished."""
        return bool(
            self.db.execute("SELECT 1 FROM sqlite_master WHERE name='findings'").fetchone()
            and self.db.execute("SELECT 1 FROM findings WHERE alert_id=? AND source='web'", (alert_id,)).fetchone()
        )

    def of_day(self, day: date) -> list[sqlite3.Row]:
        return self.db.execute("SELECT * FROM alerts WHERE day=? ORDER BY at", (day.isoformat(),)).fetchall()

    def settle(self, candles_of: Callable[[str, date], list[Candle]], day: date, now: int = SESSION_MINUTES) -> None:
        """Update the paper trades of one day. Fixed-time returns are filled in only after the close."""
        done = now >= SESSION_MINUTES
        which = f"({UNFINISHED} OR at_close IS NULL)" if done else UNFINISHED
        for r in self.db.execute(f"SELECT * FROM alerts WHERE day=? AND {which}", (day.isoformat(),)).fetchall():
            candles = candles_of(r["symbol"], day)
            if not candles:
                continue
            res = follow(candles, minute_of(datetime.fromisoformat(r["at"])), r["price"], now)
            o, sent_r = res.outcome, None
            if done and r["sent_at"]:
                sent_r = follow(candles, minute_of(datetime.fromisoformat(r["sent_at"])), r["sent_price"], now).net_r
            with self.db:
                self.db.execute(
                    "UPDATE alerts SET status=?, fill=?, exit=?, net_r=?, after_30=?, after_60=?, at_close=?, sent_net_r=? WHERE id=?",
                    (o.status, o.fill, o.exit, res.net_r, res.after_30, res.after_60, res.at_close if done else None, sent_r, r["id"]),
                )

    def unfinished_days(self, before: date) -> list[date]:
        rows = self.db.execute(f"SELECT DISTINCT day FROM alerts WHERE {UNFINISHED} AND day<?", (before.isoformat(),))
        return [date.fromisoformat(r[0]) for r in rows]

    def results(self) -> str:
        rows = [dict(r) for r in self.db.execute("SELECT * FROM alerts WHERE rules=?", (settings.rules(),))]
        text = f"All rallies, bought when seen, by what the AI found. Rules {settings.rules()}\n{table(rows)}"
        blank = {"after_30": None, "after_60": None, "at_close": None}
        if sent := [r | blank | {"net_r": r["sent_net_r"]} for r in rows if r["sent_at"]]:
            text += f"\n\nSent to you, bought when the message went out\n{table(sent)}"
        return text


def table(rows: list[dict], key: str = "verdict", kinds: tuple[str, ...] = VERDICTS) -> str:
    lines = [f"{'':14}{'alerts':>7}{'done':>6}{'won':>6}{'avg R':>8}{'± err':>7}{'+30m':>8}{'+60m':>8}{'close':>8}"]
    groups = [("all", rows)] + [(k, [r for r in rows if r[key] == k]) for k in kinds]
    for name, group in groups:
        if not group:
            continue
        rs = [r["net_r"] for r in group if r["net_r"] is not None]

        def mean(key: str) -> str:
            values = [r[key] for r in group if r[key] is not None]
            return f"{statistics.mean(values):+.2f}%" if values else "-"

        won = f"{sum(x > 0 for x in rs) / len(rs):.0%}" if rs else "-"
        average = f"{statistics.mean(rs):+.2f}" if rs else "-"
        error = f"{statistics.stdev(rs) / len(rs) ** 0.5:.2f}" if len(rs) > 1 else "-"
        lines.append(
            f"{name:14}{len(group):>7}{len(rs):>6}{won:>6}{average:>8}{error:>7}"
            f"{mean('after_30'):>8}{mean('after_60'):>8}{mean('at_close'):>8}"
        )
    return "\n".join(lines)
