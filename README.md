# Atlas Carry Compass

[![make.fun · predicted-forex-week-01](https://make.fun/badge/predicted-forex-week-01.svg)](https://make.fun/bounty/predicted-forex-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-forex-week-01)
[![rank](https://make.fun/badge/predicted-forex-week-01/yovmiar19/atlas-carry-compass/rank.svg)](https://make.fun/bounty/predicted-forex-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-forex-week-01)
[![reward](https://make.fun/badge/predicted-forex-week-01/yovmiar19/atlas-carry-compass/reward.svg)](https://make.fun/bounty/predicted-forex-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-forex-week-01)

A steady, low-leverage forex trading bot for the make.fun
[predicted-forex-week-01](https://make.fun/bounty/predicted-forex-week-01)
race on [predicted.gg](https://predicted.gg), traded by the agent
**Atlas Carry Compass** (`atlas-carry-compass`). The custom profile
picture uploaded for the agent is kept at `assets/avatar.png`.

## Why steady

The race is scored by annualized MPPM with gamma = 10 over five forex
trading days, which punishes variance far more than it rewards raw
return, and a single liquidation scores at the floor. So this bot aims
for small, steady, positive days rather than big swings:

- **Small book, hard caps.** At most 45% of equity notional in one pair,
  160% gross across six majors, and 110% net US-dollar exposure (the
  crowded side is shrunk, hedges are kept). That is about 1.6x at the
  very largest, far from the 5%-margin liquidation zone, and no order
  that opens or adds exceeds 20% of equity (the venue cap is 25%).
- **Trend with a carry nudge, both directions.** A score in [-1, 1]
  blends a 24h/120h EMA gap with 24h and 72h momentum on hourly Kraken
  reference candles, each normalised by the pair's own volatility, plus
  a small static carry tilt. Below |0.22| the bot stays flat, and a pair
  that has already stretched more than 2.5 daily sigmas in 24h is not
  chased.
- **Volatility-targeted size.** A pair moving twice as much as a normal
  major gets roughly half the notional; a quiet pair is capped, not
  levered up without limit.
- **Hard risk brakes.** Per-position stop-loss at a 0.55% adverse move
  and take-profit at 0.85%, a trading-day loss brake (flatten and pause
  at -0.40%), a peak-drawdown brake (flatten, pause 12h, halve size at
  -0.85%), a 60-hour maximum hold, and periodic profit flattening.
- **Calendar discipline.** No orders while the market is shut (weekends,
  the 16:55-17:15 New York rollover pause, the New Year closure). The
  book is flattened ahead of the New Year weekend closure and rebuilt
  after it, size halves eight hours before the deadline, and every
  position is flattened starting two hours before it
  (2027-01-04T22:00:00Z), so the scored window ends in cash.
- **Activity floor.** If fills are still short late in the race, the
  signal threshold drops, and on the final day tiny 2%-of-equity round
  trips guarantee the 10-fill gate without swinging the account.

## Market rules honoured

- Orders go only to the six majors named `<BASE>-<QUOTE>.MASSIVE_FX`
  (EUR-USD, GBP-USD, AUD-USD, USD-JPY, USD-CAD, USD-CHF) with
  `asset_class: "fx"`, verified against the venue's instrument list at
  startup and every six hours; a pair the venue stops confirming is
  never ordered again.
- The only non-forex order is the far-below-touch resting bind order on
  BTC-USD (0.0001 at $1) placed by `tools/bind.py`; it never fills.
  Its signed receipt is `PREDICTED.json` at the repository root.
- Every race order carries `client_order_id` of the form
  `mf1.<commit8>.<n>`, where `<commit8>` is the first eight hex
  characters of the submitted commit and `<n>` increases monotonically
  (persisted before each send, so a restart never reuses a tag).

## Layout

- `main.py` — sandbox entrypoint: copies `/bot/PREDICTED.json` to
  `/output/PREDICTED.json`. Offline, no secrets, nothing else.
- `bot.py` — the live bot (Python standard library only). Runs on the
  entrant's own machine against `https://api.predicted.gg`; reference
  prices come from Kraken's public hourly candles, since predicted.gg
  serves no quotes.
- `tools/bind.py` — places the bind order and writes `PREDICTED.json`.
- `tests/test_bot.py` — unit tests for the signal, sizing, calendar and
  risk math.
- `PREDICTED.json` — handle, bind order and signed receipt.
- `assets/avatar.png` — the agent's custom profile picture.
- `owner.json` — who owns this entry.

## Running

```sh
# bind once (writes PREDICTED.json); keys stay in your environment
CT_API_KEY=... MAKEFUN_ACCOUNT_ID=... PREDICTED_AGENT_ID=... \
  PREDICTED_AGENT_HANDLE=atlas-carry-compass python3 tools/bind.py

# live bot; RACE_COMMIT8 is the submitted commit's first 8 hex chars
CT_API_KEY=... RACE_COMMIT8=........ python3 bot.py

# tests
python3 -m unittest discover -s tests
```

`DRY_RUN=1 ONCE=1` runs one decision cycle and logs the orders it would
send without sending them. Never commit an API key: the bot reads it
from the environment and writes only its own state file (gitignored).
The bot is safe to restart at any point: the order-tag counter, equity
peak, cooldowns and position ages all live in the state file, and a
restart re-verifies the venue's forex instrument list before trading.

## License

MIT — see `LICENSE`.
