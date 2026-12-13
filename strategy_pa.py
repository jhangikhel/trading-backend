"""
Price-action strategy (MTF-TASR) - the rules the backtest has always used,
now shared with live/paper trading, the Charts levels and the PDF report
(strategy_core.py runs it the same way everywhere).

Plan (as of a closed 1H bar): 4H trend + 1H structure -> analyze.build_trade_plan
with the 1H analysis doubling as the entry timeframe; BUY-ON-DIPS -> buy
setup, SELL-ON-RISE -> sell setup, RANGE -> both. Levels include T1/T2/T3
with T1 at least 1.5x the stop distance (analyze.py / trade_rules.py).

Signal (on the next closed 1H bar): the bar trades through the entry level
AND closes as a confirmation candle (bullish for buys / bearish for sells)
with RSI on the right side of 50 and volume at least its 20-bar average.
"""
from analyze import (
    analyze_df, build_trade_plan, is_bearish_confirmation, is_bullish_confirmation, is_volume_confirmed,
)

RSI_NEUTRAL = 50.0
VOLUME_MULT = 1.0
USE_PRICE_ACTION_FILTERS = True
USE_VOLUME_FILTER = True


def confluence_tier(confluence_str):
    if "HIGH" in confluence_str:
        return "HIGH"
    if "MEDIUM" in confluence_str:
        return "MEDIUM"
    if "LOW" in confluence_str:
        return "LOW/RANGE"
    return "OTHER"


class PriceAction:
    name = "price_action"
    label = "Price Action (MTF-TASR)"
    run_prefix = ""
    tiers = ("HIGH", "MEDIUM", "LOW/RANGE")

    def __init__(self, use_filters=USE_PRICE_ACTION_FILTERS, use_volume_filter=USE_VOLUME_FILTER):
        self.use_filters = use_filters
        self.use_volume_filter = use_volume_filter
        self._h4_src, self._h4 = None, None  # the 4H window only changes every 4th bar

    def summary_flags(self):
        return {"price_action_filters_applied": self.use_filters, "volume_filter_applied": self.use_volume_filter}

    def plan(self, symbol, w1h, w4h):
        h1 = analyze_df(w1h, symbol=symbol, res="1h", compute_trendlines=False)
        if self._h4_src is not w4h:
            self._h4_src, self._h4 = w4h, analyze_df(w4h, symbol=symbol, res="4h", compute_trendlines=False)
        return build_trade_plan(self._h4, h1, h1)

    def signal(self, plan, bar):
        """(setup, rejected): setup has side BUY/SELL, entry_price, sl, t1-t3."""
        o, h, l, c = float(bar["open"]), float(bar["high"]), float(bar["low"]), float(bar["close"])
        bias = plan["bias"]
        take_buy = "BUY-ON-DIPS" in bias or "RANGE" in bias
        take_sell = "SELL-ON-RISE" in bias or "RANGE" in bias
        if take_buy and l <= plan["buy_entry"] <= h:
            side, key = "BUY", "buy"
        elif take_sell and l <= plan["sell_entry"] <= h:
            side, key = "SELL", "sell"
        else:
            return None, False
        if self.use_filters:
            rsi = float(bar["rsi14"])
            if side == "BUY":
                ok = is_bullish_confirmation(o, h, l, c) and rsi <= RSI_NEUTRAL
            else:
                ok = is_bearish_confirmation(o, h, l, c) and rsi >= RSI_NEUTRAL
            if ok and self.use_volume_filter:
                ok = is_volume_confirmed(float(bar["volume"]), bar["vol_ma"], VOLUME_MULT)
            if not ok:
                return None, True
        return {
            "side": side, "entry_price": plan[f"{key}_entry"], "sl": plan[f"{key}_sl"],
            "t1": plan[f"{key}_t1"], "t2": plan[f"{key}_t2"], "t3": plan[f"{key}_t3"],
            "bias": bias, "confluence": plan["confluence"], "confluence_tier": confluence_tier(plan["confluence"]),
            "setup": key,
        }, False
