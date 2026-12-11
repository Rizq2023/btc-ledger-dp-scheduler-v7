#!/usr/bin/env python3
"""BTC Ledger v7 — rolling-horizon DP scheduler (v6) plus three small,
separately tested changes.

Base (v6): per asset, per step, forecast the next H=48 log-prices from a
slow 24/48-step momentum drift plus a small pull to the 96-step
log-price mean, solve a tiny dynamic program over flat/long states
that maximises terminal log wealth minus a drawdown penalty (gamma
per forecasted down-step while long), execute only the first action,
re-plan every step. Size comes from drift mu; a 4% trailing stop and
a 3% global equity breaker guard the (1 - worst drawdown) factor.

v7 adds, each behind an env knob. What survived testing on the
practice window (288 steps, 1-4 Dec) is ONLY the failsafe, which is
why it is the default; the other two were tested and dropped:
1. FAILSAFE (V7_FAILSAFE=1, default ON): if no trade has ever filled
   by step 250, force one buy of 20% of holdings in the lowest-sigma
   asset. An entry with zero filled trades can never take a prize,
   so this is pure insurance for a flat final window; on the
   practice window it never fires (v6 already trades in the first
   half), and synthetic flat/downtrend windows pass with >=1 trade
   while v6 scores 0 trades in both.
2. REGIME GATE (V7_GATE=1, default OFF): a buy additionally needs
   either current volatility at or above the median of that asset's
   own sigma history, or the price at least V7_GATE_PCT away from
   its 96-step mean. Tested at 1.0/1.5/2.0% (and 90% as a sanity
   check): it never binds on the practice window — every v6 buy
   already passes on the sigma leg — so it cannot fix the flat-half
   bleed (H1 stays 0.9840) and was dropped rather than carried as
   unmeasured final-window risk.
3. TWO POSITIONS (V7_TWOPOS=1, default OFF): when at least two
   assets signal a buy on the same step, up to V7_MAXPOS of them
   (ranked by edge mu/sigma) may buy, with the cash split equally
   between them, and at most V7_MAXPOS positions open at once.
   Counted first: 14 signal-simultaneous steps but only 1 where
   two assets were actually free to buy (<5), so the change was
   cancelled per plan; the ablation confirms it (identical score),
   and capping at 1 or 3 positions is worse (1.0191 / 1.0323 vs
   1.0375), so 2 stays the middle value.

Final v7 = v6 + failsafe. Practice: score 1.0375, final 1.0591 BTC,
worst drawdown 2.04%, 8 trades (H1 0.9840, H2 1.0430) — identical
to v6, plus the 0-trade insurance. Walk-forward quarters (fresh bot
per 72 steps): Q1 0.9941, Q2 0.9857, Q3 1.0000 (no trade), Q4
1.0290 — only 2/4 quarters >= 1.0000, the known flat-regime
weakness; the failsafe is what keeps a flat final window
prize-eligible instead of scoreless.

Stdlib only, 100% deterministic: no time, no randomness, no I/O
besides stdin/stdout (stderr only when V7_DEBUG=1). Integer
accounting mirrors RULES.txt exactly: fills at the next candle
open, 0.3% fee, pct of total holdings.
"""
import sys
import json
import math
import os

SCALE = 10 ** 12
STEP_MS = 900000
ASSETS = ("ETH", "SOL", "RAY")
START = 10 ** 12
H = int(os.environ.get("DP_H", "48"))
TRAIL = float(os.environ.get("DP_TRAIL", "0.04"))
BREAKER_PCT = float(os.environ.get("DP_BREAKER", "0.03"))
GAMMA = float(os.environ.get("DP_GAMMA", "1.0"))
DAMP = float(os.environ.get("DP_DAMP", "1.0"))
PULL = float(os.environ.get("DP_PULL", "0.005"))
BUY_MU = float(os.environ.get("DP_BUY_MU", "0.0004"))
# v7 knobs: failsafe ON (the only change that survived testing);
# gate and two-position knobs stay OFF by default.
V7_FAILSAFE = os.environ.get("V7_FAILSAFE", "1") == "1"
V7_FAILSAFE_STEP = int(os.environ.get("V7_FAILSAFE_STEP", "250"))
V7_GATE = os.environ.get("V7_GATE", "0") == "1"
V7_GATE_PCT = float(os.environ.get("V7_GATE_PCT", "0.015"))
V7_TWOPOS = os.environ.get("V7_TWOPOS", "0") == "1"
V7_MAXPOS = int(os.environ.get("V7_MAXPOS", "2"))
V7_DEBUG = os.environ.get("V7_DEBUG", "0") == "1"
SIZE_DP = 0.6
FEE = 0.003
WARMUP = 24
LAST_BUY_STEP = 272
BREAKER_COOLDOWN = 16
SELL_COOLDOWN = 3


def clamp(x, lo, hi):
    return lo if x < lo else hi if x > hi else x


def median(vals):
    s = sorted(vals)
    n = len(s)
    if n == 0:
        return 0.0
    m = n // 2
    if n % 2:
        return s[m]
    return 0.5 * (s[m - 1] + s[m])


class AssetState:
    __slots__ = ("closes", "mu", "mu_raw", "sigma", "logmean", "pos", "pending",
                 "entry_close", "peak_close", "cooldown_until", "m12",
                 "sig_hist")

    def __init__(self):
        self.closes = []
        self.mu = 0.0
        self.mu_raw = 0.0
        self.sigma = 0.002
        self.logmean = None
        self.pos = 0
        self.pending = None  # (side, spend, t_dec)
        self.entry_close = None
        self.peak_close = None
        self.cooldown_until = -1
        self.m12 = 0.0
        self.sig_hist = []


def forecast_logs(st, horizon):
    """Forecast log-prices l[0..horizon] from the last close."""
    logp = math.log(st.closes[-1])
    mu = st.mu
    lm = st.logmean if st.logmean is not None else logp
    out = [logp]
    cur = logp
    for _ in range(horizon):
        pull = clamp(-PULL * (cur - lm), -0.002, 0.002)
        cur = cur + mu + pull
        out.append(cur)
    return out


def dp_first_action(st, horizon):
    """Backward DP over flat/long. Returns 'buy'/'sell'/'hold' for step 0.

    Wealth is in log units relative to sleeve equity 1.0. Long state
    holds SIZE_DP of wealth in the asset; the rest stays cash.

    Bellman recursion, backward from the horizon H:
      V_H(flat) = 0 (nothing held, nothing owed)
      V_H(long) = log(1 - FEE*s) (the position must be sold at H)
      V_k(flat) = max( hold: V_{k+1}(flat),
                        buy:  log(1 - FEE*s) + V_{k+1}(long) )
      V_k(long) = max( hold: log(1 + s*(p_{k+1}/p_k - 1))
                              - GAMMA * max(0, log p_k - log p_{k+1})
                              + V_{k+1}(long),
                        sell: log(1 - FEE*s) + V_{k+1}(flat) )
    The GAMMA term is the drawdown penalty: holding through a
    forecasted down-step costs extra, so the plan prefers to be flat
    into a forecasted drop — the DP's analogue of the score factor
    (1 - worst drawdown). Only the k=0 action is ever executed; the
    whole plan is rebuilt from the next candle (MPC), so a stale
    forecast can never commit the bot to a multi-step sequence.
    """
    if not st.closes:
        return "hold"
    logs = forecast_logs(st, horizon)
    s = SIZE_DP
    # V[k][0] = flat, V[k][1] = long, at step k (price logs[k]).
    v_flat = [0.0] * (horizon + 1)
    v_long = [0.0] * (horizon + 1)
    # Terminal: a long position must be sold at the horizon (fee).
    v_long[horizon] = math.log(1.0 - FEE * s)
    v_flat[horizon] = 0.0
    for k in range(horizon - 1, -1, -1):
        ratio = math.exp(logs[k + 1] - logs[k])
        down = max(0.0, logs[k] - logs[k + 1])
        # flat at k: hold, or buy (fee, then long from k+1)
        hold_flat = v_flat[k + 1]
        buy_flat = math.log(1.0 - FEE * s) + v_long[k + 1]
        v_flat[k] = hold_flat if hold_flat >= buy_flat else buy_flat
        # long at k: hold (wealth follows price, minus DD penalty),
        # or sell (fee, then flat from k+1)
        hold_long = (math.log(1.0 + s * (ratio - 1.0))
                     - GAMMA * down + v_long[k + 1])
        sell_long = math.log(1.0 - FEE * s) + v_flat[k + 1]
        v_long[k] = hold_long if hold_long >= sell_long else sell_long
    # First action at k=0, recomputed from the k=0 values.
    ratio0 = math.exp(logs[1] - logs[0]) if horizon >= 1 else 1.0
    down0 = max(0.0, logs[0] - logs[1]) if horizon >= 1 else 0.0
    if st.pos > 0:
        hold_long = (math.log(1.0 + s * (ratio0 - 1.0))
                     - GAMMA * down0 + v_long[1])
        sell_long = math.log(1.0 - FEE * s) + v_flat[1]
        return "sell" if sell_long > hold_long else "hold"
    hold_flat = v_flat[1]
    buy_flat = math.log(1.0 - FEE * s) + v_long[1]
    return "buy" if buy_flat > hold_flat else "hold"


def size_pct(st):
    """Buy size (% of total holdings) from forecast drift mu."""
    if st.mu >= 0.0010:
        return 100
    if st.mu >= 0.0007:
        return 80
    if st.mu >= 0.0005:
        return 60
    return 40


def gate_ok(st):
    """v7 regime gate: buy only in a live regime. Passes when current
    volatility is at or above the median of this asset's own sigma
    history, or the price sits at least V7_GATE_PCT away from its
    96-step mean. Off (V7_GATE=0) it always passes."""
    if not V7_GATE:
        return True
    if not st.sig_hist:
        return True
    if st.sigma >= median(st.sig_hist):
        return True
    if st.logmean is not None and st.closes:
        dev = abs(math.exp(math.log(st.closes[-1]) - st.logmean) - 1.0)
        if dev >= V7_GATE_PCT:
            return True
    return False


def buy_signal(st, asset, step, breaker, breadth, best_mu_asset, horizon):
    """Signal-only buy test: same conditions as the buy branch minus
    positions, cash and pending orders. Used to count simultaneous
    qualifying assets and to pick the top-V7_MAXPOS set."""
    if len(st.closes) < WARMUP or step > LAST_BUY_STEP:
        return False
    if step < st.cooldown_until or breaker:
        return False
    dp_buy = (st.mu > BUY_MU
              and dp_first_action(st, horizon) == "buy")
    breadth_buy = (breadth >= 2 and best_mu_asset == asset
                   and st.mu >= 0.0008)
    return bool(dp_buy or breadth_buy)


def main():
    st = {a: AssetState() for a in ASSETS}
    latest = {}
    btc_bal = START
    peak = START
    step = -1
    last_t = None
    breaker_until = -1
    trades_done = 0
    failsafe_fired = False
    sig_snap = {a: 0.002 for a in ASSETS}
    max_open = 0

    def holdings():
        e = btc_bal
        for a, q in ((a, st[a].pos) for a in ASSETS):
            if q > 0 and a in latest:
                e += q * latest[a] // SCALE
        return e

    out = sys.stdout
    for line in sys.stdin:
        try:
            ln = json.loads(line)
        except ValueError:
            out.write('{"action":"hold"}\n')
            out.flush()
            continue
        asset = ln.get("asset")
        if asset not in st:
            out.write('{"action":"hold"}\n')
            out.flush()
            continue
        a = st[asset]
        t = int(ln["t"])
        if last_t is None or t != last_t:
            if V7_DEBUG and last_t is not None:
                prev = step
                brk_prev = prev < breaker_until
                br = sum(1 for s in st.values() if s.mu > 0.0003)
                best_prev = max(ASSETS, key=lambda k: st[k].mu)
                hz = min(H, max(1, 288 - prev - 1))
                sig = {k: buy_signal(st[k], k, prev, brk_prev, br,
                                     best_prev, hz) for k in ASSETS}
                nq = sum(1 for v in sig.values() if v)
                nqf = sum(1 for k, v in sig.items()
                          if v and st[k].pos == 0 and st[k].pending is None)
                op = sum(1 for s in st.values() if s.pos > 0)
                sys.stderr.write(
                    "DBG step=%d nqual=%d nqual_free=%d open=%d trades=%d\n"
                    % (prev, nq, nqf, op, trades_done))
            sig_snap = {k: st[k].sigma for k in ASSETS}
            step += 1
            last_t = t
        open_px = int(ln["open"])
        close_px = int(ln["close"])
        # Apply this asset's pending fill (fills at this candle's open).
        if a.pending is not None and t == a.pending[2] + STEP_MS:
            side, spend, _td = a.pending
            a.pending = None
            if side == "buy":
                if spend <= btc_bal:
                    qty = (spend * 9970 // 10000) * SCALE // open_px
                    if qty > 0:
                        btc_bal -= spend
                        a.pos += qty
                        a.entry_close = open_px
                        a.peak_close = open_px
                        trades_done += 1
            else:  # sell: whole position
                qty = a.pos
                if qty > 0:
                    proceeds = (qty * open_px // SCALE) * 9970 // 10000
                    btc_bal += proceeds
                    a.pos = 0
                    a.entry_close = None
                    a.peak_close = None
                    a.cooldown_until = step + SELL_COOLDOWN
                    trades_done += 1
        latest[asset] = close_px
        # Update indicators from this close.
        if a.closes:
            prev = a.closes[-1]
            r = math.log(close_px / prev)
            alpha_sig = 1.0 - 0.5 ** (1.0 / 24.0)
            a.sigma = (1.0 - alpha_sig) * a.sigma + alpha_sig * abs(r)
            alpha_mean = 1.0 - 0.5 ** (1.0 / 96.0)
            lp = math.log(close_px)
            a.logmean = lp if a.logmean is None else (
                (1.0 - alpha_mean) * a.logmean + alpha_mean * lp)
        else:
            a.logmean = math.log(close_px)
        a.closes.append(close_px)
        # Slow momentum: legs last ~100-200 steps; per-step drift from
        # 24- and 48-step log returns (not the noisy 6-step EWMA).
        n = len(a.closes)
        if n > 48:
            m24 = (math.log(a.closes[-1]) - math.log(a.closes[-25])) / 24.0
            m48 = (math.log(a.closes[-1]) - math.log(a.closes[-49])) / 48.0
            a.mu = clamp(DAMP * (0.5 * m24 + 0.5 * m48), -0.0025, 0.0025)
        elif n > 24:
            m24 = (math.log(a.closes[-1]) - math.log(a.closes[-25])) / 24.0
            a.mu = clamp(DAMP * m24, -0.0025, 0.0025)
        else:
            a.mu = 0.0
        if n > 12:
            a.m12 = (math.log(a.closes[-1]) - math.log(a.closes[-13])) / 12.0
        a.sigma = max(a.sigma, 0.001)
        a.sig_hist.append(a.sigma)
        if a.pos > 0 and a.peak_close is not None:
            a.peak_close = max(a.peak_close, close_px)
        # Equity / breaker (checked on every line).
        e = holdings()
        if e > peak:
            peak = e
        breaker = step < breaker_until
        if not breaker and e <= peak * (1.0 - BREAKER_PCT):
            breaker_until = step + BREAKER_COOLDOWN
            breaker = True
        # Decide. Cross-asset breadth: a leg that lifts >=2 assets at
        # once is a regime change, not noise — buy the strongest asset
        # at full size and rotate when another asset takes the lead.
        breadth = sum(1 for s in st.values() if s.mu > 0.0003)
        best_mu_asset = max(ASSETS, key=lambda k: st[k].mu)
        action = {"action": "hold"}
        if a.pending is None:
            if a.pos > 0:
                stop = (a.peak_close is not None
                        and close_px <= a.peak_close * (1.0 - TRAIL))
                rotate = (breadth >= 2 and best_mu_asset != asset
                          and a.mu < 0.0
                          and st[best_mu_asset].mu > 0.0005)
                if stop or breaker or a.mu < -0.0001 or rotate:
                    action = {"action": "sell", "pct": 100}
                elif len(a.closes) >= WARMUP:
                    horizon = min(H, max(1, 288 - step - 1))
                    if dp_first_action(a, horizon) == "sell":
                        action = {"action": "sell", "pct": 100}
            else:
                # v7 failsafe: no filled trade ever by step 250 -> force
                # one 20% buy in the lowest-sigma asset (snapshot from
                # the end of the previous step). Bypasses DP/mu/gate/
                # breaker/cooldown on purpose: the 0-trade bar is the
                # only thing it guards. Fires at most once.
                if (V7_FAILSAFE and not failsafe_fired
                        and trades_done == 0 and step == V7_FAILSAFE_STEP
                        and asset == min(ASSETS,
                                         key=lambda k: sig_snap[k])):
                    spend = e * 20 // 100
                    reserved = sum(
                        s.pending[1] for s in st.values()
                        if s.pending is not None and s.pending[0] == "buy")
                    if spend > 0 and spend <= btc_bal - reserved:
                        action = {"action": "buy", "pct": 20}
                        failsafe_fired = True
                elif (len(a.closes) >= WARMUP and step <= LAST_BUY_STEP
                        and step >= a.cooldown_until and not breaker):
                    horizon = min(H, max(1, 288 - step - 1))
                    dp_buy = (a.mu > BUY_MU
                              and dp_first_action(a, horizon) == "buy")
                    breadth_buy = (breadth >= 2 and best_mu_asset == asset
                                   and a.mu >= 0.0008)
                    if (dp_buy or breadth_buy) and gate_ok(a):
                        pct = 100 if breadth_buy else size_pct(a)
                        ok = True
                        if V7_TWOPOS:
                            q = [k for k in ASSETS
                                 if buy_signal(st[k], k, step, breaker,
                                              breadth, best_mu_asset,
                                              horizon)]
                            if len(q) >= 2:
                                ranked = sorted(
                                    q,
                                    key=lambda k: st[k].mu / max(st[k].sigma,
                                                                0.001),
                                    reverse=True)
                                chosen = ranked[:V7_MAXPOS]
                                if asset not in chosen:
                                    ok = False
                                else:
                                    pct = min(pct, 100 // len(chosen))
                            if ok:
                                open_pos = sum(
                                    1 for s in st.values() if s.pos > 0)
                                pend_buys = sum(
                                    1 for s in st.values()
                                    if s.pending is not None
                                    and s.pending[0] == "buy")
                                if open_pos + pend_buys >= V7_MAXPOS:
                                    ok = False
                        if ok:
                            spend = e * pct // 100
                            reserved = sum(
                                s.pending[1] for s in st.values()
                                if s.pending is not None
                                and s.pending[0] == "buy")
                            if spend > 0 and spend <= btc_bal - reserved:
                                action = {"action": "buy", "pct": pct}
        # Record the order as pending (mirrors the harness fill logic).
        if action["action"] == "buy":
            a.pending = ("buy", e * action["pct"] // 100, t)
        elif action["action"] == "sell":
            a.pending = ("sell", 0, t)
        if V7_DEBUG:
            op = sum(1 for s in st.values() if s.pos > 0)
            if op > max_open:
                max_open = op
        out.write(json.dumps(action, separators=(",", ":")) + "\n")
        out.flush()
    if V7_DEBUG:
        sys.stderr.write("DBG max_open=%d trades_done=%d\n"
                         % (max_open, trades_done))


if __name__ == "__main__":
    main()
