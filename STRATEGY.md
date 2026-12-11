# STRATEGY.md — DP scheduler + 0-trade failsafe (BTC Ledger v7)

## Idea in one line
Plan each trade like a schedule: forecast the next 48 candles, solve a
small dynamic program for the best buy/sell sequence on that forecast,
execute only its first step, then re-plan from scratch on the next
candle — and never risk finishing with zero filled trades, because a
zero-trade entry takes no prize even if its paper score is 1.0000.

## Why not trend-following with indicators
The v5 Turtle bot (KAMA + Donchian + Chandelier, 20–40% sizing,
14 trades) scored 1.0038 on the practice window while the leader
scored 1.4295. Measured on the practice data: each asset's best
single leg is +11% (SOL), +11.2% (ETH), +14.1% (RAY), and a
perfect-foresight DP schedule reaches 1.4445 BTC — so the winning
shape is catching 3–4 big legs with full size and rotating between
assets. A 40% cap and a slow breakout filter cannot compound that
way. The practice window also has two regimes: steps 0–144 are flat
(all assets within ±1%, best leg +1–5%), steps 144–288 trend up
(+8–9% per asset). Any policy must stay quiet in the flat regime
and go big in the trending one.

## How a decision is made (one candle line in, one decision out)
Per asset the bot keeps the closes it has seen and its own balance /
positions with the exact integer arithmetic of the rules.

### Forecast
- Slow drift mu: average of the 24-step and 48-step log returns,
  capped at ±0.25% per step. Legs last 30–200 steps, while one-step
  returns are ~0.3% noise, so a 6-step average is mostly noise —
  the 24/48-step drift is the signal (past-24 vs next-24 return
  correlation is ~0.5 on this data).
- A tiny mean-reversion pull (−0.005 × distance from the 96-step
  log-price mean) keeps the forecast from running away.
- Volatility sigma: EWMA of |log return| (half-life 24 steps).

### Dynamic program (rolling horizon, 48 steps)
States are flat / long (60% of sleeve wealth in the asset). The DP
maximises terminal log wealth minus γ=1.0 times the forecasted
down-steps while long — that penalty is the DP's version of the
(1 − drawdown) factor. A 0.3% fee is charged on each side. The bot
executes only the first action of the optimal plan and re-plans
every step.

### Entry (buy)
- At least 24 closes of history, no pending order, no position in
  this asset, breaker not active, step ≤ 272.
- DP says buy and mu > 0.04% per step, OR at least two assets are
  rising together (breadth ≥ 2) and this asset has the strongest
  drift (mu ≥ 0.08%) — a multi-asset rise is a regime change, and
  the strongest asset gets 100% of total holdings.
- Otherwise size by drift: mu ≥ 0.10% → 100%; ≥ 0.07% → 80%;
  ≥ 0.05% → 60%; else 40%. Minimum 20% is always respected.

### Exit (sell 100% of the position)
- Trailing stop: close falls 4% below the highest close since entry.
- Slow momentum dies: mu < −0.01% per step.
- Rotation: this asset's drift is negative while another asset's
  drift exceeds +0.05% and breadth ≥ 2.
- DP says sell.
- Global breaker: total equity falls 3% below its peak → sell
  everything and block new entries for 16 steps. Cooldown after any
  sale: 3 steps before re-entering the same asset.

### Failsafe (the v7 addition)
- If no trade has ever filled by step 250, the bot forces one buy
  of 20% of holdings in the asset with the lowest sigma (volatility)
  at the end of step 249. It bypasses the DP, drift, gate, breaker
  and cooldown checks on purpose: the only thing it guards is the
  minimum bar of one filled trade. It fires at most once, and on
  the practice window it never fires (v6 already trades in the
  first half), so practice behaviour is identical to v6.

## What was tried for v7 and dropped
- **Regime gate** (buy only when sigma is at or above its own
  running median, or price is ≥1.0/1.5/2.0% from the 96-step mean):
  tested at all three thresholds — it never binds on the practice
  window (every v6 buy already passes on the sigma leg, verified
  even with the distance threshold set to 90%), so it cannot fix
  the flat-half bleed and was dropped instead of carried as
  unmeasured final-window risk.
- **Two simultaneous positions** (up to 2 qualifying assets per
  step, cash split equally, ranked by edge mu/sigma): counted
  first — 14 steps where two assets signal a buy, but only 1 step
  where two were actually free to buy (fewer than 5), so the change
  was cancelled; the ablation confirms it (identical score), and
  capping at 1 or 3 positions is worse (1.0191 / 1.0323 vs 1.0375).
- **Drawdown sweep** (gamma 0.5/1.5, trailing stop 2%/6%,
  breaker 1.5%/5%, one at a time from the shipped v6 values):
  gamma and the looser stops/breaker change nothing; a 2% trailing
  stop (1.0079) and a 1.5% breaker (1.0253) are both worse. Nothing
  was adopted.

## Practice-window results (local replay harness, mirrors RULES.txt)
- v7: score **1.0375**, final **1.0591 BTC**, worst drawdown
  **2.04%**, 8 trades. First half 0.9840 (flat regime — 3 small
  RAY round trips are the known bleed), second half 1.0430.
  Walk-forward quarters (fresh bot per 72 steps): Q1 0.9941,
  Q2 0.9857, Q3 1.0000 (no trade), Q4 1.0290 — only 2 of 4
  quarters at or above 1.0000, the known flat-regime weakness.
- v6 (same code without the failsafe): identical numbers.
- Synthetic 0-trade windows (288 steps, drift 0 flat and −0.02%
  per step downtrend): v6 makes 0 trades in both; v7 makes 1 trade
  (flat) and 2 trades (downtrend) — the failsafe works.
- v5 Turtle: score 1.0038, final 1.0265, drawdown 2.21%, 14 trades.
- Momentum baseline from the kit: score 0.6208, drawdown 21.21%.
- Hold (no trades): score 1.0000 by definition.
- Hindsight DP upper bound (perfect foresight): 1.4445 — no online
  policy can claim that; v7 does not try to. The honest gap to the
  practice leader (1.4295) remains large.

## Limits and failure modes
- The final window (11–14 Dec) is unseen; parameters were tuned on
  the practice window only, and the two halves disagree (flat vs
  trending), so the tuned values are a compromise, not a fit.
- The walk-forward check (2 of 4 quarters ≥ 1.0000) says the bot
  loses a little in flat quarters; the failsafe keeps such a window
  prize-eligible, it does not make it profitable.
- A fast rotation rule (switch on 12-step momentum) was tested and
  rejected: it cut the full-window score to 0.99.
- A breadth ≥ 2 requirement on every buy was tested and rejected:
  it removed the flat-regime bleed but also the early trending
  entries (full score 1.0249).
- Determinism: pure stdlib, no time, no randomness, no network.
  Two runs over the full practice window produce byte-identical
  answers (864 lines).
