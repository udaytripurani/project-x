# project-x

News-to-trade signal engine for Nifty 500 stocks. It produces signals only and never places orders.

- Design: [docs/SPEC.md](docs/SPEC.md)
- Built so far: the news collector and news analysis (steps 1 and 2 of the build order), plus price
  extension and the market reaction score (step 3)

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

`replay` shows what the engine would have said at points in a past session. Neither command
produces trade signals yet.

### Scheduled runs on macOS

`deploy/local.newstrade.collect.plist` runs `newstrade once` at 18:00, 21:00, 23:55, 03:00 and
06:00. Its paths are for this machine; edit them if the project moves.

```bash
cp deploy/local.newstrade.collect.plist ~/Library/LaunchAgents/
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/local.newstrade.collect.plist   # turn on
launchctl bootout gui/$(id -u)/local.newstrade.collect                                  # turn off
```

The log is `data/collect.log`. If the Mac is asleep at a run time, the run happens when it wakes.

Before running it for long periods, read each publisher's terms. NSE's website terms prohibit
automated collection; see the accepted risk in section 3 of the spec. To drop a source, remove
it from `src/newstrade/sources.py`.
