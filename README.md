# project-x

News-to-trade signal engine for Nifty 500 stocks. It produces signals only and never places orders.

- Design: [docs/SPEC.md](docs/SPEC.md)
- Built so far: the news collector (step 1 of the build order)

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

Before running it for long periods, read each publisher's terms. NSE's website terms prohibit
automated collection; see the accepted risk in section 3 of the spec. To drop a source, remove
it from `src/newstrade/sources.py`.
