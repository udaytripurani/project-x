"""Settings and secrets. Every provisional number from docs/SPEC.md used so far lives here."""

from __future__ import annotations

import os
from pathlib import Path

# LLM. One fixed supplier, because switching supplier can change the answers.
LLM_URL = "https://router.inference.ai.exchange/v1/chat/completions"
LLM_MODEL = "deepseek-v4.1-flash"
LLM_SUPPLIER = "zerogpu"
LLM_MAX_OUTPUT_TOKENS = 1200
LLM_REQUEST_CAP_USD = 0.004
LLM_DAILY_CALL_LIMIT = 400
LLM_DAILY_CAP_USD = 0.50

UPSTOX_URL = "https://api.upstox.com"

# Only for comparing a foreign-currency order with company size, so a rough rate is enough.
USD_INR = 90.0

# News Quality Score: points per component, 100 in total.
SIZE_POINTS = 40
CATEGORY_POINTS = 20
NEWNESS_POINTS = 20
STAGE_POINTS = 10
DETAIL_POINTS = 10
FULL_SIZE_REVENUE_SHARE = 0.20  # an amount this large against yearly revenue earns full size points
FULL_SIZE_PROFIT_CHANGE = 50.0  # percent
FINANCIALS_MAX_AGE_MONTHS = 21


def load_env(path: Path = Path(".env")) -> None:
    """Read KEY=value lines into the environment. Existing variables win."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            value = value.strip().strip("\"'")
            if value:
                os.environ.setdefault(key.strip(), value)


def secret(name: str) -> str:
    value = os.environ.get(name, "")
    if not value:
        raise SystemExit(f"{name} is missing. Add it to .env (see .env.example).")
    return value

# Market reaction and price extension
HISTORY_DAYS = 95  # calendar days of 1-minute candles, about 60 sessions
MIN_SESSIONS = 20  # with fewer, use other stocks in the sector
VOLUME_SESSIONS = 20
EARLY_PERCENTILE = 80.0
EXTENDED_PERCENTILE = 95.0
MAX_MONITORED = 25  # keeps candle and quote polling inside Upstox's 2,000 calls per 30 minutes
QUOTE_SECONDS = 10
