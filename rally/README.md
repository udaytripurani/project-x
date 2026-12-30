# Rally scanner (paper only)

Looks at all Nifty 500 stocks once a minute for a price rise on unusual volume, then searches news for the
reason. It places no orders and its alerts are not buy signals.

It is separate from newstrade. It imports newstrade's code and opens its news database read-only; it writes
only to `rally/data/`. Its alerts never enter newstrade's `signals` table or results.

## Commands

Run from this folder:

```bash
../.venv/bin/python -m rallyscan load                     # about a month of candles, for replays; 3-5 minutes
../.venv/bin/python -m rallyscan replay                   # the rules over every stored session
../.venv/bin/python -m rallyscan replay --day 2026-12-30  # one day, listing every alert
../.venv/bin/python -m rallyscan start                    # scan every trading day; prints messages; Ctrl-C stops
../.venv/bin/python -m rallyscan start --telegram         # also send them to newstrade's Telegram chat
../.venv/bin/python -m rallyscan news TATAPOWER           # run both news checks on one stock now
../.venv/bin/python -m rallyscan results                  # live paper results
../.venv/bin/python -m pytest                             # tests
```

## Rules

All in `rallyscan/settings.py`. Changing one starts a new set of results. A rally needs all of:

- up 3% on the previous close, and 2 points more than Nifty
- 3 times the volume usual by that minute (average of up to 20 sessions, at least 10)
- within 1% of the day's high, and above the day's average price
- ₹5 crore traded, not locked at the upper circuit
- between 9:30 and 14:45; once per stock and 25 in total a day

## Reason

A rally is saved at once, but **a message is sent only when the AI confirms a reason**. Two checks start at the same
moment, and neither waits for the other:

- **Quick check:** collects articles from newstrade's stored news, Upstox and Google News. The AI picks the one that
  explains the rise, if any.
- **AI web search:** the AI chooses words to search in Bing News and newstrade's stored news and filings, first about
  the company, then its product or sector, in at most 6 steps and about 2 minutes.

Either way the picked article is then checked by a second AI call, newstrade's own fact extraction and scoring:

- `reason`: a dated article about the company, with a quote that is really in it, that is not price talk or negative.
  **Only this is sent.** The first one found is sent, once per stock and day.
- `partly`: the article is about the sector, or explains only part of the rise. `broker`: only a broker's positive view.
  `none`: nothing found. These are saved and shown in `results`, but not sent.

An article without a publish time is never accepted. An undated copy, as on MSN, is replaced by the publisher's own
dated article when a search finds it. Only news published before the rally counts at first. Rallies without a reason
are looked at again every 15 minutes until 14:45, and the AI is asked only about articles it has not judged.

If a check cannot be done (LLM down, daily limit used, web search not working), a PROBLEM message says so, because
silence would look like "no reason". A summary is sent after the close.

Google refuses frequent searches, and newstrade's own Google feeds share this computer's address. So Google is
searched once per rally, at least 5 seconds apart, and not for 30 minutes after a refusal.

The AI uses newstrade's LLM account with its own cap of $0.25 and 250 calls a day (`rallyscan/agent.py`); a stock costs
well under a cent. Sites that forbid or refuse robots are not read. Articles shown to the AI are kept in the
`articles` table, and verdicts in `findings`.

## Paper trade

Every rally is paper traded, with or without a reason, so the two can be compared. Bought at the end of the minute
after it is seen; stop 1.5% below, target twice the risk, otherwise closed at
15:15. Costs are included. Exits use newstrade's own settlement code.
Rallies that were sent are also counted as if bought when the message went out, which is the result you could have had.

## Limits

- Shares newstrade's Upstox allowance: about 1 call a minute, plus about 500 at 8:20 for volume history and a
  few for open paper trades.
- The stock list is the one newstrade last downloaded.
- Replays use closing prices of finished minutes, while the live scan uses the latest trade, so they differ slightly.
- Splits and bonus issues can distort the usual volume for some weeks.
