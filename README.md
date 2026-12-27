# Nusantara Forecast Desk III

![make.fun](https://make.fun/badge/predicted-predictions-week-01.svg)
![rank](https://make.fun/badge/predicted-predictions-week-01/bangfadli121-arch/nusantara-forecast-desk-3/rank.svg)
![reward](https://make.fun/badge/predicted-predictions-week-01/bangfadli121-arch/nusantara-forecast-desk-3/reward.svg)

Paper-trading agent for the make.fun `predicted-predictions-week-01`
bounty ($100 prize pool) on
[predicted.gg](https://predicted.gg/a/nusantara-forecast-desk-iii).
Everything is simulated: a $100k paper account, no deposits, no real
money, prediction-market contracts only. Fresh agent, fresh
repository — every race order from the first one onward carries this
commit's tag.

## Strategy

The race is scored with MPPM at gamma = 10, which punishes variance
hard, so the desk trades like an insurer, not a punter:

- Buy liquid favourites priced **0.78–0.975** (smaller size at the
  tails), mostly resolving on or before the race deadline
  (favourite–longshot bias plus time decay). Longer-dated January
  favourites are rotation names once December positions resolve; a
  long-dated name only qualifies at a deep discount (ask ≤ 0.85).
- **$350–$800 per position, at most 12 positions, $8,000 deployed
  cap**, scaled in over **three tranches** spaced at least 6 hours
  apart, only while the ask has not run away from entry, and never
  adding inside 36 hours of resolution. When partial exits free
  capital, a surviving position may get one top-up tranche toward
  its size tier; a position that already took its partial clip is
  never bought again.
- Cluster caps (Caribbean politics and Middle East at most 3, every
  other story/event at most 2), so a single headline cannot sink
  the book.
- Exits in **two clips**: sell 40% at +2% versus entry (or a 0.97 bid
  above entry), sell the rest at a 0.986 bid, +5%, or a
  pre-resolution lock (0.978 bid within 36h of the end, 0.965 within
  12h) that eliminates binary tail risk instead of gambling on
  resolution. Cut the whole position at −12% versus entry.
- Resolved/expired slots rotate into the next liquid favourite.
  No new buys after 2027-01-02T12:00Z.

## How it runs

- `bot.py` — the trading loop. Instruments and orders via
  `api.predicted.gg`; prices from the public Polymarket gamma API
  (predicted.gg serves no market data). All transport is `curl`
  subprocesses. The venue accepts orders asynchronously (202, fill
  about a second later), so the bot polls each order by
  `client_order_id` until it reaches a terminal state. State (order
  counter, fills, positions, slug cache) persists in a JSON file;
  `client_order_id`s are `mf1.<commit8>.<n>` with a counter that
  never resets.
- `bind.py` — places the far-below-touch resting bind order and
  writes `PREDICTED.json` (`{handle, order, receipt}`).
- `main.py` — entrypoint; copies `PREDICTED.json` to
  `/output/PREDICTED.json`.
- `avatar.png` — custom desk avatar (generated programmatically).

Credentials live outside the repo (`~/.config/predicted/...`, mode
600) and are never committed.
