"""
Trade rules shared by every place that sets trade levels.

Minimum reward at T1: T1 must be at least MIN_T1_R (1.5) times as far from
the entry as the stop-loss. A closer T1 is moved OUT to exactly 1.5R; the
stop-loss is never moved (it sits where the structure puts it). T2/T3 keep
their levels when they are already beyond the new T1, otherwise they are
pushed out in 0.5R steps (T2 = T1 + 0.5R, T3 = T2 + 0.5R):

    BUY  @100, SL 90 (risk 10), T1 110 -> T1 115 (1.5R); T2 118 stays; T2 112 -> 120
    SELL @100, SL 110,          T1  95 -> T1  85

Applied in analyze.build_trade_plan (price action - live, backtest, Charts
levels, PDF), smc.SMC.plan, and price_triggers (when a rule is created and
again at the real fill price); live/paper entries re-apply it at the fill
price. Replaces the earlier "stop-loss at most 2x the T1 distance" cap.
"""

MIN_T1_R = 1.5        # T1 >= 1.5 x the stop distance
PUSH_STEP_R = 0.5     # T2/T3 pushed out in 0.5R steps when needed


def enforce_min_reward(side, entry, stop_loss, t1, t2=None, t3=None, min_r=MIN_T1_R):
    """Returns (t1, t2, t3, adjusted). side: 'buy' or 'sell'.

    Leaves the levels alone when the stop is on the wrong side of the entry
    (the callers' own validation reports that)."""
    try:
        entry, stop_loss, t1 = float(entry), float(stop_loss), float(t1)
    except (TypeError, ValueError):
        return t1, t2, t3, False
    risk = (entry - stop_loss) if side == "buy" else (stop_loss - entry)
    if risk <= 0:
        return t1, t2, t3, False
    d = 1 if side == "buy" else -1
    beyond = (lambda x, ref: x > ref + 1e-12) if side == "buy" else (lambda x, ref: x < ref - 1e-12)
    min_t1 = entry + d * min_r * risk
    adjusted = False
    if not (beyond(t1, min_t1) or abs(t1 - min_t1) <= 1e-12 * max(1.0, abs(entry))):
        t1, adjusted = min_t1, True
    if t2 is not None and not beyond(float(t2), t1):
        t2, adjusted = t1 + d * PUSH_STEP_R * risk, True
    if t3 is not None and t2 is not None and not beyond(float(t3), float(t2)):
        t3, adjusted = float(t2) + d * PUSH_STEP_R * risk, True
    return t1, (float(t2) if t2 is not None else None), (float(t3) if t3 is not None else None), adjusted


# ----------------------------------------------------------------------------
# Three targets with partial exits and a step-up trailing stop
#
#   T1 hit -> close 65% of the original size, stop moves to the entry (breakeven)
#   T2 hit -> close 25% of the original size, stop moves to T1
#   T3 hit -> close the rest (10%)
# The stop only ever moves in the trade's favour. Levels: T1 = the plan's
# first target, T2 = its second, T3 = the next 4H level beyond T2, else
# T2 + (T2 - T1) (analyze.build_trade_plan).
# ----------------------------------------------------------------------------
TARGET_SPLITS = (0.65, 0.25, 0.10)
EXIT_REASONS = ("T1", "T2", "T3")

# Exchange fees: each symbol's own Delta Exchange rates plus GST (delta_costs.futures_rates: read from
# Delta's product listing, cached; Delta's 2026-12-24 rates when it can't be read). Market orders
# (entries, stops, time / manual / kill-switch exits) pay the TAKER rate; target exits rest as limit
# orders and pay the MAKER rate. Shared by the backtests and the paper/live trade booking, so both
# report P&L after the same fees (live trades book Delta's actual commission instead).
# GST: Delta India adds 18% GST to every trading fee. Its listed rates leave it out; the commission it
# charges (paid_commission) includes it (checked on a live option fill, 2026-12-24). Every rate here
# is the listed rate x (1 + GST), so paper trades and backtests pay what a live trade pays.
# TAKER_FEE / MAKER_FEE: BTC / ETH / SOL's rates with GST, used when no symbol is given (research scripts).
GST = 0.18
TAKER_FEE = 0.0005 * (1 + GST)
MAKER_FEE = 0.0002 * (1 + GST)


def _rates(symbol):
    if not symbol:
        return TAKER_FEE, MAKER_FEE
    import delta_costs
    return delta_costs.futures_rates(symbol)


def taker_fee(symbol=None):
    return _rates(symbol)[0]


def exit_fee_rate(reason, symbol=None):
    taker, maker = _rates(symbol)
    return maker if reason in EXIT_REASONS else taker


def trade_fees(units, entry_price, exits, entry_rate=None, symbol=None, limit_entry=False):
    """Fees of a whole trade at `symbol`'s Delta rates: the entry (taker, or maker for a limit entry;
    `entry_rate` overrides) plus every exit part (exits: [{"fraction", "price", "reason"}]). In quote
    currency."""
    taker, maker = _rates(symbol)
    if entry_rate is None:
        entry_rate = maker if limit_entry else taker
    fee = abs(units) * entry_price * entry_rate
    for e in exits:
        fee += abs(units) * e["fraction"] * e["price"] * (maker if e["reason"] in EXIT_REASONS else taker)
    return fee


def part_fees(units, entry_price, exit_price, reason, symbol=None):
    """Fees of closing `units` at `exit_price`: that part's share of the entry
    fee plus the exit fee (so the parts of a trade add up to trade_fees)."""
    taker, maker = _rates(symbol)
    return abs(units) * (entry_price * taker + exit_price * (maker if reason in EXIT_REASONS else taker))


def extend_target(t1, t2):
    """Fallback third target: one more T1->T2 distance beyond T2."""
    return t2 + (t2 - t1)


def default_targets(side, entry, t1):
    """T2/T3 for a rule given only T1: T2 = T1 + (T1 - entry), T3 = T2 + (T2 - T1)."""
    t2 = t1 + (t1 - entry)
    return t2, extend_target(t1, t2)


def validate_targets(side, entry, t1, t2, t3):
    """Error message, or None if the targets are beyond the entry in order."""
    if side == "buy" and not (entry < t1 < t2 < t3):
        return f"For a BUY the targets must rise: entry {entry:g} < T1 < T2 < T3."
    if side == "sell" and not (entry > t1 > t2 > t3):
        return f"For a SELL the targets must fall: entry {entry:g} > T1 > T2 > T3."
    return None


def split_units(size):
    """Fractional sizes (paper): exactly 65 / 25 / 10 %."""
    a = size * TARGET_SPLITS[0]
    b = size * TARGET_SPLITS[1]
    return [a, b, size - a - b]


def split_contracts(n):
    """Whole contracts (live), rounded on the cumulative 65% / 90% marks so
    earlier targets fill first and T1 never gets 0:
    1 -> 1/0/0, 2 -> 1/1/0, 3 -> 2/1/0, 10 -> 7/2/1, 20 -> 13/5/2."""
    n = int(n)
    if n <= 0:
        return [0, 0, 0]
    half_up = lambda x: int(x + 0.5)
    a = min(n, max(1, half_up(n * TARGET_SPLITS[0])))
    b = max(0, min(n - a, half_up(n * (TARGET_SPLITS[0] + TARGET_SPLITS[1])) - a))
    return [a, b, n - a - b]


def trailing_stop(side, targets_hit, entry, t1, current_stop):
    """Stop after `targets_hit` targets: 1 -> entry (breakeven), 2 -> T1.
    Never loosens the current stop."""
    if targets_hit >= 2:
        new = t1
    elif targets_hit == 1:
        new = entry
    else:
        return current_stop
    if current_stop is None:
        return new
    return max(current_stop, new) if side == "buy" else min(current_stop, new)


def stop_reason(targets_hit, trailed=False):
    """Exit reason when the (trailing) stop is hit after N targets. trailed: the stop is the one the optional
    ATR trailing stop-loss set (trail_rules.py) -> TRAIL_STOP."""
    if trailed and targets_hit >= 1:
        return "TRAIL_STOP"
    return {0: "SL", 1: "BE_STOP"}.get(targets_hit, "T1_STOP")


# ----------------------------------------------------------------------------
# Liquidation of a linear futures position (Delta Exchange India, isolated
# margin). The position's margin is its value at entry / leverage; it is
# liquidated when that margin less the unrealized loss falls to the
# maintenance margin (mm x the position's value at the mark price), and the
# whole margin is gone at the bankruptcy price. Shared by liq_guard (paper
# positions are liquidated at these prices) and the portfolio backtest.
#   long:  liquidation = entry x (1 - 1/L) / (1 - mm),  bankruptcy = entry x (1 - 1/L)
#   short: liquidation = entry x (1 + 1/L) / (1 + mm),  bankruptcy = entry x (1 + 1/L)
# ----------------------------------------------------------------------------
def liquidation_price(side, entry, leverage, mm):
    lev = max(float(leverage), 1.0)
    if side in ("buy", "BUY", "long"):
        return float(entry) * (1 - 1 / lev) / (1 - mm)
    return float(entry) * (1 + 1 / lev) / (1 + mm)


def bankruptcy_price(side, entry, leverage):
    lev = max(float(leverage), 1.0)
    return float(entry) * ((1 - 1 / lev) if side in ("buy", "BUY", "long") else (1 + 1 / lev))


def past_level(side, price, level):
    """True when `price` is at or beyond `level` on the losing side of a position."""
    return price <= level if side in ("buy", "BUY", "long") else price >= level


def margin_verdict(new_margin, fee, balance, used, available, max_margin_pct, leverage):
    """(ok, reason) for opening a position that needs `new_margin` (+ `fee`):
    all margin locked, the new one included, within max_margin_pct of the
    balance (0 = no cap), and the new margin plus the fee within the available
    balance. Shared by liq_guard.margin_check (paper and live) and the
    portfolio backtest."""
    if max_margin_pct > 0 and used + new_margin > max_margin_pct / 100.0 * balance + 1e-9:
        share = (used + new_margin) / balance * 100 if balance > 0 else 0
        return False, (f"margin cap: this trade needs {new_margin:,.2f} USD margin at {leverage}x; with {used:,.2f} "
                       f"already locked that is {share:.0f}% of the {balance:,.2f} USD balance, over the "
                       f"{max_margin_pct:g}% cap")
    if new_margin + fee > available + 1e-9:
        return False, (f"not enough free balance: needs {new_margin + fee:,.2f} USD (margin {new_margin:,.2f} at "
                       f"{leverage}x + fee {fee:,.2f}), {available:,.2f} USD available")
    return True, ""


def option_liq_estimate(short_entry, long_entry, width):
    """(margin, liquidation premium) ESTIMATED for a sold option covered by a
    bought option of the same type `width` away. Delta does not publish how it
    margins a sold option; the estimate takes the spread's maximum loss (the
    width less the net credit) as the sold leg's margin, so the leg would be
    liquidated when its premium has risen by that much. Paper option trades
    (liq_guard) and the option backtests close the trade at close_at of that
    rise: premium >= short_entry + close_at x margin."""
    margin = max(float(width) - (float(short_entry) - float(long_entry)), 0.0)
    return margin, float(short_entry) + margin
