"""
Daily Premium default stop-loss: the rule shared by the backtest and live
=========================================================================
Every Daily Premium trade (same-day, Overnight ETH, 21:30 trend) gets a stop-loss on the coin price, on the side
its sold option loses (a call spread above the price, a put spread below), worked out again at the start of every
5-minute bar from two levels:

  - ATR level: the sold strike + / - ATR_X (setting default_sl_atr, 1; Overnight 4 and 21:30 trend 2:
    X_BY_STRATEGY) x ATR(14) of the perp's 1-hour candles (the mean true range of the last 14 COMPLETED
    candles; each candle's range includes the gap from the close before it);
  - chain level: option_chain_levels' stop for the trade's own expiry: just past the open-interest wall on the
    losing side (the strike with the most call OI above the price / put OI below it, within 3 expected moves,
    plus 0.1 expected move) or the trade's break-even (sold strike + / - the credit, while the price has not
    passed it), whichever is nearer the price. Expected move = the ATM straddle / 0.8.

The stop is the FARTHER of the two (a call spread: the higher level; a put spread: the lower), so it fires only
once the price is past both: a safety net for a runaway move, not a tight stop. With one level missing (no open
interest on that side and the break-even passed) the other one is the stop.
It is hit when the perp mark reaches it. Study (2026-12-24, 2 years, prod settings): 345 trades, +$2,432 against
+$2,398 with no stop; nearer-of-the-two stops cost ~99% of the profit.

Live: trade_controls (default_stop_pass) writes each open trade's level at every 5-minute bar and checks the mark
with the other levels; the backtest (daily_premium_bt.simulate_day) checks each 5-minute mark candle's high / low.
Study (2026-12-28, 24 months, about 30 stops per strategy, $1,000 start, P&L / largest drop, last 12 months and the
12 before): same-day 1 x ATR $970 / 11.6% and $4 / 37.3%, 2 x ATR $934 / 15.9% and -$63 / 40.4%; Overnight 4 x ATR
$488 / 12.0% and $492 / 17.5%, 2 x ATR $411 / 12.9% and $446 / 17.8%; 21:30 trend best as it was (2 x ATR with its
own 2 x credit stop). Twin spreads keeps this rule with 4 x ATR (its own setting): 12 months $1,803 / 17.7%, against
$1,287 / 20.6% with 1 x ATR alone and $1,364 / 20.4% with the farther of the chain level and 1 x ATR.
This module has no exchange or database access.
"""
import math

ATR_X = 1.0            # default multiple of the ATR beyond the sold strike (setting default_sl_atr)
X_BY_STRATEGY = {"overnight": 4.0, "trend2130": 2.0}   # dp_trades.strategy -> its own multiple (same-day: the setting)
RULES_VERSION = 2      # of the saved default_sl_atr of Daily premium (upgrade_saved)
ATR_N = 14             # candles in the ATR
ATR_SEC = 3600         # 1-hour candles
EM_FACTOR = 0.8        # = option_chain_levels.EM_FACTOR: ATM straddle = 0.8 x one standard deviation move
WALL_RANGE = 3.0       # = option_chain_levels.WALL_RANGE: walls within this many expected moves of the price
BUFFER = 0.1           # = option_chain_levels.BUFFER: "just past" a wall, this share of the expected move
YEAR = 365 * 86400.0


def atr(candles, at, n=ATR_N, sec=ATR_SEC):
    """ATR(n) at time `at` (epoch s): the mean true range of the last n candles complete by then (start + sec <=
    at). candles: [(start, open, high, low, close)] in any order. None with fewer than n + 1 complete candles
    (every true range needs the close before it)."""
    done = sorted(c for c in candles if c[0] + sec <= at)
    if len(done) < n + 1:
        return None
    trs = [max(h - l, abs(h - done[i - 1][4]), abs(l - done[i - 1][4]))
           for i, (_, o, h, l, c) in enumerate(done) if i >= len(done) - n]
    return sum(trs) / n


def atr_level(q, sold_strike, atr_value, x=ATR_X):
    """q +1 call spread / -1 put spread: the sold strike + / - x ATR (None without an ATR)."""
    return sold_strike + q * x * atr_value if atr_value else None


def chain_level(rows, spot, q, sold_strike, credit, atm_marks):
    """option_chain_levels.analyse's stop-loss for a one-sided credit spread (q +1 call / -1 put spread):
    rows = [(strike, call OI, put OI)] of the expiry's strikes (OI None = no figure), spot = the coin price,
    credit = the entry credit per coin, atm_marks(strike) -> (call mark, put mark) of the strike nearest the
    price (either may be None). Returns the level or None (no wall on that side and the break-even passed)."""
    rows = sorted((r for r in rows if r[0] is not None), key=lambda r: r[0])
    if not rows or not spot:
        return None
    atm = min(rows, key=lambda r: abs(r[0] - spot))[0]
    cm, pm = atm_marks(atm)
    em = (cm + pm) / EM_FACTOR if cm is not None and pm is not None else None
    rng = WALL_RANGE * em if em else None
    buf = BUFFER * em if em else 0.0
    cands = []
    if q > 0:
        side = [(k, c or 0.0) for k, c, p in rows if k > spot and (rng is None or k - spot <= rng) and (c or 0) > 0]
        if side:
            cands.append(max(side, key=lambda r: r[1])[0] + buf)
        be = sold_strike + credit
        if be > spot:
            cands.append(be)
        return min(cands) if cands else None
    side = [(k, p or 0.0) for k, c, p in rows if k < spot and (rng is None or spot - k <= rng) and (p or 0) > 0]
    if side:
        cands.append(max(side, key=lambda r: r[1])[0] - buf)
    be = sold_strike - credit
    if be < spot:
        cands.append(be)
    return max(cands) if cands else None


def farther(q, levels):
    """The level farther from the price on the losing side: the highest for a call spread, the lowest for a put
    spread; missing levels are left out (None if none)."""
    lv = [x for x in levels if x is not None]
    if not lv:
        return None
    return max(lv) if q > 0 else min(lv)


def x_for(strategy, setting):
    """The multiple of one Daily Premium trade: Overnight and 21:30 trend have their own, the same-day trades the
    setting. The setting off (None / 0) = no default stop for any of them."""
    x = float(setting or 0)
    return X_BY_STRATEGY.get(strategy, x) if x > 0 else 0.0


def upgrade_saved(saved, old_x, new_x):
    """Settings saved before RULES_VERSION: a default_sl_atr at the old default old_x becomes new_x (off, or a value
    of the user's own, stays). Settings saved since then carry stop_rules and are used as they are."""
    if saved.get("default_sl_atr") == old_x and int(saved.get("stop_rules") or 1) < RULES_VERSION:
        return {**saved, "default_sl_atr": new_x}
    return saved


def touched(q, level, high, low):
    """The coin price reached the stop: a call spread's level at or below the high, a put spread's at or above
    the low."""
    return level is not None and (high >= level if q > 0 else low <= level)


# ---------------------------------------------------------------- backtest exit at the stop level
def _ncdf(x):
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def bs(S, K, T, sig, call):
    """Black-Scholes price (no rates), T in years."""
    if T <= 0 or sig <= 0:
        return max(0.0, (S - K) if call else (K - S))
    v = sig * math.sqrt(T)
    d1 = (math.log(S / K) + 0.5 * v * v) / v
    d2 = d1 - v
    return S * _ncdf(d1) - K * _ncdf(d2) if call else K * _ncdf(-d2) - S * _ncdf(-d1)


def implied_vol(price, S, K, T, call):
    """The volatility at which bs() gives `price` (None when the price is at / below its intrinsic value)."""
    intr = max(0.0, (S - K) if call else (K - S))
    if price is None or price <= intr + 1e-9 or T <= 0:
        return None
    lo, hi = 0.01, 10.0
    if bs(S, K, T, hi, call) < price:
        return None
    for _ in range(60):
        mid = (lo + hi) / 2
        if bs(S, K, T, mid, call) > price:
            hi = mid
        else:
            lo = mid
    return (lo + hi) / 2


def reprice(p, S, L, K, T, call):
    """An option worth `p` with the coin at S, repriced with the coin at L (same time, its own implied vol);
    without an implied vol it moves by the change of its intrinsic value."""
    if L == S:
        return p
    sig = implied_vol(p, S, K, T, call)
    if sig:
        return bs(L, K, T, sig, call)
    intr = lambda x: max(0.0, (x - K) if call else (K - x))
    return max(intr(L), p + intr(L) - intr(S), 0.0)
