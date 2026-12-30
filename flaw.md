# Known flaws

Flaws found in the main app (newstrade) and the rally scanner (`rally/`), as of 30 December 2026.

Both are paper only and place no orders. Most live evidence comes from one trading day, 30 December. The 29 December
session was rebuilt afterwards from incomplete news. Tests over many days are marked as such.

**Status**

- **Confirmed:** seen in the code, or shown by the data.
- **Likely:** there are signs of it, but it needs testing over more days.

**R** is the amount risked on a trade, from entry to stop loss. A target of 2R is twice that amount.

## Summary

| # | Flaw | Part | Status | Priority |
|---|---|---|---|---|
| 1 | Results of rejected entries are not saved | Main app | **Fixed: nightly review** | - |
| 2 | News score gives high marks to old or misread news | Main app | **Fixed for the three known cases** | - |
| 3 | Market score does not predict what happens next | Main app | Confirmed | High |
| 4 | Costs are too large for small stops | Main app | Confirmed; 2% stop now recorded | High |
| 5 | Stop loss is too tight for stocks moving on news | Main app | Likely, supported by a 48-day test; 2% stop now recorded | High |
| 6 | Room-to-target rule may block good breakouts | Main app | **Tested: not a flaw, keep the rule** | - |
| 7 | 2-hour news limit may be too strict | Main app | **Tested: no clear gain from a longer limit** | - |
| 8 | Too many rules, too few signals | Main app | Likely | Medium |
| 9 | Re-scoring overwrites old scores | Main app | **Fixed** | - |
| 10 | Rallies without news are missed | Main app | Confirmed (by design) | Low |
| 19 | Entry patterns have no edge by themselves | Main app | Confirmed for 3 of 4 patterns | High |
| 20 | A high market score can make up for average news | Main app | **Fixed** | - |
| 11 | Buying every rally does not make money | Rally | Confirmed | High |
| 12 | Having a reason does not yet mean a better trade | Rally | Likely | High |
| 13 | Rallies without a reason send no alert, including winners | Rally | Confirmed | Medium |
| 14 | Weak news can still send an alert | Rally | Confirmed | Medium |
| 15 | The 25-a-day limit hides good stocks | Rally | Confirmed | Medium |
| 16 | The news check can miss or change its answer | Rally | Confirmed | Medium |
| 17 | No check for room to the target | Rally | Confirmed | Low |
| 18 | Never run in a live market | Rally | Confirmed | High |

## Main app

### 1. Results of rejected entries are not saved

The app saves why it rejected an entry, but not what the price did next. It also does not record rising stocks it
missed. So it cannot show whether a rule helps or hurts.

- **Evidence:** the outcome of the 28 entries rejected on 30 December had to be worked out by hand. 2 would have hit
  target, 18 would have lost, and 8 would not have been filled.
- **Fix:** save the result of every rejected entry, every stock up 3% or more with the reason it was missed, and Nifty,
  the sector and the buy-sell gap at the time.

- **Fixed:** `review/` does this each night, in its own folder and database. Results build up from 30 December.

### 2. News score gives high marks to old or misread news

Up to 40 of 100 points depend on the size of the amount or profit change. The score is weak at judging whether the news
is new, firm or important.

| Stock | Score | Problem |
|---|---|---|
| YESBANK | 94 | Old Q2 results treated as new |
| IRFC | 97 | Loans it gave were counted as an order win |
| TATAPOWER | 81 | A future plan got full points for size; the stock then fell about 1% by 15:15 |

These scores are from the current code, run on a copy of the database. Wrong high scores matter most, because they could
send a bad signal.

- **Fix:** detect old results, separate loans given from orders won, and give plans fewer points than signed deals.

- **Fixed:** results for a period that ended over 60 days ago count as a repeat, loans given are not orders, and plans earn
  half the size points of a signed deal or less. A board-approved deal with a named party and amount earns 80%, so the
  SMBC-Yes Bank deal scores 81. With the new prompt, YESBANK scores 30, IRFC 21 and TATAPOWER 33. TEJASNET,
  a real order, stays at 100. The AI can still misread other stories.
- **Still open:** an amount given as a range, such as BHEL's "Rs. 100 - 150 Crore", earns no size points.

### 3. Market score does not predict what happens next

It shows that a stock is strong now, not that it will keep rising. It is both a pass/fail rule (60 or more) and half of
the combined score.

- **Evidence:** 43,553 moments over 48 days, all 500 stocks. With a score of 60-89, 45% beat Nifty by 15:15, against
  42-45% for lower scores. With 90 or more it was 48%, too small a gap to trust.
- **Example:** GLAND scored 95 at 13:58 on 30 December, then fell.
- **Limit of this test:** it ignored news and used an approximate sector move.
- **Fix:** rework it, or stop using it as a pass/fail rule if it still predicts nothing when combined with news.

### 4. Costs are too large for small stops

Costs are about 0.2% a trade: 0.1% for brokerage and taxes, and 0.1% for the buy-sell gap. They are taken off the result
afterwards, but no rule rejects a trade because of them.

| Stop loss | Target | Net win | Net loss | Wins needed to break even |
|---|---|---|---|---|
| 0.4% (minimum) | 0.8% | +1.5R | -1.5R | 50% |
| 1.5% (maximum) | 3% | +1.9R | -1.1R | 38% |

- **Fix:** test a limit on costs as a share of the risk, together with wider stops. At 20%, the stop would have to be at
  least 1% away. Only 2 of the 28 entries on 30 December had that, and both would have lost.

### 5. Stop loss is too tight for stocks moving on news

The stop sits just below the recent low of the pattern, where normal price movement can hit it.

| Entry on 30 December | Stop | After the stop was hit |
|---|---|---|
| COFORGE 12:09 | 0.34% | Rose to 2.5% above entry |
| GLAND 10:51 | 0.43% | Rose to 1.7% above entry |
| GLAND 11:03 | 0.26% | Rose to 1.9% above entry |

**48-day test**, stocks with a sudden jump in price and volume, average per trade after costs:

| Smallest stop allowed | Older 32 days | Newest 16 days |
|---|---|---|
| Current rules | -0.19% ± 0.05 (320 trades) | -0.16% ± 0.09 (105) |
| 1% | -0.01% ± 0.08 (248) | +0.02% ± 0.13 (84) |
| 1.5% | -0.02% ± 0.11 (205) | +0.14% ± 0.20 (67) |
| 2% | +0.08% ± 0.15 (182) | +0.20% ± 0.17 (63) |

Wider stops lost less in both periods, but the gain above zero is within the margin of error. In stocks without such a
jump, every stop lost money.

- **Fix:** record a 2% stop next to the current one on real news, and change the rule only if it stays better.
- **Status:** the nightly review records both stops. The rule itself has not changed.

### 6. Room-to-target rule: tested, keep it

It looked too strict, because it failed 20 of 28 entries on 30 December and counts today's high as resistance. The
48-day test showed the opposite: entries it blocks do worse.

| Rule | Older 32 days | Newest 16 days |
|---|---|---|
| Current rule | -0.19% | -0.16% |
| Leave out today's high | -0.27% | -0.23% |
| No rule | -0.28% | -0.29% |

### 7. 2-hour news limit: tested, no clear gain from changing it

The two COFORGE winners on 30 December came just after the limit. Over 48 days, later entries lost money too. Allowing
entries all day changed the average from -0.19% to -0.22% on older days, and from -0.16% to -0.11% on newer days.

### About these tests

Old news is not stored, so real news could not be used. A stock counted as "moving on news" if it opened 1% higher on 3
times its usual volume, or rose 1.5% in 15 minutes on 5 times its usual volume. News was assumed to be confirmed and
good. The patterns, scores, checks and exits are the app's own code, but the sector move is approximate, the buy-sell gap
is assumed normal, and the pattern that needs an exact news time is left out.

### 8. Too many rules, too few signals

An entry must pass every check. On 30 December, 28 entries were found and all were rejected. At this rate, the planned
test of 100 trades could take a very long time.

- **Fix:** use the saved results (flaw 1) to find rules that add nothing, and remove those. Do not loosen rules before then.

### 9. Re-scoring overwrites old scores

When a story is scored again, the earlier score and facts are replaced. It is then hard to see what the app knew when it
decided.

- **Fix:** keep every version of a score with its time.

- **Fixed:** every version is kept in the `analysis_versions` table with its time.

### 10. Rallies without news are missed

The app follows only stocks with news it has collected. This is how it was designed. The rally scanner is meant to cover
the rest.

### 19. Entry patterns have no edge by themselves

A signal needs one of four price patterns. Buying every time one appears loses money after costs, so a pattern can help
decide when to enter, but not which stock to buy.

Older 32 days, all stocks, current stops, room-to-target rule off:

| Pattern | Trades | Won | Average per trade |
|---|---|---|---|
| Breakout from a tight range | 2,547 | 31% | -0.27% |
| Pullback, then rise | 289 | 26% | -0.30% |
| Move back above VWAP (the day's average traded price) | 230 | 26% | -0.38% |
| Fast move after news | - | - | Not tested: needs exact news times |

- **More evidence:** with all current rules, the three patterns together lost 0.24% a trade on the older days and 0.42%
  on the newest 16. On the older days, all 360 combinations of stop, target, room rule and time limit lost money across
  all stocks.
- **Limit of this test:** real news was not available. Stocks that jumped on heavy volume did better with wider stops
  (flaw 5).
- **Fix:** choose stocks by the news first, and use patterns only for timing. Measure each pattern separately on real
  news, and drop those that add nothing.

### 20. A high market score can make up for average news

The combined score is the average of the news and market scores and must reach 70. News that scores only 60 passes if the
market score is 80 or more, although the market score does not predict what happens next (flaw 3).

- **Fix:** judge the news score on its own, with its own minimum, once its mistakes are fixed (flaw 2).

- **Fixed:** news must now score at least 70 by itself (it was 60). Expect fewer entries to pass: without a known amount
  or profit change, news can score at most 60.

## Rally scanner

### 11. Buying every rally does not make money

The rules find big movers well, but too late or too unreliably to buy them all.

- **Finding stocks, 48 days:** caught 80% of stocks up 8% or more at 15:15, and 53% of those up 5% or more.
- **Trading them, 48 days:** the average gain to 15:15 was 0.15% before costs of about 0.2%. The stop was hit before the
  target 44% of the time, and the target first only 20%.
- **Other rules tested:** the best of 175 combinations of entry, stop and target made 0.10% a trade on older days, then
  lost 0.27% a trade on newer days.
- **Fix:** treat alerts as stocks to look at, not buy signals.

### 12. Having a reason does not yet mean a better trade

- **Evidence:** of 36 rallies checked on 29-30 December (25 under the current rules, 11 with looser volume), 5 had a
  confirmed reason. All 5 hit the stop. None of the 6 that hit target had a reason that could be found.
- **Limit:** 5 trades on two weak market days are too few to judge, and all 5 stories were weak (scores 37-52).
- **Fix:** paper trade all rallies and compare those with and without a reason, with at least 30 trades that have strong
  news.

### 13. Rallies without a reason send no alert, including winners

Telegram alerts are now sent only when AI confirms a reason, as requested. With this rule, none of the 6 winners above
would have been sent.

- **Fix:** none needed if this is the intended trade-off. All rallies are still saved and paper traded.

### 14. Weak news can still send an alert

There is no minimum news score. GLAND would be sent with a score of 50, and it hit its stop.

- **Fix:** label news as strong or weak, and consider a minimum of 60 once there are enough results.

### 15. The 25-a-day limit hides good stocks

- **Evidence:** over 48 days, the limit alone hid 49 stocks that were up 5% or more at 15:15. Without it, the catch rate
  rises from 53% to 61%, for about 2 more rallies a day.
- **Fix:** remove or raise it. More rallies also mean more AI calls, which have a limit of 250 a day.

### 16. The news check can miss or change its answer

- Some sites block reading or show no publish date. Articles without a date are rejected, so real news can be missed.
- The AI can answer differently each time. ACMESOLAR had a confirmed reason in one check and only a possible one in another.
- Google News can refuse searches if asked too often. The scanner then waits 30 minutes.
- **Fix:** look for a dated report of the same event when an article has no date.

### 17. No check for room to the target

A stock close to its upper circuit may have no room to rise 3%. The scanner skips a stock only once it has reached the
circuit.

- **Fix:** save whether the circuit or a resistance level is in the way, then compare results before blocking anything.

### 18. Never run in a live market

It has been tested only on past prices and in short trials. Past tests cannot see stocks locked at their upper circuit,
so some of those trades may not have been possible.

- **Fix:** run it on paper for several weeks before trusting any result.

## Already fixed

| Problem | Fixed in |
|---|---|
| News about several stocks at once, such as F&O entry lists, was not linked to each company | Main app |
| Deals and product updates were labelled as regulatory approvals or operational problems | Main app |
| The scanner accepted some old articles as today's reason | Rally |
| The quick news check was not validated by AI | Rally |
| A failed news check looked the same as "no reason" | Rally |

## Suggested order

1. Run the nightly review every trading day, to collect results for flaws 3, 4, 5, 8 and 19.
2. Run the rally scanner on paper (18), to collect results for flaws 12 and 14.
3. Once there are enough results, compare the 2% stop with the current one (4, 5). Keep the room-to-target and 2-hour rules.
4. Rework or drop the market score (3), then remove patterns and rules that add nothing (8, 19).

Changing a main app rule starts a new test run, so make related changes together.
