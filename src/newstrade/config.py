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
RESULTS_MAX_AGE_DAYS = 60  # SEBI allows 45 days after a quarter and 60 after a year; later reports look back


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

# Signal rules (docs/SPEC.md sections 8 to 10). Changing any of these starts a new test run.
MIN_NQS = 70  # the same as the blend, so a high market score cannot make up for average news
MIN_MRS = 60
MIN_BLEND = 70
WEAK_MARKET_ADR = 0.5
SHARP_FALL_ADR = 1.25
WEAK_MARKET_MIN_MRS = 70
SHARP_FALL_MIN_MRS = 80
MAX_SPREAD_PCT = 0.15
MIN_TRADED_VALUE_CRORE = 10.0
MIN_STOP_PCT = 0.4
MAX_STOP_PCT = 1.5
TARGET_R = 2.0
NEWS_VALID_MINUTES = 120
LAST_SIGNAL_MINUTE = 345  # 15:00
# 14:50. Later news cannot be collected, analysed and set up before the last signal, so it also counts tomorrow.
LATE_NEWS_MINUTE = 335
CLOSE_OUT_MINUTE = 360  # 15:15
ENTRY_EXPIRY_MINUTES = 10
RUNAWAY_R = 0.25
MAX_ENTRY_DISTANCE_ADR = 0.15  # how far above the setup's trigger level an entry may be
STALE_QUOTE_SECONDS = 60
STALE_TRADE_SECONDS = 180

# Setups
RANGE_MINUTES = 10
RANGE_MAX_ADR = 0.25
RAISED_VOLUME = 1.5
PULLBACK_MIN, PULLBACK_MAX = 0.30, 0.60
PULLBACK_MIN_MOVE_ADR = 0.4
RECLAIM_MINUTES_BELOW = 5
MOMENTUM_MINUTES = 10
MOMENTUM_MIN_RVOL = 3.0
STOP_BUFFER_ADR = 0.02

# Paper results
COST_PCT = 0.10  # brokerage and taxes for a round trip, as a share of price
DEFAULT_SPREAD_PCT = 0.10  # when the live spread was not known
BASELINE_MIN_RVOL = 2.0
TEST_SIGNALS = 100
