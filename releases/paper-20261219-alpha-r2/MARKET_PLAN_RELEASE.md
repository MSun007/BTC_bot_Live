# Paper market plan — 21 November 2026

## Local sizing revision

Qualified trend entries target four contracts. The risk checks may approve two
or three contracts, and any approval below two skips the entry. Each confirmed
add targets the next rung of the v47 ladder (4, 6, 10, 15, 20) subject to the
existing stop-risk and portfolio limits. The cap is 20 total contracts with
at most four adds. The current trend plan still requires favorable progress
and protected open exposure on every add. The original deployment and replay
results below used the one-contract entry and three-contract cap.

## Original deployment

The active entry authority is a symmetric market plan. Existing paper plumbing,
account history, funding, execution ledger, ownership controls and protective exits
are retained. The legacy mean-reversion/failed-bounce entry path is retained for
regression comparisons; it is bypassed when market_plan_settings.enabled is true.

Completed hourly close beyond the preceding 24 hours' high/low, aligned 50/200
macro, 20-hour mean, three-hour momentum and volume ratio at least 1 are required.
Risk approves initial one contract, then one at a time to a cap of three, at most
two adds per campaign. An add requires a later completed hour, a fresh three-hour
extreme break, at least 0.5 ATR progress from the preceding fill, a net-profitable
position and all existing open legs protected after modeled exit costs.

One deterioration warning reduces half (integer contracts, once until alignment
returns). Two warnings, an opposite confirmed entry or the campaign's initial
three-hour extreme invalidation closes. Protective ATR/TP1/trailing/adaptive
exits have priority. No averaging down or same-order reversals. Data freshness,
ownership, kill switch, cooldown, funding, config integrity, re-entry guards,
leverage, equity and prospective stop-risk budget remain enforced. The 10k
profile retains $125 daily loss budget, three daily stops and $2,500 equity floor.
Entry risk is rechecked at the execution boundary. Rejected proposals and
successful actions are bounded, persisted events in the atomic cycle transaction.

Reward hurdle uses the actual first one-R TP1 objective and modeled fees/slippage.
Initial entries need at least 0.25R net room; adds 0.75R; gross objective must be
at least three times round-trip costs. A one-contract leg closes fully at TP1.
Fee-aware profit protection activates at 0.75R. Stops and these cost estimates
are assumptions for paper testing, not guaranteed loss bounds or execution prices.

Retrospective minute replays used completed spot hourly indicators, observed
futures minute opens and funding, with 6 bps + $0.12/contract fees and 1 bp
slippage. Gaps in futures quotes produce no fabricated orders. New-plan net P&L
was -$2.82, -$25.54, -$19.02 over Nov 1–8, Nov 8–15 08:00 UTC and Nov 15–21 11:00 UTC;
prior failed-bounce policy -$97.76, +$58.62, -$0.02. Sizes differ between policies.
These previously examined periods are not untouched out-of-sample evidence.
The new plan is unproven and underperformed the old policy in two windows.
Deployment is a small PAPER experiment; no performance reset or real orders.
