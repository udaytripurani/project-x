# Nightly review

Checks what newstrade rejected and missed, once the market has closed. It places no orders, sends no messages and
changes no rule. It opens newstrade's database read-only and writes only to `review/data/`.

## Commands

Run from this folder:

```bash
../.venv/bin/python -m nightreview run                   # review every finished day not reviewed yet, then show the report
../.venv/bin/python -m nightreview run --day 2026-12-30  # review one day again
../.venv/bin/python -m nightreview start                 # do it every day from 16:00 until stopped
../.venv/bin/python -m nightreview report                # results so far
../.venv/bin/python -m pytest                            # tests
```

Today can be reviewed from 16:00. Days missed while the computer was off are caught up on the next run.

## What it saves

In `review/data/review.sqlite`:

- **`entries`**: every entry newstrade found, accepted or rejected, with the reasons. Each is followed to 15:15 twice:
  with newstrade's own stop, and with a stop 2% below the entry. The target is twice the stop in both cases, so 4% with
  the 2% stop. Filling, exits and costs use newstrade's own code. It also saves the scores, the buy-sell gap at that
  moment, and how Nifty and the sector moved before and after.
- **`risers`**: every Nifty 500 stock up 3% or more at the close, with the furthest step newstrade reached: no news, news
  not analysed, news not usable, news not watched, no entry pattern, entry rejected or signal sent. Only news and scores
  known by 15:30 count.

## Reading the report

A rule helps if the entries it blocked did worse than the others. Most entries fail several rules at once, and the
same stock can appear many times in a day, so wait for at least 30 filled entries on many different stocks and days.
