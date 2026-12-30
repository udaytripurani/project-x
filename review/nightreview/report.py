"""What the saved reviews say about each rule, pattern and stop."""

from __future__ import annotations

import json
import re
import sqlite3
import statistics
from collections import Counter, defaultdict

ENOUGH = 30  # filled entries; below this a number is only a hint


def _line(label: str, rows: list[sqlite3.Row], field: str = "net_pct") -> str:
    done = [r[field] for r in rows if r[field] is not None]
    average = f"{statistics.mean(done):+.2f}%" if done else "-"
    error = f"{statistics.stdev(done) / len(done) ** 0.5:.2f}" if len(done) > 1 else "-"
    won = f"{sum(x > 0 for x in done) / len(done):.0%}" if done else "-"
    return f"{label[:52]:<52}{len(rows):>6}{len({(r['day'], r['symbol']) for r in rows}):>8}{len(done):>8}{won:>6}{average:>10}{error:>8}"


def rule(reason: str) -> str:
    """A rejection without its numbers, so that the same rule is counted together."""
    return re.sub(r"\s+", " ", re.sub(r"\(.*?\)|(?<=score )[\d.]+ (?=is)|(?<=at )[\d.]+ ", "", reason)).strip()


def text(db: sqlite3.Connection) -> str:
    rows = db.execute("SELECT * FROM entries ORDER BY at").fetchall()
    days = db.execute("SELECT * FROM days ORDER BY day").fetchall()
    if not days:
        return "Nothing reviewed yet. Run `nightreview run` after the market has closed."
    head = f"{'':<52}{'found':>6}{'stocks':>8}{'filled':>8}{'won':>6}{'average':>10}{'± error':>8}"
    out = [f"{len(days)} days reviewed, {days[0]['day']} to {days[-1]['day']}. Averages are after costs, per filled entry.\n", head]
    out += [_line("all entries, current stop", rows), _line("all entries, 2% stop", rows, "wide_net_pct")]
    out += [_line("signals sent", [r for r in rows if r["accepted"]]), _line("rejected", [r for r in rows if not r["accepted"]])]

    out.append("\nBy entry pattern")
    for name in sorted({r["setup"] for r in rows}):
        out.append(_line(f"  {name.replace('_', ' ')}", [r for r in rows if r["setup"] == name]))

    blocked = defaultdict(list)
    for r in rows:
        for name in {rule(x) for x in json.loads(r["reasons"])}:
            blocked[name].append(r)
    out.append("\nWhat each rule blocked (a rule helps if these did worse than the rest)")
    out += [_line(f"  {name}", found) for name, found in sorted(blocked.items(), key=lambda p: -len(p[1]))]

    risen = db.execute("SELECT * FROM risers").fetchall()
    out.append(f"\nStocks up 3% or more at the close: {len(risen)}")
    out += [f"{n:>6}  {reason}" for reason, n in Counter(r["reason"] for r in risen).most_common()]
    unread = sum(len(json.loads(d["no_price"])) for d in days)
    if unread:
        out.append(f"{unread} stock-days had no price, so a riser may be missing.")
    if sum(r["net_pct"] is not None for r in rows) < ENOUGH:
        out.append(f"\nFewer than {ENOUGH} filled entries: too few to change a rule. Entries on one stock and day are not independent.")
    return "\n".join(out)
