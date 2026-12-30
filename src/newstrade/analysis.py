"""Turn collected events into analysed, scored events."""

from __future__ import annotations

import hashlib
import json
import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from datetime import date, datetime, timedelta

from newstrade import config, filings, llm, scoring, upstox
from newstrade.feeds import IST
from newstrade.store import Store
from newstrade.universe import Universe

log = logging.getLogger("newstrade")

SCHEMA = """
CREATE TABLE IF NOT EXISTS financials (
    symbol TEXT PRIMARY KEY, period_end TEXT, basis TEXT, revenue REAL, profit REAL, fetched_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS filing_texts (item_id TEXT PRIMARY KEY, text TEXT NOT NULL, problem TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS llm_calls (
    id INTEGER PRIMARY KEY, event_id INTEGER NOT NULL, called_at TEXT NOT NULL, model TEXT NOT NULL,
    supplier TEXT NOT NULL, prompt_version TEXT NOT NULL, prompt TEXT NOT NULL, reply TEXT NOT NULL,
    error TEXT NOT NULL, cost_usd REAL NOT NULL, latency_ms INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS analyses (
    event_id INTEGER PRIMARY KEY REFERENCES events(id), input_hash TEXT NOT NULL, analysed_at TEXT NOT NULL,
    status TEXT NOT NULL, confidence TEXT NOT NULL, sentiment TEXT NOT NULL, category TEXT NOT NULL,
    about_company INTEGER NOT NULL, summary TEXT NOT NULL, nqs INTEGER NOT NULL, facts TEXT NOT NULL,
    score TEXT NOT NULL, flags TEXT NOT NULL
);
-- Every analysis ever made, since `analyses` keeps only the latest. `saved_at` is when it took effect.
CREATE TABLE IF NOT EXISTS analysis_versions (
    id INTEGER PRIMARY KEY, saved_at TEXT NOT NULL, prompt_version TEXT NOT NULL, event_id INTEGER NOT NULL,
    input_hash TEXT NOT NULL, status TEXT NOT NULL, sentiment TEXT NOT NULL, category TEXT NOT NULL,
    about_company INTEGER NOT NULL, summary TEXT NOT NULL, nqs INTEGER NOT NULL, facts TEXT NOT NULL,
    score TEXT NOT NULL, flags TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS analysis_versions_event ON analysis_versions(event_id, saved_at);
"""
# Analyses made before versions were kept. The LLM call tells when the latest one was made.
KEEP_CURRENT = """
INSERT INTO analysis_versions (saved_at, prompt_version, event_id, input_hash, status, sentiment, category,
    about_company, summary, nqs, facts, score, flags)
SELECT COALESCE(c.called_at, a.analysed_at), COALESCE(c.prompt_version, ''), a.event_id, a.input_hash, a.status,
    a.sentiment, a.category, a.about_company, a.summary, a.nqs, a.facts, a.score, a.flags
FROM analyses a
LEFT JOIN llm_calls c ON c.id=(SELECT MAX(id) FROM llm_calls WHERE event_id=a.event_id AND error='')
WHERE a.event_id NOT IN (SELECT event_id FROM analysis_versions)
"""
FINANCIALS_REFRESH = timedelta(days=30)
MAX_REPORTS_PER_EVENT = 5
SAME_ORDER = timedelta(days=7)  # reports this close together with one amount are about one order
COPY_WINDOW = timedelta(hours=2)  # how far apart the exchanges may publish one filing
VAGUE_CHARS = 40  # a filing described in less than this says nothing by itself
MAX_FAILURES_PER_DAY = 3  # stop paying for an event the LLM cannot handle
# News since a time: first reported after it, or first reported earlier but officially confirmed after it.
RECENT = (
    "(e.first_published_at>=:since OR EXISTS (SELECT 1 FROM event_items x JOIN items i ON i.id=x.item_id"
    " WHERE x.event_id=e.id AND i.official=1 AND i.published_at>=:since))"
)
# Feeds whose items are routine disclosures rather than catalysts.
SKIPPED_SOURCES = ("nse_insider_trading", "nse_shareholding", "nse_corporate_actions", "nse_board_meetings")


class Analyser:
    def __init__(self, store: Store, universe: Universe):
        self.store, self.db, self.universe = store, store.db, universe
        self.db.executescript(SCHEMA)
        with self.db:
            self.db.execute(KEEP_CURRENT)

    # Company financials

    def refresh_financials(self, now: datetime, symbols: list[str] | None = None) -> tuple[int, int]:
        """Update missing or old figures. Returns (stocks checked, stocks that failed)."""
        cutoff = (now - FINANCIALS_REFRESH).isoformat()
        fresh = {r[0] for r in self.db.execute("SELECT symbol FROM financials WHERE fetched_at>=?", (cutoff,))}
        wanted = [s for s in (symbols or self.universe.stocks) if s not in fresh]
        failed = 0

        def one(symbol: str) -> tuple[str, upstox.Financials | None, str]:
            try:
                return symbol, upstox.fetch_financials(self.universe.stocks[symbol].isin), ""
            except Exception as exc:  # noqa: BLE001 - one bad stock must not stop the rest
                return symbol, None, f"{type(exc).__name__}: {str(exc)[:120]}"

        with ThreadPoolExecutor(3) as pool:
            for symbol, found, error in pool.map(one, wanted):
                if error:
                    failed += 1
                    log.info("financials for %s failed: %s", symbol, error)
                    continue
                with self.db:
                    self.db.execute(
                        "INSERT OR REPLACE INTO financials VALUES (?,?,?,?,?,?)",
                        (
                            symbol,
                            found.period_end.isoformat() if found else None,
                            found.basis if found else None,
                            found.revenue if found else None,
                            found.profit if found else None,
                            now.isoformat(),
                        ),
                    )
        return len(wanted), failed

    def _financials(self, symbol: str) -> upstox.Financials | None:
        r = self.db.execute("SELECT * FROM financials WHERE symbol=?", (symbol,)).fetchone()
        if r is None or r["revenue"] is None:
            return None
        return upstox.Financials(date.fromisoformat(r["period_end"]), r["basis"], r["revenue"], r["profit"])

    # Events

    def candidates(self, since: datetime) -> list[dict]:
        """Events reported or confirmed after `since`, filings first, without routine ones."""
        rows = self.db.execute(
            f"SELECT e.* FROM events e WHERE {RECENT} ORDER BY has_official DESC, first_published_at DESC",
            {"since": since.isoformat(timespec="seconds")},
        ).fetchall()
        found = []
        for event in rows:
            items = self.db.execute(
                "SELECT items.* FROM event_items JOIN items ON items.id=item_id WHERE event_id=?"
                " ORDER BY official DESC, published_at",
                (event["id"],),
            ).fetchall()
            if all(
                i["source"] in SKIPPED_SOURCES or (i["exchange_filing"] and filings.is_routine(i["body"]))
                for i in items
            ):
                continue
            found.append({"event": event, "items": items})
        return found

    def join_copies(self, since: datetime) -> int:
        """Join events whose filings are the same letter, such as one sent to both exchanges."""
        filed: dict[str, list[dict]] = {}
        for c in self.candidates(since):
            if any(i["exchange_filing"] for i in c["items"]):
                filed.setdefault(c["event"]["symbol"], []).append(c)
        joined = 0
        for group in filed.values():
            group.sort(key=lambda c: c["event"]["id"])
            kept: list[dict] = []
            for c in group:
                original = next((k for k in kept if self._is_copy(k, c)), None)
                if original is None:
                    kept.append(c)
                    continue
                keep, drop = original["event"]["id"], c["event"]["id"]
                old = self.db.execute("SELECT input_hash FROM analyses WHERE event_id=?", (keep,)).fetchone()
                current = old and old["input_hash"] == self._digest(original["items"])
                self.store.merge(keep, drop)
                original["items"] = [*original["items"], *c["items"]]
                if current:  # a copy adds no facts, so the analysis still stands
                    with self.db:
                        self.db.execute(
                            "UPDATE analyses SET input_hash=? WHERE event_id=?", (self._digest(original["items"]), keep)
                        )
                joined += 1
        return joined

    def _is_copy(self, a: dict, b: dict) -> bool:
        # An event that was already analysed may have given a signal, so it is never removed.
        if self.db.execute("SELECT 1 FROM analyses WHERE event_id=?", (b["event"]["id"],)).fetchone():
            return False
        if all(not i["exchange_filing"] for i in b["items"]) or any(not i["official"] for i in b["items"]):
            return False
        times = [datetime.fromisoformat(e["event"]["first_published_at"]) for e in (a, b)]
        if abs(times[0] - times[1]) > COPY_WINDOW:
            return False
        ours, theirs = ([i for i in e["items"] if i["exchange_filing"]] for e in (a, b))
        return any(
            filings.same_document(self._filing_text(x)[0], self._filing_text(y)[0], x["publisher"] == y["publisher"])
            for x in ours
            for y in theirs
        )

    def _vague_and_routine(self, items) -> bool:
        """BSE often describes a filing as "Please find attached". Then the letter itself is checked."""
        return all(
            i["exchange_filing"] and len(i["body"]) < VAGUE_CHARS and filings.is_routine(self._filing_text(i)[0][:1500])
            for i in items
        )

    @staticmethod
    def _digest(items) -> str:
        parts = [llm.PROMPT_VERSION, config.LLM_MODEL, *sorted(i["id"] for i in items)]
        return hashlib.sha256("|".join(parts).encode()).hexdigest()

    def _filing_text(self, item) -> tuple[str, str]:
        row = self.db.execute("SELECT text, problem FROM filing_texts WHERE item_id=?", (item["id"],)).fetchone()
        if row and row["text"]:
            return row["text"], ""
        if row and "HTTP" not in row["problem"] and "could not be read" not in row["problem"]:
            return "", row["problem"]  # a scan stays a scan
        text, problem = filings.fetch_text(item["link"])
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO filing_texts VALUES (?,?,?)", (item["id"], text, problem))
        return text, problem

    def _source_text(self, items) -> tuple[str, list[str]]:
        blocks, flags = [], []
        for item in items[:MAX_REPORTS_PER_EVENT]:
            block = f"[{item['publisher']}, {item['published_at'] or 'time unknown'}] {item['title']}. {item['body'][:1500]}"
            if item["exchange_filing"]:
                text, problem = self._filing_text(item)
                if problem:
                    flags.append(problem)
                else:
                    block += f"\nFiling text: {text}"
            blocks.append(block)
        return "\n\n".join(blocks), flags

    def _earlier(self, event) -> list[str]:
        """What we already knew about this company in the 30 days before this event."""
        start = datetime.fromisoformat(event["first_published_at"])
        rows = self.db.execute(
            "SELECT text, first_published_at FROM events WHERE symbol=? AND id!=? AND first_published_at<?"
            " AND first_published_at>=? ORDER BY first_published_at DESC LIMIT 8",
            (event["symbol"], event["id"], event["first_published_at"], (start - timedelta(days=30)).isoformat()),
        )
        return [f"{r['first_published_at'][:10]}: {r['text'][:160]}" for r in rows]

    def _repeated(self, event, facts: dict, amount: float | None) -> bool:
        """An earlier analysed event with the same category and amount, or a filing of the same results."""
        rows = self.db.execute(
            "SELECT facts, score, has_official FROM analyses JOIN events ON events.id=event_id"
            " WHERE symbol=? AND events.id!=? AND category=? AND first_published_at<?",
            (event["symbol"], event["id"], facts["category"], event["first_published_at"]),
        ).fetchall()
        if facts["category"] == "earnings" and facts["results_period_quote"]:
            today = datetime.fromisoformat(event["first_published_at"]).date()
            period = scoring.results_period(facts["results_period_quote"], today)
            for r in rows if period else ():
                old = json.loads(r["facts"])
                # A filing without the profit change was not the whole news, so it does not count.
                if r["has_official"] and old["profit_change_quote"] and old.get("results_period_quote"):
                    if scoring.results_period(old["results_period_quote"], today) == period:
                        return True
        if amount is None:
            return False
        earlier = (json.loads(r["score"])["amount_crore"] for r in rows)
        return any(e is not None and abs(e - amount) <= 0.02 * amount for e in earlier)

    def _other_reports(self, event) -> list[str]:
        """Every report on this company from about the same time, whichever event it was filed under."""
        when = datetime.fromisoformat(event["first_published_at"])
        rows = self.db.execute(
            "SELECT DISTINCT title, body FROM items JOIN event_items ON item_id=items.id JOIN events ON events.id=event_id"
            " WHERE symbol=? AND published_at BETWEEN ? AND ?",
            (event["symbol"], (when - SAME_ORDER).isoformat(), (when + SAME_ORDER).isoformat()),
        )
        return [f"{r['title']}. {r['body']}" for r in rows]

    def budget_left(self, now: datetime) -> int:
        """LLM calls still allowed today by the call limit and the spending cap."""
        calls, spent = self.db.execute(
            "SELECT COUNT(*), COALESCE(SUM(cost_usd),0) FROM llm_calls WHERE called_at>=?",
            (now.date().isoformat(),),
        ).fetchone()
        by_cost = int((config.LLM_DAILY_CAP_USD - spent) / config.LLM_REQUEST_CAP_USD)
        return max(0, min(config.LLM_DAILY_CALL_LIMIT - calls, by_cost))

    def analyse(self, since: datetime, now: datetime, api_key: str, limit: int) -> dict[str, int]:
        self.join_copies(since)
        counts = {"events": 0, "analysed": 0, "unchanged": 0, "failed": 0, "waiting": 0, "no_funds": 0, "gave_up": 0, "routine": 0}
        jobs = []
        room = min(limit, self.budget_left(now))
        for c in self.candidates(since):
            counts["events"] += 1
            event, items = c["event"], c["items"]
            digest = self._digest(items)
            done = self.db.execute("SELECT input_hash FROM analyses WHERE event_id=?", (event["id"],)).fetchone()
            if done and done["input_hash"] == digest:
                counts["unchanged"] += 1
                continue
            if self._vague_and_routine(items):
                counts["routine"] += 1
                continue
            failures = self.db.execute(
                "SELECT COUNT(*) FROM llm_calls WHERE event_id=? AND error!='' AND called_at>=?",
                (event["id"], now.date().isoformat()),
            ).fetchone()[0]
            if failures >= MAX_FAILURES_PER_DAY:
                counts["gave_up"] += 1
                continue
            if len(jobs) >= room:
                counts["waiting"] += 1
                continue
            source, flags = self._source_text(items)
            company = self.universe.stocks[event["symbol"]].name
            prompt = llm.build_prompt(company, event["symbol"], source, self._earlier(event))
            jobs.append((event, items, digest, source, flags, prompt))

        out_of_funds = threading.Event()

        def ask(job) -> llm.Reply | None:
            if out_of_funds.is_set():
                return None
            reply = llm.extract(job[5], api_key)
            if reply.error == llm.NO_FUNDS:
                out_of_funds.set()
                return None
            return reply

        with ThreadPoolExecutor(4) as pool:
            replies = pool.map(ask, jobs)
            for (event, items, digest, source, flags, prompt), reply in zip(jobs, replies):
                if reply is None:
                    counts["waiting"] += 1
                    continue
                with self.db:
                    self.db.execute(
                        "INSERT INTO llm_calls (event_id, called_at, model, supplier, prompt_version, prompt, reply,"
                        " error, cost_usd, latency_ms) VALUES (?,?,?,?,?,?,?,?,?,?)",
                        (
                            event["id"], datetime.now(IST).isoformat(), config.LLM_MODEL, reply.supplier,
                            llm.PROMPT_VERSION, prompt, reply.raw, reply.error, reply.cost_usd, reply.latency_ms,
                        ),
                    )  # fmt: skip
                    if reply.data is None:
                        counts["failed"] += 1
                        log.warning("analysis of %s event %d failed: %s", event["symbol"], event["id"], reply.error)
                        continue
                    self._save(event, items, digest, source, flags, reply.data, now)
                    counts["analysed"] += 1
        if out_of_funds.is_set():
            counts["no_funds"] = 1
            log.error("the LLM account has no balance left; add funds, then run this again")
        return counts

    def _save(self, event, items, digest: str, source: str, flags: list[str], raw: dict, now: datetime) -> None:
        facts, quote_flags = scoring.check_quotes(raw, source)
        publishers = {i["publisher"] for i in items if not i["official"]}
        status = scoring.verification(bool(event["has_official"]), publishers, facts)
        amount = scoring.to_crore(facts["main_amount_quote"]) if facts["main_amount_quote"] else None
        if amount and facts["main_amount_kind"] == "order_value" and facts["contract_years"] is None:
            facts["contract_years"] = scoring.length_reported(amount, self._other_reports(event))
            if facts["contract_years"]:
                quote_flags.append(f"contract length of {facts['contract_years']:g} years is from another report")
        score = scoring.news_quality(
            facts,
            self._financials(event["symbol"]),
            now.date(),
            (now - datetime.fromisoformat(event["first_published_at"])).days,
            self._repeated(event, facts, amount),
        )
        # A later report updates the analysis but not the time we first had one.
        first = self.db.execute("SELECT analysed_at FROM analyses WHERE event_id=?", (event["id"],)).fetchone()
        analysed_at = first["analysed_at"] if first else datetime.now(IST).isoformat()
        self.db.execute(
            "INSERT OR REPLACE INTO analyses VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                event["id"], digest, analysed_at, status, scoring.CONFIDENCE.get(status, "low"),
                facts["sentiment"], facts["category"], facts["about_company"], facts["summary"], score.total,
                json.dumps(facts), json.dumps(asdict(score)), json.dumps(flags + quote_flags + score.flags),
            ),
        )  # fmt: skip
        self.db.execute(
            "INSERT INTO analysis_versions (saved_at, prompt_version, event_id, input_hash, status, sentiment, category,"
            " about_company, summary, nqs, facts, score, flags) SELECT ?, ?, event_id, input_hash, status, sentiment,"
            " category, about_company, summary, nqs, facts, score, flags FROM analyses WHERE event_id=?",
            (datetime.now(IST).isoformat(), llm.PROMPT_VERSION, event["id"]),
        )


def qualifying(store: Store, since: datetime) -> tuple[list[dict], dict[str, int]]:
    """Every event worth watching, best first, and why the others were left out."""
    rows = store.db.execute(
        "SELECT a.*, e.symbol, e.first_published_at, e.first_seen_at, (SELECT link FROM event_items x JOIN items i ON i.id=x.item_id"
        " WHERE x.event_id=e.id ORDER BY official DESC, published_at LIMIT 1) AS link"
        f" FROM analyses a JOIN events e ON e.id=a.event_id WHERE {RECENT} ORDER BY nqs DESC",
        {"since": since.isoformat(timespec="seconds")},
    ).fetchall()
    # Bad news about a stock overrides good news about it.
    negative = {
        r["symbol"]
        for r in rows
        if r["about_company"] and r["sentiment"] == "negative" and r["status"] in scoring.CONFIDENCE
    }
    kept: list[dict] = []
    left_out: dict[str, int] = {}
    for r in rows:
        reason = ""
        if not r["about_company"]:
            reason = "not mainly about the company"
        elif r["status"] not in scoring.CONFIDENCE:
            reason = r["status"].lower()
        elif r["symbol"] in negative:
            reason = "negative news"
        elif r["sentiment"] != "positive":
            reason = "neutral news"
        elif r["category"] in ("analyst_view", "price_commentary"):
            reason = "opinion or price commentary"
        if reason:
            left_out[reason] = left_out.get(reason, 0) + 1
            continue
        kept.append(dict(r))
    return sorted(kept, key=lambda r: (r["status"] != "CONFIRMED", -r["nqs"])), left_out


def watchlist(store: Store, since: datetime) -> tuple[list[dict], dict[str, int]]:
    """Best event per stock, confirmed stocks first, and why the others were left out."""
    rows, left_out = qualifying(store, since)
    best: dict[str, dict] = {}
    for r in rows:
        best.setdefault(r["symbol"], r)
    return list(best.values()), left_out
