"""Every rule of the scanner. All of them are provisional; results are kept per version."""

from __future__ import annotations

import hashlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]  # the newstrade repository
NEWS_DATA = ROOT / "data"  # read only
DATA = ROOT / "rally" / "data"

# What counts as a rally
MIN_MOVE_PCT = 3.0  # above the previous close
MIN_VS_NIFTY = 2.0  # percentage points
MIN_VOLUME_RATIO = 3.0  # today's volume so far against the usual volume by this minute
MAX_BELOW_HIGH_PCT = 1.0  # further below the day's high than this, the rally is already fading
MIN_VALUE_CRORE = 5.0  # traded so far
FIRST_MINUTE = 15  # 9:30; the opening minutes spike and reverse
LAST_MINUTE = 330  # 14:45
MAX_ALERTS_PER_DAY = 25

# Usual volume
VOLUME_DAYS = 20
MIN_VOLUME_DAYS = 10

# Paper trade: buy in the minute after the alert, sell at stop, target or 15:15
STOP_PCT = 1.5

RECHECK_MINUTES = 15  # look again for a reason that was not published yet


def rules() -> str:
    """Identifies the rules in force, so results under different rules are never mixed."""
    here = Path(__file__).parent
    return hashlib.sha256(b"".join((here / f"{n}.py").read_bytes() for n in ("settings", "detect", "paper"))).hexdigest()[:8]
