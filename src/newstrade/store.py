"""SQLite storage for news items, events and feed health."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

from newstrade.events import event_text, event_type, same_event
from newstrade.feeds import FetchResult, Item
from newstrade.universe import Universe

LINK_WINDOW = timedelta(days=7)

SCHEMA = """
CREATE TABLE IF NOT EXISTS items (
    id TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    publisher TEXT NOT NULL,
    official INTEGER NOT NULL,
    exchange_filing INTEGER NOT NULL,
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    link TEXT NOT NULL,
    published_raw TEXT NOT NULL,
    published_at TEXT,             -- IST; NULL means unknown, so it cannot signal
    first_seen_at TEXT NOT NULL,
    backfill INTEGER NOT NULL      -- 1: already in the feed when we (re)started watching it
);
CREATE INDEX IF NOT EXISTS items_seen ON items(first_seen_at);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY,
    symbol TEXT NOT NULL,
    type TEXT NOT NULL,
    text TEXT NOT NULL,
    first_published_at TEXT,
    first_published_source TEXT,
    first_seen_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    has_official INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS events_symbol ON events(symbol, updated_at);
CREATE TABLE IF NOT EXISTS event_items (
    event_id INTEGER NOT NULL REFERENCES events(id),
    item_id TEXT NOT NULL REFERENCES items(id),
    PRIMARY KEY (event_id, item_id)
);
CREATE TABLE IF NOT EXISTS polls (
    source TEXT NOT NULL,
    checked_at TEXT NOT NULL,
    status TEXT NOT NULL,
    http_status INTEGER,
    item_count INTEGER NOT NULL,
    new_count INTEGER NOT NULL,
    latency_ms INTEGER NOT NULL,
    error TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS polls_source ON polls(source, checked_at);
CREATE TABLE IF NOT EXISTS feed_state (
    source TEXT PRIMARY KEY,
    etag TEXT,
    last_modified TEXT,
    last_ok_at TEXT NOT NULL
);
"""


def _iso(value: datetime | None) -> str | None:
    return value.isoformat(timespec="seconds") if value else None


class Store:
    def __init__(self, path: Path | str):
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)

    def close(self) -> None:
        self.db.close()

    def feed_state(self, source: str) -> tuple[str | None, str | None]:
        row = self.db.execute("SELECT etag, last_modified FROM feed_state WHERE source=?", (source,)).fetchone()
        return (row["etag"], row["last_modified"]) if row else (None, None)

    def save(self, result: FetchResult, universe: Universe) -> list[Item]:
        """Store one poll in one transaction and return the items not seen before."""
        name = result.source.name
        with self.db:
            new: list[Item] = []
            if result.status == "ok":
                backfill = self._is_backfill(result)
                # Oldest first, so the first report creates the event.
                for item in sorted(result.items, key=lambda i: i.published_at or i.first_seen_at):
                    if self._insert(item, backfill):
                        new.append(item)
                        for symbol in item.symbols:
                            self._link(item, symbol, universe.stocks[symbol].name)
            if result.status == "ok":
                self.db.execute(
                    "INSERT OR REPLACE INTO feed_state VALUES (?,?,?,?)",
                    (name, result.etag, result.last_modified, _iso(result.checked_at)),
                )
            elif result.status == "unchanged":
                self.db.execute(
                    "UPDATE feed_state SET last_ok_at=? WHERE source=?", (_iso(result.checked_at), name)
                )
            self.db.execute(
                "INSERT INTO polls VALUES (?,?,?,?,?,?,?,?)",
                (
                    name,
                    _iso(result.checked_at),
                    result.status,
                    result.http_status,
                    len(result.items),
                    len(new),
                    result.latency_ms,
                    result.error,
                ),
            )
        return new

    def _is_backfill(self, result: FetchResult) -> bool:
        """True after a gap in polling: new items may have been waiting, so delay is unknown."""
        row = self.db.execute(
            "SELECT last_ok_at FROM feed_state WHERE source=?", (result.source.name,)
        ).fetchone()
        if row is None:
            return True
        gap = result.checked_at - datetime.fromisoformat(row["last_ok_at"])
        return gap > timedelta(seconds=3 * result.source.poll_seconds)

    def _insert(self, item: Item, backfill: bool) -> bool:
        cur = self.db.execute(
            "INSERT OR IGNORE INTO items VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                item.id,
                item.source,
                item.publisher,
                item.official,
                item.exchange_filing,
                item.title,
                item.body,
                item.link,
                item.published_raw,
                _iso(item.published_at),
                _iso(item.first_seen_at),
                backfill,
            ),
        )
        return cur.rowcount == 1

    def _link(self, item: Item, symbol: str, company: str) -> None:
        """Attach the item to a matching recent event for the stock, or start a new event."""
        text = event_text(item.title, item.body, item.exchange_filing)
        when = item.published_at or item.first_seen_at
        rows = self.db.execute(
            "SELECT * FROM events WHERE symbol=? AND updated_at>=? ORDER BY updated_at DESC",
            (symbol, _iso(when - LINK_WINDOW)),
        ).fetchall()
        match = None
        for row in rows:
            # Two filings by one company on one exchange are separate events even when their
            # wording is identical, since many use the same standard sentence.
            if item.exchange_filing and self._has_filing(row["id"], item.publisher):
                continue
            if same_event(row["text"], text, company):
                match = row
                break

        if match is None:
            cur = self.db.execute(
                "INSERT INTO events (symbol, type, text, first_published_at, first_published_source,"
                " first_seen_at, updated_at, has_official) VALUES (?,?,?,?,?,?,?,?)",
                (
                    symbol,
                    event_type(text),
                    text,
                    _iso(item.published_at),
                    item.source if item.published_at else None,
                    _iso(item.first_seen_at),
                    _iso(when),
                    item.official,
                ),
            )
            event_id = cur.lastrowid
        else:
            event_id = match["id"]
            first_at, first_source = match["first_published_at"], match["first_published_source"]
            if item.published_at and (first_at is None or item.published_at < datetime.fromisoformat(first_at)):
                first_at, first_source = _iso(item.published_at), item.source
            self.db.execute(
                "UPDATE events SET first_published_at=?, first_published_source=?, updated_at=?,"
                " has_official=? WHERE id=?",
                (
                    first_at,
                    first_source,
                    max(match["updated_at"], _iso(when)),
                    match["has_official"] or item.official,
                    event_id,
                ),
            )
        self.db.execute("INSERT OR IGNORE INTO event_items VALUES (?,?)", (event_id, item.id))

    def merge(self, keep: int, drop: int) -> None:
        """Move everything known about one event into another."""
        a, b = (self.db.execute("SELECT * FROM events WHERE id=?", (i,)).fetchone() for i in (keep, drop))
        dated = [e for e in (a, b) if e["first_published_at"]]
        first = min(dated, key=lambda e: datetime.fromisoformat(e["first_published_at"]), default=a)
        with self.db:
            self.db.execute("UPDATE OR IGNORE event_items SET event_id=? WHERE event_id=?", (keep, drop))
            self.db.execute("DELETE FROM event_items WHERE event_id=?", (drop,))
            self.db.execute(
                "UPDATE events SET first_published_at=?, first_published_source=?, first_seen_at=?, updated_at=?,"
                " has_official=? WHERE id=?",
                (
                    first["first_published_at"],
                    first["first_published_source"],
                    min(a["first_seen_at"], b["first_seen_at"]),
                    max(a["updated_at"], b["updated_at"]),
                    a["has_official"] or b["has_official"],
                    keep,
                ),
            )
            self.db.execute("DELETE FROM events WHERE id=?", (drop,))

    def _has_filing(self, event_id: int, exchange: str) -> bool:
        return (
            self.db.execute(
                "SELECT 1 FROM event_items JOIN items ON items.id=item_id"
                " WHERE event_id=? AND exchange_filing=1 AND publisher=? LIMIT 1",
                (event_id, exchange),
            ).fetchone()
            is not None
        )
