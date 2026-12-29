"""NSE's daily list of stocks under surveillance or in trade-to-trade series."""

from __future__ import annotations

import csv
import io
import logging
from datetime import date, timedelta

import requests

from newstrade.feeds import USER_AGENT

log = logging.getLogger("newstrade")
URL = "https://nsearchives.nseindia.com/content/cm/REG_IND{:%d%m%y}.csv"
CLEAR = "100"  # NSE's code for "not applicable"
MEASURES = {
    "GSM": "GSM",
    "Long_Term_Additional_Surveillance_Measure (Long Term ASM)": "long-term ASM",
    "Short_Term_Additional_Surveillance_Measure (Short Term ASM)": "short-term ASM",
    "ESM": "ESM",
    "Insolvency_Resolution_Process(IRP)": "insolvency",
    "ICA": "ICA",
    "Default": "default",
}


def parse(text: str) -> dict[str, str]:
    """Symbol to reason; an empty reason means clear."""
    rows = list(csv.DictReader(io.StringIO(text)))
    if len(rows) < 1500 or not {"Symbol", "Series", *MEASURES} <= set(rows[0]):
        raise ValueError("surveillance file is not in the expected format")
    found: dict[str, str] = {}
    for row in rows:
        listed = [name for column, name in MEASURES.items() if (row[column] or CLEAR).strip() != CLEAR]
        if row["Series"].strip() in ("BE", "BZ"):
            listed.append("trade-to-trade")
        reason = f"under surveillance: {', '.join(listed)}" if listed else ""
        found[row["Symbol"].strip()] = found.get(row["Symbol"].strip()) or reason
    return found


def load(today: date, last_session: date) -> dict[str, str] | None:
    """The newest file, no older than the last finished session. None if there is none."""
    day = today
    while day >= last_session:
        try:
            resp = requests.get(URL.format(day), headers={"User-Agent": USER_AGENT}, timeout=(5, 20))
            if resp.status_code == 200:
                return parse(resp.text)
        except (requests.RequestException, ValueError) as exc:
            log.warning("surveillance file for %s failed: %s", day, type(exc).__name__)
        day -= timedelta(days=1)
    return None
