"""News source registry. Adapted from stockpro.news_sources.

Left out on purpose (docs/SPEC.md section 3): the exchanges' JSON endpoints, and
publishers that block automated clients (Moneycontrol, Financial Express, NDTV Profit,
Business Standard) or return no valid feed (ThePrint).
"""

from __future__ import annotations

from dataclasses import dataclass

NSE_RSS = "https://nsearchives.nseindia.com/content/RSS/"


@dataclass(frozen=True)
class Source:
    name: str
    publisher: str
    url: str
    official: bool = False
    # Exchange filings: the title is only the company name and the news is in the body or attachment.
    exchange_filing: bool = False
    # False when a feed's publish times cannot be trusted. Such items can never signal.
    reliable_times: bool = True
    poll_seconds: int = 120
    kind: str = "rss"  # or "upstox"


def _nse(name: str, file: str, reliable_times: bool = True) -> Source:
    return Source(
        name,
        "NSE",
        NSE_RSS + file,
        official=True,
        exchange_filing=True,
        reliable_times=reliable_times,
        poll_seconds=60,
    )


SOURCES: tuple[Source, ...] = (
    Source("upstox_news", "Upstox", "https://api.upstox.com/v2/news", kind="upstox"),
    _nse("nse_announcements", "Online_announcements.xml"),
    # Companies often file here a few minutes before NSE.
    Source(
        "bse_announcements",
        "BSE",
        "https://www.bseindia.com/data/xml/announcements.xml",
        official=True,
        exchange_filing=True,
        poll_seconds=60,
    ),
    # These two show 12-hour clock times without AM/PM in places.
    _nse("nse_corporate_actions", "Corporate_action.xml", reliable_times=False),
    _nse("nse_insider_trading", "Insider_Trading.xml", reliable_times=False),
    _nse("nse_board_meetings", "Board_Meetings.xml"),
    _nse("nse_financial_results", "Financial_Results.xml"),
    _nse("nse_shareholding", "Shareholding_Pattern.xml"),
    # SEBI publishes a date only, with no time.
    Source("sebi", "SEBI", "https://www.sebi.gov.in/sebirss.xml", official=True, reliable_times=False),
    Source("rbi_press", "RBI", "https://www.rbi.org.in/pressreleases_rss.xml", official=True),
    Source("rbi_notifications", "RBI", "https://www.rbi.org.in/notifications_rss.xml", official=True),
    Source("businessline_markets", "BusinessLine", "https://www.thehindubusinessline.com/markets/feeder/default.rss"),
    Source("businessline_companies", "BusinessLine", "https://www.thehindubusinessline.com/companies/feeder/default.rss"),
    Source("et_markets", "Economic Times", "https://economictimes.indiatimes.com/markets/rssfeeds/1977021501.cms"),
    Source("et_stocks", "Economic Times", "https://economictimes.indiatimes.com/markets/stocks/rssfeeds/2146842.cms"),
    Source("cnbctv18_market", "CNBC-TV18", "https://www.cnbctv18.com/commonfeeds/v1/cne/rss/market.xml"),
    Source("cnbctv18_business", "CNBC-TV18", "https://www.cnbctv18.com/commonfeeds/v1/cne/rss/business.xml"),
    Source("mint_markets", "Mint", "https://www.livemint.com/rss/markets"),
    Source("mint_companies", "Mint", "https://www.livemint.com/rss/companies"),
    Source("inc42", "Inc42", "https://inc42.com/feed/"),
    Source("yourstory", "YourStory", "https://yourstory.com/feed"),
    Source(
        "google_news_business",
        "Google News",
        "https://news.google.com/rss/headlines/section/topic/BUSINESS?hl=en-IN&gl=IN&ceid=IN:en",
    ),
    Source(
        "google_news_nse",
        "Google News",
        "https://news.google.com/rss/search?q=NSE+stocks+India&hl=en-IN&gl=IN&ceid=IN:en",
    ),
)
