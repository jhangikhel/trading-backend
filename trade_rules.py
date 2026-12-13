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
