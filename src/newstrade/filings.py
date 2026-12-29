"""Read the text of exchange filing attachments."""

from __future__ import annotations

import io
import re
from urllib.parse import urlparse

import requests
from pypdf import PdfReader

from newstrade.feeds import USER_AGENT

ALLOWED_HOSTS = {"nsearchives.nseindia.com", "nsearchives.nseindia.in", "www.bseindia.com"}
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


_WORD = re.compile(r"[a-z]{3,}|\d[\d,.:]*\d|\d")
_ADDRESS_NUMBER = re.compile(r"\d{5,6}")  # postcodes and exchange codes differ between copies


def same_document(a: str, b: str, same_exchange: bool = False) -> bool:
    """Whether two attachments are one letter, allowing for the exchange it is addressed to.

    All other numbers must agree, since a company's letters about two orders can differ in little else.
    On one exchange only an identical letter counts, because similar ones are usually separate news.
    """
    words_a, words_b = set(_WORD.findall(a.lower())), set(_WORD.findall(b.lower()))
    if len(words_a) < 30 or len(words_b) < 30:
        return False

    def numbers(words: set[str]) -> set[str]:
        return {w for w in words if w[0].isdigit() and not _ADDRESS_NUMBER.fullmatch(w)}

    needed = 1.0 if same_exchange else 0.7
    return numbers(words_a) == numbers(words_b) and len(words_a & words_b) / len(words_a | words_b) >= needed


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
        return "", "attachment is not on an exchange's site"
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
