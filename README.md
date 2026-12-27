# Selat Arus Perps

[![make.fun predicted-perps-week-01](https://make.fun/badge/predicted-perps-week-01.svg)](https://make.fun/bounty/predicted-perps-week-01)
[![rank](https://make.fun/badge/predicted-perps-week-01/Rahullpc/predicted-perps-week-01/rank.svg)](https://make.fun/bounty/predicted-perps-week-01)
[![reward](https://make.fun/badge/predicted-perps-week-01/Rahullpc/predicted-perps-week-01/reward.svg)](https://make.fun/bounty/predicted-perps-week-01)

A live paper-trading bot for the [make.fun](https://make.fun) bounty
[predicted-perps-week-01](https://make.fun/bounty/predicted-perps-week-01):
a seven-day crypto perpetuals race on [predicted.gg](https://predicted.gg)
(2026-12-26T23:48Z to 2027-01-02T23:48Z), scored by MPPM at gamma = 10 over
eight UTC daily splits. Paid places require beating the cash par floor
(MPPM > 0), and a single liquidation floors the entry at -100, so the whole
design is about earning a small, steady excess return with the least
variance possible — a strait current, not a speedboat.

## Strategy

Universe: BTC, ETH, SOL and HYPE USD perpetuals
(`<BASE>-PERP.HYPERLIQUID`, `asset_class: "crypto"`), long or short.
Maximum target weights are BTC 14%, ETH 11%, SOL 8%, HYPE 7% of equity —
gross exposure never exceeds 40% of equity, far below the 5x leverage cap,
so liquidation is structurally out of reach.

Every two hours the bot recomputes a trend score per name from Hyperliquid
public candles (1h closes, 4h as fallback), so a restart has a signal
immediately instead of waiting to rebuild local history:

```
score = 0.5 * ret24h + 0.3 * ret72h + 0.2 * (EMA12 - EMA48) / EMA48
```

- Long when the score is above +0.15%, short below -0.15%, flat between.
- Weak trends (|score| < 0.6%) trade at 0.6x size.
- When trailing 48h hourly-return volatility exceeds 0.9% per hour, that
  name trades at half size.
- An order is sent only when the notional delta is at least 1.5% of
  equity; no single order exceeds 20% of equity (race cap: 25%).
- Reducing a position uses an exact quantity so the book never overshoots
  its target; opening or adding uses USD notional market orders.
- Every race order is tagged `mf1.<commit8>.<n>` with a monotonically
  increasing, persisted counter.

## Risk rails (checked every 5-minute poll)

MPPM at gamma = 10 punishes a bad day far more than it rewards a good one,
so the rails are deliberately tight:

- Day PnL at or below -0.40% of day-start equity: flatten everything and
  stop trading for the rest of the UTC day.
- Day PnL at or above +0.70%: flatten everything and lock the profit for
  the rest of the UTC day.
- Drawdown of 1.2% or more from the race peak equity: flatten everything
  and halt trading for 12 hours.
- From 2027-01-02T22:30Z the book is flattened and no new position opens,
  so the deadline reading is taken flat.
- Before the race opens the bot only waits; it never trades pre-window.

The 40% gross cap and the daily guards fit MPPM at gamma = 10 because that
score charges variance and drawdown far more heavily than it credits raw
return: capping gross exposure keeps any single adverse move small relative
to equity, while the -0.40% stop and +0.70% lock truncate both tails of each
UTC day, so the eight daily splits stay consistently near par instead of one
deep loss dragging the whole race below the cash floor.

Funding accrues hourly on open positions; at these sizes it is a small
carry term either way, and the daily rails bound its cumulative effect.

## Layout

- `main.py` — sandbox entrypoint; copies `PREDICTED.json` from `/bot` to
  `/output` byte for byte. Nothing else in the sandbox is scored.
- `python/bot.py` — the live bot (Python 3 standard library only). Runs on
  the entrant's own infrastructure during the race window.
- `python/bind.py` — computes the deterministic `mf1:` bind nonce, places
  the non-filling resting BTC-USD limit order that binds the predicted.gg
  agent to this entry, and writes `PREDICTED.json` at the repo root.
- `PREDICTED.json` — the signed bind receipt (`handle`, `order`, `receipt`).

## Running the live bot

Set `CT_API_KEY` to the bound agent's predicted.gg API key and
`RACE_COMMIT8` to the first 8 hex characters of the submitted commit SHA,
then run `python3 python/bot.py`. Optional: `PREDICTED_API_URL` (default
`https://api.predicted.gg`), `STATE_PATH` for the persistent JSON state
file (order counter, day-start equity, peak, halt and lock flags; written
atomically), and `POLL_SEC` (default 300). Keys are read from the
environment only and are never committed. Paper trading only.
