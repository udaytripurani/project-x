"""Read-only Upstox calls: news, company financials and market holidays."""

from __future__ import annotations

import os
import threading
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta

import requests

from newstrade import config
from newstrade.config import UPSTOX_URL
from newstrade.universe import Universe

NEWS_BATCH = 30  # Upstox's limit per request
MIN_GAP_SECONDS = 0.14  # Upstox allows 500 calls a minute; this keeps us near 430

_lock = threading.Lock()
_next_call = 0.0


def _pace() -> None:
    global _next_call
    with _lock:
        start = max(time.monotonic(), _next_call)
        _next_call = start + MIN_GAP_SECONDS
    time.sleep(max(0.0, start - time.monotonic()))


def get(path: str, params: dict[str, str] | None = None) -> dict:
    token = os.environ.get("UPSTOX_ANALYTICS_TOKEN", "")
    if not token:
        raise RuntimeError("UPSTOX_ANALYTICS_TOKEN is not set")
    _pace()
    resp = requests.get(
        UPSTOX_URL + path,
        params=params,
        headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
        timeout=(5, 20),
    )
    resp.raise_for_status()
    return resp.json()


def news_articles(universe: Universe) -> list[dict]:
    """Recent articles for every stock, each article once."""
    isins = [s.isin for s in universe.stocks.values()]
    articles: dict[str, dict] = {}
    for i in range(0, len(isins), NEWS_BATCH):
        keys = ",".join(f"NSE_EQ|{isin}" for isin in isins[i : i + NEWS_BATCH])
        data = get("/v2/news", {"category": "instrument_keys", "instrument_keys": keys})["data"]
        for rows in (data or {}).values():
            for row in rows:
                articles[row["article_link"]] = row
    return list(articles.values())


@dataclass(frozen=True)
class Financials:
    period_end: date
    basis: str
    revenue: float  # in crore
    profit: float | None


def _period_end(label: str) -> date:
    first = datetime.strptime(label, "%b %Y").date()
    return (first.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)


def pick_financials(statements: dict[str, dict]) -> Financials | None:
    """Choose one year of figures from {"consolidated": data, "standalone": data}.

    Takes the newest year with real revenue, then prefers consolidated, then the detailed
    statement: Upstox's summary "revenue" includes other income, and some statements are
    empty or belong to a shell company with zero revenue.
    """
    options: list[tuple[tuple, Financials]] = []
    for basis, data in statements.items():
        lines = {row["particular"]: row["history"] for row in data.get("full_statement") or []}
        summary = {row["category"]: row["history"] for row in data.get("income_statement") or []}
        for rank, revenue_rows, profit_rows in (
            (2, lines.get("Revenue"), lines.get("Profit After Tax")),
            (1, lines.get("Total Revenue"), lines.get("Profit After Tax")),
            (0, summary.get("revenue"), summary.get("net_profit")),
        ):
            profits = {r["period"]: r.get("value") for r in profit_rows or []}
            for row in revenue_rows or []:
                if (row.get("value") or 0) > 0:
                    found = Financials(_period_end(row["period"]), basis, row["value"], profits.get(row["period"]))
                    options.append(((found.period_end, basis == "consolidated", rank), found))
    return max(options, key=lambda o: o[0])[1] if options else None


def fetch_financials(isin: str) -> Financials | None:
    statements = {
        basis: get(
            f"/v2/fundamentals/{isin}/income-statement", {"type": basis, "time_period": "yearly", "fs": "true"}
        ).get("data")
        or {}
        for basis in ("consolidated", "standalone")
    }
    return pick_financials(statements)


def nse_holidays() -> set[date]:
    return {
        date.fromisoformat(row["date"])
        for row in get("/v2/market/holidays")["data"]
        if "NSE" in row["closed_exchanges"]
    }


def previous_close(now: datetime, holidays: set[date]) -> datetime:
    """The most recent 15:30 close on a trading day before now."""
    day = now.date()
    while True:
        close = datetime(day.year, day.month, day.day, 15, 30, tzinfo=now.tzinfo)
        if close <= now and day.weekday() < 5 and day not in holidays:
            return close
        day -= timedelta(days=1)


def news_start(now: datetime, holidays: set[date]) -> datetime:
    """When news for the next session begins: shortly before the last close, when it was too late to signal."""
    opening = previous_close(now, holidays).replace(hour=9, minute=15)
    return opening + timedelta(minutes=config.LATE_NEWS_MINUTE)
