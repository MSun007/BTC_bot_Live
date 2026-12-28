# Paper release paper-20261219-alpha

Successor to `paper-20261126-ladder`. Paper only; real orders stay disabled.
The owner approved these changes and a fresh $10,000 paper performance period
on December 19, 2026.

## Why

On Coinbase BTC-USD candles from Jan 2021 to Dec 2026, the Nov 26 settings
lost money in every calendar year. The breakout signal is roughly
break-even before costs. Median trades lasted under four hours, so fees
consumed the edge. The same breakout shows positive drift over four to seven
days, so this release lets positions run.

## Changes

| Setting | Nov 26 ladder | This release | File |
| --- | --- | --- | --- |
| Warning reduce/exit, campaign invalidation, opposite-entry exit | On | Off (`plan_warning_exits: false`); warnings are still reported | `market_plan_settings.json`, `paper_market_plan.py` |
| Breakout lookback | 24 h | 72 h | `market_plan_settings.json` |
| Opening size | 4 contracts, minimum 2 | Stop risk plus round-trip costs within $50 (`risk_per_position_usd`), minimum 1 | `market_plan_settings.json`, `paper_plan_risk.py`, `paper_runtime.py` |
| Initial stop | 1.5 × ATR | 5 × ATR | `strategy_config.json` |
| Leg trailing stop | 0.5% from extreme | 8 × locked entry ATR from extreme (`LEG_TSL_TRAIL_ATR`) | `strategy_config.json`, `larry_perp_v1.py` |
| Macro regime | SMA 50/200 hourly | SMA 200/800 hourly | `strategy_config.json` |
| Candle history | 300 bars, one request | `MACRO_SLOW_SMA + 30` bars (830), paged in requests of at most 300 | `larry_perp_v1.py` |
| Adaptive defense | On | Off, so stops and trails own exits as in the backtest | `strategy_config.json` |

These stay the same: symmetric long and short entries, the 20-hour trend
mean, three-hour momentum, volume ratio of at least 1, the 4 → 6 → 10 → 15
→ 20 add ladder and its protection and progress checks, TP1 half at 1R, TSL
activation at 1.25R, the reward hurdles, the $125 daily loss limit, three
daily stops, the leverage cap, and the paper cost model.

Config identity: `CONFIG_VERSION` `v49_alpha_20261219`, canonical SHA-256
`b25f7b72c37791c7c43d425a2aef89783bf62d08b9a333c8a7962a3de49013f6`. The 10k
profile reports `v49_alpha_20261219_paper_10k_x5`.

## Validation

- 153 tests pass: the 143 existing tests plus 10 in `test_alpha_release.py`.
  The v1 mechanics tests pin the Nov 26 settings, so they still cover warning
  exits and 4-contract sizing.
- Signal parity: on 4,000 random hours of history, the release's
  `evaluate`, `calculate_signals` and `calculate_macro_regime_from_candles`
  gave the same entry decision as the research simulator every time.
- Research backtest (hourly signals, 5-minute execution, paper costs, no
  funding), 2021-01-01 to 2026-12-19:

| | Net | Sharpe | Max drawdown | Campaigns |
| --- | --- | --- | --- | --- |
| Nov 26 ladder | -$4,424 | -1.84 | $4,428 | 1,153 |
| This release | +$1,661 | 0.87 | $352 | 193 |
| This release, 2024-2026 only (out of sample) | +$990 | 0.88 | | |

These are simulation results, not expected returns. The edge is modest,
depends on a few large winners, and nearly disappears at double the
modelled costs. Funding, adaptive defense, cooldowns and re-entry guards are
not in the simulator.

## Fresh $10,000 paper period

The deployment script `deploy/paper-20261219-alpha/deploy.py` starts a new
SQLite account at `/var/lib/larry-paper/paper-10k-20261219.sqlite3`. It
leaves the Sept. 26 database untouched and backs it up first. It copies every
bucket object to `archive/paper-10k-20260926-final/` before removing the live
`paper_snapshot.json`, which the runtime treats as an existing run. The bucket,
dashboard, monitor and scheduler wiring stay the same.
