"""Read the text of NSE filing attachments."""

from __future__ import annotations

import io
import re
from urllib.parse import urlparse

import requests
from pypdf import PdfReader

from newstrade.feeds import USER_AGENT

ALLOWED_HOSTS = {"nsearchives.nseindia.com", "nsearchives.nseindia.in"}
MAX_BYTES = 15_000_000
MAX_PAGES = 6
MAX_CHARS = 9000
MIN_CHARS = 200  # less than this means a scanned image or an empty page

# Compliance filings that do not move prices. Checked against the feed's own wording.
ROUTINE = re.compile(
    r"trading window|newspaper (?:publication|advertisement)|loss of (?:share )?certificate|duplicate share"
    r"|certificate under (?:sebi|regulation)|regulation 74|investor (?:meet|conference|grievance)|analysts?[/ ]"
    r"|institutional investor|book closure|compliance certificate|esop|esps|allotment of (?:equity )?shares under"
    r"|change in (?:the )?(?:registered office|registrar)|postal ballot|scrutini[sz]er",
    re.I,
)


def is_routine(body: str) -> bool:
    return bool(ROUTINE.search(body))


def pdf_text(content: bytes) -> str:
    reader = PdfReader(io.BytesIO(content))
    pages = (page.extract_text() or "" for page in reader.pages[:MAX_PAGES])
    return re.sub(r"\s+", " ", " ".join(pages)).strip()[:MAX_CHARS]


def fetch_text(link: str) -> tuple[str, str]:
    """Return (text, problem). Exactly one of them is empty."""
    parsed = urlparse(link)
    if parsed.scheme != "https" or parsed.hostname not in ALLOWED_HOSTS:
        return "", "attachment is not on NSE's site"
    if not parsed.path.lower().endswith(".pdf"):
        return "", "attachment is not a PDF"
    try:
        with requests.get(link, headers={"User-Agent": USER_AGENT}, timeout=(5, 30), stream=True) as resp:
            if resp.status_code != 200:
                return "", f"attachment returned HTTP {resp.status_code}"
            content = b""
            for chunk in resp.iter_content(65536):
                content += chunk
                if len(content) > MAX_BYTES:
                    return "", "attachment is too large"
        text = pdf_text(content)
    except Exception as exc:  # noqa: BLE001 - PDFs fail in many ways; the item is flagged
        return "", f"attachment could not be read: {type(exc).__name__}"
    return (text, "") if len(text) >= MIN_CHARS else ("", "attachment has no readable text (scanned?)")
