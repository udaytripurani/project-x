"""Storage for the WebSocket feed: its own file, so it can never lock or alter the live database."""

from __future__ import annotations

import json
import sqlite3
from collections import Counter
from datetime import date, timedelta
from pathlib import Path

from newstrade.wscandles import Bar, Ohlc

KEEP_DAYS = 10  # about 40 MB a day
SCHEMA = """
CREATE TABLE IF NOT EXISTS feed_candles (
    key TEXT NOT NULL, day TEXT NOT NULL, minute INTEGER NOT NULL,
    -- built from the prices we saw
    open REAL, high REAL, low REAL, close REAL, volume REAL, ticks INTEGER NOT NULL,
    whole INTEGER NOT NULL,        -- 0: we were not connected for all of this minute
    -- the finished candle sent by the exchange, or read from REST to fill a hole
    x_open REAL, x_high REAL, x_low REAL, x_close REAL, x_volume REAL,
    source TEXT NOT NULL,          -- ticks, flat, exchange or rest
    ready_ms INTEGER, settled_ms INTEGER,  -- after the end of the minute
    PRIMARY KEY (key, day, minute)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS feed_minutes (
    day TEXT NOT NULL, minute INTEGER NOT NULL, connected INTEGER NOT NULL, silent INTEGER NOT NULL,
    counts TEXT NOT NULL, latency TEXT NOT NULL, freshness TEXT NOT NULL, PRIMARY KEY (day, minute)
);
-- the uncached REST candle, read when the engine would read it; NULL prices mean REST had none
CREATE TABLE IF NOT EXISTS feed_quick (
    key TEXT NOT NULL, day TEXT NOT NULL, minute INTEGER NOT NULL,
    open REAL, high REAL, low REAL, close REAL, volume REAL, PRIMARY KEY (key, day, minute)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS feed_events (at TEXT NOT NULL, kind TEXT NOT NULL, detail TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS feed_days (day TEXT PRIMARY KEY, minutes INTEGER NOT NULL, keys TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS feed_checks (
    day TEXT NOT NULL, key TEXT NOT NULL, result TEXT NOT NULL, PRIMARY KEY (day, key)
);
CREATE TABLE IF NOT EXISTS feed_differences (
    day TEXT NOT NULL, key TEXT NOT NULL, minute INTEGER NOT NULL, ours TEXT NOT NULL, rest TEXT NOT NULL,
    PRIMARY KEY (day, key, minute)
);
"""
# After a restart, a minute seen in part must not replace one that was seen whole or settled.
_RANK = "({0}.whole + 2 * ({0}.source IN ('exchange','rest')))"
_SAVE = f"""
INSERT INTO feed_candles VALUES ({",".join("?" * 18)})
ON CONFLICT (key, day, minute) DO UPDATE SET
    open=excluded.open, high=excluded.high, low=excluded.low, close=excluded.close, volume=excluded.volume,
    ticks=excluded.ticks, whole=excluded.whole, x_open=excluded.x_open, x_high=excluded.x_high, x_low=excluded.x_low,
    x_close=excluded.x_close, x_volume=excluded.x_volume, source=excluded.source, ready_ms=excluded.ready_ms,
    settled_ms=excluded.settled_ms
WHERE {_RANK.format("excluded")} >= {_RANK.format("feed_candles")}
"""


class FeedStore:
    def __init__(self, path: Path | str):
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")  # fewer disk syncs, which matters on an SD card
        self.db.executescript(SCHEMA)

    def close(self) -> None:
        self.db.close()

    def begin(self, day: date, minutes: int, keys: list[str]) -> None:
        old = (day - timedelta(days=KEEP_DAYS)).isoformat()
        with self.db:
            for table in ("feed_candles", "feed_quick", "feed_minutes", "feed_differences"):
                self.db.execute(f"DELETE FROM {table} WHERE day<?", (old,))
            self.db.execute("INSERT OR REPLACE INTO feed_days VALUES (?,?,?)", (str(day), minutes, json.dumps(keys)))

    def save(self, day: date, changed: dict[str, list[Bar]]) -> None:
        rows = [
            (
                key, str(day), b.minute, *b.ours, b.ticks, b.whole, *(b.final or (None,) * 5),
                b.source, b.ready_ms, b.settled_ms,
            )
            for key, bars in changed.items()
            for b in bars
        ]  # fmt: skip
        with self.db:
            self.db.executemany(_SAVE, rows)

    def save_quick(self, day: date, minute: int, found: dict[str, Ohlc | None]) -> None:
        rows = [(key, str(day), minute, *(candle or (None,) * 5)) for key, candle in found.items()]
        with self.db:
            self.db.executemany("INSERT OR REPLACE INTO feed_quick VALUES (?,?,?,?,?,?,?,?)", rows)

    def quick(self, key: str, day: date) -> dict[int, Ohlc | None]:
        rows = self.db.execute(
            "SELECT minute,open,high,low,close,volume FROM feed_quick WHERE key=? AND day=?", (key, str(day))
        )
        return {r[0]: None if r[1] is None else Ohlc(*r[1:]) for r in rows}

    def save_minute(
        self, day: date, minute: int, connected: bool, silent: int, counts: Counter, latency: Counter, fresh: Counter
    ) -> None:
        old = self.db.execute("SELECT * FROM feed_minutes WHERE day=? AND minute=?", (str(day), minute)).fetchone()
        if old:  # the feed was restarted within this minute
            counts, latency, fresh = (
                new + Counter(json.loads(old[name]))
                for new, name in ((counts, "counts"), (latency, "latency"), (fresh, "freshness"))
            )
            connected = connected and bool(old["connected"])
        with self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO feed_minutes VALUES (?,?,?,?,?,?,?)",
                (str(day), minute, connected, silent, *(json.dumps(c) for c in (counts, latency, fresh))),
            )

    def event(self, at: str, kind: str, detail: str) -> None:
        with self.db:
            self.db.execute("INSERT INTO feed_events VALUES (?,?,?)", (at, kind, detail))

    def candles(self, key: str, day: date) -> dict[int, sqlite3.Row]:
        rows = self.db.execute("SELECT * FROM feed_candles WHERE key=? AND day=?", (key, str(day)))
        return {r["minute"]: r for r in rows}


def settled(row: sqlite3.Row) -> Ohlc:
    """The best candle we ended up with."""
    names = ("open", "high", "low", "close", "volume")
    return Ohlc(*(row[("" if row["x_close"] is None else "x_") + n] for n in names))
