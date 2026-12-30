# News-to-trade signal engine: v1 specification

Status: 30 December 2026. Steps 1 to 4 of section 14 are built. Not yet built:

- Fetching full article text from publishers (section 3). Articles are judged on headline and summary until each publisher's terms are read.
- Dated session times (section 9). The hours are fixed at 9:15 to 15:30 in the code.
- The cloud server (section 12).

Items marked **(provisional)** are starting values chosen without outcome data. Keep them in configuration, not in code.

## 1. Goal and limits

The engine reads Indian company news, judges it, watches how the stock reacts, and sends an intraday long signal with entry, stop-loss and target.

- **Users:** internal only. Take legal advice on SEBI Research Analyst rules before sharing signals with anyone else.
- **Stocks:** Nifty 500, subject to liquidity and surveillance filters.
- **Direction and horizon:** long only, same day only.
- **Edge:** better judgement of news over the following minutes, not speed.
- **Budget:** under ₹10,000 a month for data, LLM and hosting. One developer, no deadline.

Out of scope: order execution, trade management, short signals, multi-day holding, dashboard, historical news backtest.

## 2. Pipeline

1. Collect news and record timestamps.
2. Map to stocks, remove duplicates, link to an event.
3. Set verification status.
4. LLM extracts facts; Python validates them and calculates the News Quality Score (NQS).
5. Start live price monitoring for qualified stocks and backfill earlier candles.
6. Calculate the Market Reaction Score (MRS) and price extension state.
7. Detect one of four setups.
8. Run all blocks and checks.
9. Calculate entry, stop and target. Send to Telegram.
10. Log the outcome.

Pre-market and live news use the same pipeline. The build starts with a thin end-to-end version of it, with all four setups included.

## 3. News collection

### Sources

| Source | Use | Poll interval in market hours |
|---|---|---|
| NSE RSS feeds | Main source of confirmed filings | 60 s |
| BSE announcements RSS | Second source of confirmed filings, often a few minutes earlier | 60 s |
| SEBI and RBI RSS | Confirmation for regulatory events naming a company | 2 min |
| Upstox News API | Headline, summary, link; publisher not named | 2 min |
| Media RSS already in stockpro | Early reports and context | 2 min |

Disabled: NSE and BSE JSON endpoints, all other BSE feeds, Moneycontrol, Financial Express, NDTV Profit, Business Standard (blocks a client that identifies itself honestly), ThePrint (returns no valid feed).

**Two exchanges, one event:** a company usually sends the same letter to both. Copies are joined by comparing the text of the attachments, and the earliest publish time counts, whichever exchange it came from. If the letters cannot be compared, a second signal is still blocked for news on the same stock published within 30 minutes of news that already gave one. BSE codes are matched to stocks by ISIN, using Upstox's daily BSE instrument list. Mutual fund prices in BSE's feed are ignored.

**Accepted risk:** the terms of both exchanges restrict automated collection, and they are the only broad sources of company filings. BSE's published terms ask for written consent; ask for it. If both feeds fail or are blocked, almost no news can become CONFIRMED. The engine must then alert, keep building watchlists, and send no signals based on unconfirmed news. It must not try to get around a block.

### Reusing stockpro

Copy only the news collector, source list and data models from `udaytripurani/stockpro`. Leave that repository unchanged. Each fix below needs a test.

| Current behaviour | Required change |
|---|---|
| Stock list has 30 names | Load Nifty 500 with symbols, names, ISINs, sectors and aliases |
| All RSS items are marked not official | Use the source's own official flag |
| Some times without a timezone are read as UTC | Set a timezone per source; treat Indian feeds without one as IST |
| A missing publish time becomes the current time | Leave it empty and block the item from signalling |
| Same stock, same day, same headline is dropped | Compare link and body too, since a filing title may be only the company name |
| Events link only within one date | Link across days, so a later confirmation joins its first report |
| Fetch time is taken once per source | Record it per item when first seen |
| Sources run once, in sequence | Run continuously and in parallel, with separate timeouts |
| Full text is limited to 3 articles per source | Fetch it for every mapped candidate the publisher permits |

Media and regulator items are matched on the headline only, because article bodies name many unrelated companies. Lists such as "4 stocks to buy" and market commentary are stored but create no event. The exception is a list of stocks entering or leaving F&O or an index: it is an event at every company named in the headline or body (headline only for Google News, whose bodies hold other articles' headlines). NSE's full company list is used to recognise companies outside Nifty 500, so "Cyient DLM" is not read as "Cyient".

NSE corporate action and insider trading feeds, and SEBI's feed, do not give reliable publish times. Their items are stored but cannot signal by themselves.

Short aliases such as "titan", "bel" and "jio" can match the wrong company. Ambiguous matches need a second identifying term.

### Pre-market run

One command, `newstrade start`, runs everything in this section and the live session. Outside market hours the collector runs briefly at 18:00, 21:00, 23:55, 03:00 and 06:00, every day including weekends, then stops. The full engine starts before the open and prepares a stock list. Times are provisional.

| Time | Step |
|---|---|
| 8:00 | Start. Refresh stock, surveillance and price band lists. Collect everything published since 14:50 in the last session, including weekends and holidays |
| 8:00–8:55 | Verify, extract facts and score. Keep polling for new items |
| 9:00 | Send the opening watchlist to Telegram |
| 9:00–9:15 | Keep polling. Send an update only if the list changes. Record the pre-open price for information |
| 9:15 | Start live monitoring of the listed stocks |

- **Watchlist contents:** stock, headline, NQS, verification status, news time and link, sorted by NQS. CONFIRMED stocks are listed first. CREDIBLE_UNCONFIRMED stocks are marked "watch only".
- **Order of analysis:** exchange filings first. Anything unfinished at 9:00 joins the list when its analysis completes.
- **Price reference:** the previous close (for news from 14:50 to 15:30, the last price before it), stored separately from the live-news reference.
- **Opening gap:** compare the gap at 9:15 with the stock's normal opening gaps. If it is Extended under section 7, wait for a fresh setup.
- The watchlist is not a signal. Every check in section 9 still applies after 9:15.

**Why 23:55:** NSE's announcements feed appears to clear at midnight. At 1:18 on 30 December 2026 it held one item, published at 0:11. The 23:55 run saves the day's filings first. Filings published between that run and midnight can still be missed.

### Timestamps

Store these separately, in IST:

- **Published:** earliest publication time across linked sources, with the source name.
- **Ingested:** when this engine first saw the item.
- **Analysed:** when analysis finished.

## 4. Verification

| Status | Meaning | Effect |
|---|---|---|
| CONFIRMED | Company announcement, filing, exchange or other authoritative source | Can proceed to a signal |
| CREDIBLE_UNCONFIRMED | Credible publisher, not yet confirmed | Watchlist only |
| UNVERIFIED | Anonymous, single unverified report, social media or speculation | Rejected |
| DENIED | Explicitly denied by the company or authority | Catalyst invalidated |
| CONTRADICTED | Reliable evidence conflicts with it | Catalyst invalidated |

Rules:

- Repeats of one original report are not independent confirmation. Upstox items cannot count as independent, because the publisher is not named.
- Price or volume movement never changes verification status.
- New information updates the existing event. Original timestamps are kept, and NQS is recalculated only if facts materially change.
- NQS, verification status and verification confidence are stored separately. A high NQS never makes a rumour eligible.
- Confirmation is not treated as new news if the market already reacted to the first report.

## 5. News analysis

### Filing text

NSE's feed often gives only a subject line, so the engine reads the first pages of the attached PDF. Routine compliance filings, such as trading window closures and newspaper notices, are skipped. Scanned PDFs without readable text are flagged and scored on the subject line alone.

### LLM extraction

Use DeepSeek V4.1 Flash through Architect Inference, fixed to one supplier (ZeroGPU) with no fallback, behind a replaceable interface and with a daily spending cap. No benchmark is planned. Store every prompt, response and model version so errors can be traced.

The LLM returns structured facts and does not give a score:

- What happened, catalyst category and sentiment.
- Order value, contract duration, counterparty and other stated figures. If a report omits the contract length, Python takes it from another report of the same order.
- Stage: rumour, discussion, negotiation, proposed, approved, signed or completed.
- Whether the news is new, and whether its impact is short or long term.
- Effect on revenue, earnings, margins or growth.
- For unconfirmed reports: original publisher, publication time, named or anonymous sources, number of independent sources, company response, and confidence.

It must keep phrases such as "sources say" as unconfirmed. Python rejects malformed output, and rejects figures that do not appear in the source text. If the LLM fails or the cap is reached, the item cannot signal.

### News Quality Score (provisional)

Python calculates NQS from 0 to 100. Price movement is never an input.

| Component | Points |
|---|---|
| Size relative to company revenue or profit | 40 |
| Catalyst category | 20 |
| Newness against earlier disclosures | 20 |
| Stage of the event | 10 |
| Completeness of financial detail | 10 |

Negative news blocks a long signal whatever the score. Company revenue and profit come from Upstox's fundamentals API. Store the reporting period with each figure. If data is missing or out of date, size scores zero and the item is flagged.

- **Old results:** results for a period that ended more than 60 days ago count as a repeat and earn no size points. So does a later report of results already filed.
- **Loans given:** money a lender lends is not an order. It earns no size points and counts as category "other".
- **Plans:** size points are multiplied by the stage: signed or completed 1, approved 0.8 (the board approved a specific deal with a named party and amount), proposed 0.5, negotiation 0.3, discussion 0.1.
- Every version of an analysis is kept in `analysis_versions` with the time it was made.

## 6. Market data

Upstox is the only market data source, using its read-only Analytics Token. Expect 5 depth levels. Its real tick rate is unconfirmed, so design for roughly one snapshot per second.

- Live monitoring starts only once news qualifies or enters the watchlist.
- Prices before that point come from 1-minute candles, so pre-news prices are accurate only to the minute.
- Collect price, volume, traded value, VWAP, spread and depth, plus Nifty and sector indices.
- Read finished 1-minute candles every minute and quotes every 10 seconds, for at most 25 stocks.
- Use only finished candles, so a replay of a past session cannot see the future.
- Relative volume compares with the same time of day in past sessions.
- Buying/selling imbalance is left out of v1 because the data is too thin to support it.

### WebSocket price feed

Candles come from Upstox's Market Data Feed V3. Reading REST's intraday candles every minute was dropped on 30 December 2026: that answer is cached for 30 seconds, so prices were a minute old in 81% of checks. The feed went live without the planned day in shadow, by decision; signals are on paper only. It connects at 8:55 on trading days and records to its own file (`data/feed.sqlite`).

- **Subscription:** the Nifty 500, their sector indices and Nifty (519 instruments), all in Full mode on one connection. Upstox allows 2,000 in Full mode and 2 connections per user.
- **Two candles a minute:** ours, from the prices received and dated by the exchange's last trade time; and the exchange's own finished candle, which Full mode carries. That one arrives with the instrument's first trade of the next minute and is preferred. Upstox sends about one update a second, not every trade, so ours can miss a high or low.
- **Volume** is the rise in the day's traded volume. After a break, the volume traded unseen is not added to any one minute, unless the break began and ended within it. Indices have none.
- **Breaks:** a minute not watched from start to end is marked incomplete. The exchange's candle completes it, or else REST does. The feed reconnects after an error, 15 seconds without even a ping, or 30 seconds of the session without a price.
- **Minutes without trades** get a flat candle with no volume, as REST gives.
- **Late or repeated prices:** repeats are ignored, also when their trade time steps back a second, which Upstox's sometimes does. A late price can widen a candle that is not settled, but cannot change its close or volume, nor a settled candle.
- **Fallback:** for candles the exchange has not sent within 3 seconds, or if the feed is down, one uncached REST call covers all watched instruments. REST's intraday candles only fill earlier minutes, and recheck each instrument every 15 minutes. A Telegram message says when the feed is down.
- **Fallback check:** one more REST call each minute records what the fallback offers, for the check below.
- **Check against REST:** from 15:45 every instrument's candles are compared with settled REST candles, one request a second. `newstrade feed` shows the result and the pass criteria, which are constants in `wscompare.py`.

### Market Reaction Score (provisional)

| Component | Points |
|---|---|
| Relative volume | 30 |
| Volatility-adjusted return since publication | 20 |
| Strength against Nifty and sector | 20 |
| Position relative to VWAP | 15 |
| Price structure | 15 |

Also classify each reaction as strong buying, absorption/flat, negative, or delayed momentum.

## 7. Price extension and chase detection

Record the price just before publication, at publication, at ingestion and when analysis completes.

- **Moved before publication:** existing movement. Do not attribute it to the news.
- **Moved between publication and ingestion:** possibly a missed reaction. Do not assume an opportunity remains.

| State | Meaning | Provisional rule |
|---|---|---|
| Fresh | Little extension | Below the 80th percentile of normal moves |
| Early | Some movement, may still be developing | 80th to 95th percentile |
| Extended | Large move already made | Above the 95th percentile |
| Exhausted | Momentum fading or reversing | Extended, then below VWAP or making lower lows |

The state uses three measures: the move since the news, the last 30 minutes, and distance from VWAP. The highest percentile decides. Exhausted applies only when the move since the news was itself Extended. The 1, 5 and 15-minute percentiles are logged but do not decide the state.

Calibration:

- Use 1, 5, 15 and 30-minute returns from historical candles, adjusted for each stock's volatility and time of day.
- Add VWAP deviation and ATR-adjusted distance from the breakout level.
- Fall back to sector or liquid-universe distributions when a stock's history is short.
- Recalibrate from logged news events between test runs, never during one.

Extended stocks stay monitored. They can signal only after a new pullback, consolidation breakout or VWAP reclaim forms and passes every check. Extension is then measured from the new setup's breakout level. Exhausted stocks cannot signal until a new setup forms.

## 8. Setups (provisional rules)

| Setup | Condition and trigger | Stop |
|---|---|---|
| Consolidation breakout | At least 10 minutes in a tight range above VWAP, then a 1-minute close above the range on raised volume | Below the range low |
| Pullback continuation | Retraces 30–60% of the news move, holds VWAP, then breaks the prior candle's high | Below the pullback low |
| VWAP reclaim | At least 5 minutes below VWAP, then two 1-minute closes above it on raised volume | Below the recent low |
| Immediate momentum | Fresh state only, within 10 minutes of ingestion, high relative volume | Below the last 5-minute low |

Values in use, all provisional and all in `config.py`:

- Tight range: at most 0.25 × ADR from high to low. Raised volume: at least 1.5 times the average of the pattern's own candles.
- Pullback: the news move must be at least 0.4 × ADR. Only the first turn after the dip counts.
- Immediate momentum: relative volume of at least 3 and a close above the last 5 candles.
- Entry at most 0.15 × ADR above the level that was broken. Stops sit 0.02 × ADR below the low shown above.
- Setups are checked on finished 1-minute candles only.

Monitoring starts at 9:15. There is no fixed waiting period, but the earliest possible consolidation breakout is about 9:25.

## 9. Signal decision

Every condition must hold:

1. Status is CONFIRMED and sentiment is positive.
2. NQS is at least 70 and MRS is at least 60. NQS has the higher minimum so that a strong market score cannot make up for average news.
3. The 50/50 blend of NQS and MRS is at least 70.
4. The extension state permits a new entry.
5. One setup is confirmed.
6. No safety block applies.

**Safety blocks:** wide spread, low traded value, surveillance or trade-to-trade list, stale price or reference data, missing publish time, expired or duplicate news, stop too wide, target beyond the price band.

**Limits (provisional):**

- 20-day median traded value of at least ₹10 crore.
- Live spread of at most 0.15%.
- Stop between 0.4% and 1.5% below entry.

**Resistance:** reject if today's high, the previous day's high or the 20-day high lies between entry and target, unless the breakout itself clears it.

### Market conditions

Levels scale with Nifty's 20-day average daily range (ADR). The multiples are provisional.

| Condition | Definition | Effect |
|---|---|---|
| Normal | Neither condition below | Standard rules |
| Weak | Nifty down at least 0.5 × ADR and below its average price today (an index has no volume, so no VWAP) | MRS must be at least 70, and the stock must be stronger than Nifty and its sector |
| Sharp fall | Nifty down at least 1.25 × ADR | Blocked, unless MRS is at least 80 and the stock is up on the day and above VWAP |

### Timing

- News is valid for 2 hours from ingestion. Overnight news counts from 9:15.
- News already more than 2 hours old when first seen is stale and cannot signal. Aggregators often resurface articles that are days old. The exception is news published from 14:50 in the previous session onwards, which counts as overnight news.
- Official confirmation restarts the window only if it adds new facts. Extension is still measured from before the first report.
- No new signals after 15:00. Open signals close in the log at 15:15, so a signal at 15:00 has 15 minutes at most.
- News published from 14:50 comes too late to signal that day, so it also counts as overnight news for the next session. Its move is measured from the last price before it was published. An event that already gave a signal cannot give another.
- Session times are dated configuration, because NSE changed them during 2026.

## 10. Signal output

- **Entry:** the setup's trigger price.
- **Target:** entry plus twice the distance from entry to stop (2R).
- **Expiry:** 10 minutes after sending, or earlier if price runs past entry by more than 0.25R.
- **Per stock:** no new signal while an earlier one on the same stock is still open.
- **Limit:** one signal per news event. The first valid setup wins and the rest are logged. A second is allowed only if the first expired unfilled.

The Telegram message shows stock, setup, entry, stop, target, expiry, NQS, MRS, extension state, expected slippage, signal time, a one-line reason and the news link.

## 11. Proof of value

The automatic log is the official record. Manual paper trades are a second check.

**Log everything:** events, LLM output, scores, extension states, rejections with reasons, near misses, signals and later prices.

**Paper fill rules:**

- A signal fills if price reaches entry before expiry.
- If one candle touches both stop and target, count the stop.
- Ignore the minute in which the signal was sent, and a target touched in the entry minute.
- If price opens below the stop, exit at that opening price.
- After 15:30, work out the day's results again from complete candles.
- Deduct brokerage, taxes and slippage. Slippage is at least half the live spread. Provisional cost for a round trip: 0.10% plus the spread at signal time (0.10% if unknown).

**Baseline:** for each confirmed news event with relative volume of at least 2, buy at the next 1-minute close, with a stop at the last 10-minute low and a 2R target (provisional). Apply the same costs, the 2-hour window, the 15:00 limit and the 0.4–1.5% stop limits.

**Verdict at 100 filled signals in total:** continue only if the average net result per signal is clearly positive in R and better than the baseline.

- Each signal stores a rules version, worked out from the rule files. `newstrade results` reports one version at a time.
- Freeze rules, weights, thresholds, prompts and model during a run. Changing any of them starts a new run.
- 100 signals across four setups is about 25 each, which is too few to judge a setup alone.

## 12. Running it

- One Python service and one database on a small cloud server in an Indian region.
- Refresh the stock list, surveillance list, price bands and trade-to-trade status before each session. Block signals if they are out of date.
- Send a Telegram alert when a feed goes quiet, prices stop, the LLM fails, the spending cap is reached or the service restarts.
- Keep tokens and keys outside the repository.

## 13. Open items

Resolve before the official test run:

1. Whether NSE RSS works reliably from the chosen server, and what its items contain. stockpro recorded success on 28 December 2026; separate checks from another network failed.
2. NSE feed delay during market hours.
3. Whether the NSE index, surveillance and price band files download from the server.
4. Terms of each media publisher on automated and LLM use. Disable any that prohibit it.
5. Accuracy of Upstox's company figures. On 30 December 2026 it had revenue for 499 of 500 stocks, but figures for some insurers were too old to use.
6. Whether NSE's feed still holds the full day's filings at 23:55, and whether it really clears at midnight every day.
7. Whether to keep ZeroGPU as the LLM supplier. It supports JSON schema and promises zero retention, but Architect Inference had not verified its model identity (reID) on 30 December 2026.

## 14. Build order

1. Copy and fix the collector. Run it live to measure feed delay and news volume.
2. Add event linking, verification status, LLM extraction and NQS.
3. Add Upstox prices, extension calibration and MRS.
4. Add all four setups, checks, Telegram alerts and outcome logging.
5. Run live for a short shakedown and fix faults.
6. Freeze the rules and start the 100-signal test.
