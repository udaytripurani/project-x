# project-x

News-to-trade signal engine for Nifty 500 stocks. It produces signals only and never places orders.

- Design: [docs/SPEC.md](docs/SPEC.md)
- Built so far: steps 1 to 4 of the build order. Next is a live shakedown (step 5)

## Setup

```bash
uv venv --python 3.11 .venv
uv pip install -e '.[dev]'
.venv/bin/pytest
```

## Collecting news

```bash
.venv/bin/newstrade run      # poll continuously; stop with Ctrl-C
.venv/bin/newstrade once     # poll every source once
.venv/bin/newstrade report   # items, failures and publish-to-seen delay per source
```

Data goes to `data/`, which git ignores. Use `--data-dir` to change it.

## Pre-market list

Copy `.env.example` to `.env` and add the Architect Inference and Upstox keys first.

```bash
.venv/bin/newstrade financials              # company revenue and profit; refreshes monthly
.venv/bin/newstrade premarket               # collect, analyse and print the list
.venv/bin/newstrade premarket --no-collect  # use the news already stored
```

The list is a watchlist, not a set of trade signals. LLM limits are in `src/newstrade/config.py`.
Every prompt and reply is stored in the `llm_calls` table.

## Market reaction

```bash
.venv/bin/newstrade monitor   # follow the watchlist until 15:30; start after `premarket`
.venv/bin/newstrade replay --symbol OLECTRA --news 2026-12-26T17:00 --day 2026-12-28
```

`monitor` only watches. `replay` shows what the engine would have said in a past session, including
any setups, assuming the news was confirmed and scored 80.

## WebSocket price feed

`start` also records live prices from Upstox's WebSocket and checks them against REST after the close.
Signals do not use them yet.

```bash
.venv/bin/newstrade feed                    # the latest day: match with REST, delays, breaks, pass or fail
.venv/bin/newstrade feed --day 2026-12-31   # another day; add --compare to run the check now
```

`PRICE_FEED` in `.env` is `shadow` by default. `live` lets signals read the feed, with REST as the
fallback; do that only after a full session passes. `off` stops it.

## Live signals

```bash
.venv/bin/newstrade telegram   # finds your chat ID; once it is in .env, sends a test message
.venv/bin/newstrade start      # the single switch: leave it running; Ctrl-C stops everything
.venv/bin/newstrade results    # results so far against the baseline
```

`start` does everything. It collects news briefly at 18:00, 21:00, 23:55, 03:00 and 06:00. On
trading days it collects and analyses from 8:00, sends the watchlist at 9:00, watches from 9:15 and
sends signals to Telegram until 15:30. Nothing else needs to run beside it. It stops if the terminal
is closed. It keeps a Mac from sleeping by itself, but not with the lid closed; a collection missed
that way runs on waking. Without Telegram keys it prints the messages instead.

Signals are in the `signals` table. Every setup found is in `decisions`, with the reasons it was
rejected. Changing a rule, prompt or setting starts a new rules version with its own results.

Before running it for long periods, read each publisher's terms. The terms of NSE and BSE restrict
automated collection; see the accepted risk in section 3 of the spec. To drop a source, remove
it from `src/newstrade/sources.py`.
