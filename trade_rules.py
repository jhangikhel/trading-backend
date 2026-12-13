"""
Trade rules shared by every place that sets a stop-loss.

Stop-loss cap: the stop-loss may be at most MAX_SL_TO_TARGET times as far
from the entry as the target. A wider stop is moved in to exactly that
distance (never widened, never moved past the entry):

    BUY  @100, target 110 (10 away) -> SL no lower than  80 (20 away); SL 70 -> 80
    SELL @100, target  90 (10 away) -> SL no higher than 120;          SL 135 -> 120

Applied in analyze.build_trade_plan() - so the automated strategy, the
backtest, the Charts levels / Price Triggers prefill and the PDF report all
use capped levels - and in price_triggers.py for user-entered rules (at
creation and again at the actual fill price when the rule fires).
"""

MAX_SL_TO_TARGET = 2.0


def cap_stop_loss(side, entry, stop_loss, target, max_ratio=MAX_SL_TO_TARGET):
    """Returns (stop_loss, adjusted). side: 'buy' or 'sell'.

    Leaves the stop alone when the levels are on the wrong sides (target not
    beyond the entry) - that is reported by the callers' own validation."""
    try:
        entry, stop_loss, target = float(entry), float(stop_loss), float(target)
    except (TypeError, ValueError):
        return stop_loss, False
    if side == "buy":
        reward, risk = target - entry, entry - stop_loss
    else:
        reward, risk = entry - target, stop_loss - entry
    if reward <= 0 or risk <= 0:
        return stop_loss, False
    max_risk = reward * max_ratio
    if risk <= max_risk + 1e-12:
        return stop_loss, False
    capped = entry - max_risk if side == "buy" else entry + max_risk
    return capped, True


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


def stop_reason(targets_hit):
    """Exit reason when the (trailing) stop is hit after N targets."""
    return {0: "SL", 1: "BE_STOP"}.get(targets_hit, "T1_STOP")
