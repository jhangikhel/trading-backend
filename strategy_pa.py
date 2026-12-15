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
import pandas as pd

from analyze import (
    analyze_df, build_trade_plan, compute_adx, ema, is_bearish_confirmation, is_bullish_confirmation,
    is_volume_confirmed, last_atr,
)

RSI_NEUTRAL = 50.0
VOLUME_MULT = 1.0
USE_PRICE_ACTION_FILTERS = True
USE_VOLUME_FILTER = True

# Optional indicator changes (chosen by backtest - research/pa_indicators.py):
#   adx       trend-following setups (BUY-ON-DIPS / SELL-ON-RISE) only when the
#             4H ADX(14) is above ADX_MIN (skip weak, choppy trends)
#   ema200    trend read from EMA50/EMA200 instead of EMA20/EMA50 (both TFs)
#   atr_stop  stop = structure low/high -/+ ATR_STOP_MULT x 1H ATR(14)
#             instead of the fixed 0.3% minimum gap
#   session   no entries on signals whose 1H bar opens 07:00-12:59 UTC (12:30-18:30
#             IST) - the worst window in both research periods (research/pa_winrate.py)
#   profit_lock  once a trade has been LOCK_TRIGGER_R in profit (before T1), the
#             stop moves to entry + LOCK_R (initial risk units): reversals end as
#             small wins instead of full losses. T1 >= 1.5R is unchanged.
#   vol_regime  enter only when the 1H ATR(14)/close percentile of the last 200
#             hours is <= the configured maximum (calm market) - see atr_percentile
OPTIONS = ("adx", "ema200", "atr_stop", "session", "profit_lock", "vol_regime")
# Chosen by research/pa_indicators.py: adx kept the profit factor (6.52 vs
# 6.51) while cutting the max drawdown 22.6% -> 14.3% when tuning, and raised
# the PF 7.46 -> 9.60 on the unseen month. ema200 and atr_stop were worse.
# session + profit_lock (user choice 2026-12-15, paper trading first): on Jan-Oct
# 2026 (live-style fills, fees) win 41.7% -> 56.7%, PF 0.86 -> 1.17; Nov-Dec
# (13 trades) 61.5% win, PF 2.07. "session" was briefly removed and then
# restored on user request (2026-12-15). Engine backtest Jan-Oct 2026:
# adx + session + profit_lock 55.4% win, PF 1.10, +5.5R vs without session
# 51.4% win, PF 0.89, -8.9R.
DEFAULT_OPTIONS = ("adx", "session", "profit_lock")
SESSION_SKIP_UTC = (7, 13)     # [start, end) hour of the signal bar's open
LOCK_TRIGGER_R = 1.0
LOCK_R = 0.3
ADX_MIN = 20.0
ATR_STOP_MULT = 0.5


def _slow_emas(w):
    """Same window with the trend EMAs swapped to 50/200 (analyze_df reads the
    ema20/ema50 columns as its fast/slow pair)."""
    w = w.copy()
    w["ema20"] = ema(w["close"], 50)
    w["ema50"] = ema(w["close"], 200)
    return w


def confluence_tier(confluence_str):
    if "HIGH" in confluence_str:
        return "HIGH"
    if "MEDIUM" in confluence_str:
        return "MEDIUM"
    if "LOW" in confluence_str:
        return "LOW/RANGE"
    return "OTHER"


def ist_to_utc_hour(hhmm):
    """'12:30' (IST, a 1H bar open) -> 7 (UTC hour of that bar)."""
    h, m = (int(x) for x in str(hhmm).split(":"))
    return ((h * 60 + m - 330) // 60) % 24


def configured_entry_window():
    """(enabled, (start_utc_hour, end_utc_hour)) from the Risk config (header
    "Entry window" button); the research defaults if the DB can't be read."""
    try:
        import risk_manager as rm
        cfg = rm.get_config()
        enabled = bool(cfg.get("pa_entry_window_enabled", True))
        window = (ist_to_utc_hour(cfg.get("pa_entry_window_start_ist", "12:30")),
                  ist_to_utc_hour(cfg.get("pa_entry_window_end_ist", "18:30")))
        return enabled, window
    except Exception:
        return True, SESSION_SKIP_UTC


VOL_LOOKBACK = 200
VOL_ATR = 14


def atr_percentile(w1h, period=VOL_ATR, lookback=VOL_LOOKBACK):
    """Where the latest 1H ATR(period)/close sits among the last `lookback`
    hours (0..1, pandas rank pct). None with fewer than 50 hours. Computed from
    the plan window, so the backtest and live trading get the same number."""
    h, l, c = (w1h[k].astype(float) for k in ("high", "low", "close"))
    pc = c.shift()
    tr = pd.concat([h - l, (h - pc).abs(), (l - pc).abs()], axis=1).max(axis=1)
    ratio = (tr.ewm(alpha=1 / period, adjust=False).mean() / c).tail(lookback).dropna()
    if len(ratio) < 50:
        return None
    return float(ratio.rank(pct=True).iloc[-1])


def configured_vol_regime():
    """(enabled, pa_max, smc_min) from the Risk config (header "Volatility" button)."""
    try:
        import risk_manager as rm
        cfg = rm.get_config()
        return (bool(cfg.get("vol_regime_enabled", False)), float(cfg.get("pa_vol_max_pct", 0.40)),
                float(cfg.get("smc_vol_min_pct", 0.55)))
    except Exception:
        return False, 0.40, 0.55


def in_window(hour, window):
    """hour inside [start, end) - wraps past midnight when start > end."""
    start, end = window
    if start == end:
        return False
    return start <= hour < end if start < end else (hour >= start or hour < end)


class PriceAction:
    name = "price_action"
    label = "Price Action (MTF-TASR)"
    run_prefix = ""
    tiers = ("HIGH", "MEDIUM", "LOW/RANGE")

    def __init__(self, use_filters=USE_PRICE_ACTION_FILTERS, use_volume_filter=USE_VOLUME_FILTER, options=None,
                 session_utc=None, vol_max=None):
        """options=None: DEFAULT_OPTIONS with the entry window ("session") as
        configured (Risk config / header button) - used by the scheduler and the
        app's backtests, so both apply the same window. Explicit options (research)
        use session_utc or the default 07:00-13:00 UTC window."""
        self.use_filters = use_filters
        self.use_volume_filter = use_volume_filter
        if options is None:
            enabled, window = configured_entry_window()
            options = [o for o in DEFAULT_OPTIONS if o != "session" or enabled]
            session_utc = session_utc or window
            vol_on, pa_max, _ = configured_vol_regime()
            if vol_on:
                options.append("vol_regime")
                vol_max = pa_max if vol_max is None else vol_max
        self.options = frozenset(options)
        self.session_utc = tuple(session_utc or SESSION_SKIP_UTC)
        self.vol_max = float(0.40 if vol_max is None else vol_max)
        unknown = self.options - set(OPTIONS)
        if unknown:
            raise ValueError(f"unknown price-action options: {sorted(unknown)}")
        if self.options:
            self.label = f"{PriceAction.label} + {', '.join(o for o in OPTIONS if o in self.options)}"
        self._h4_src, self._h4, self._adx = None, None, None  # the 4H window only changes every 4th bar

    def summary_flags(self):
        return {"price_action_filters_applied": self.use_filters, "volume_filter_applied": self.use_volume_filter,
                "price_action_options": [o for o in OPTIONS if o in self.options],
                "price_action_entry_window_utc": list(self.session_utc)}

    def plan(self, symbol, w1h, w4h):
        slow = "ema200" in self.options
        h1 = analyze_df(_slow_emas(w1h) if slow else w1h, symbol=symbol, res="1h", compute_trendlines=False)
        if self._h4_src is not w4h:
            self._h4_src = w4h
            self._h4 = analyze_df(_slow_emas(w4h) if slow else w4h, symbol=symbol, res="4h", compute_trendlines=False)
            self._adx = compute_adx(w4h) if "adx" in self.options else None
        buffer = ATR_STOP_MULT * last_atr(w1h) if "atr_stop" in self.options else None
        plan = build_trade_plan(self._h4, h1, h1, stop_buffer=buffer)
        if "adx" in self.options:
            plan["adx_4h"] = self._adx
            plan["adx_ok"] = bool(self._adx == self._adx and self._adx > ADX_MIN)  # NaN (short history) -> not ok
        if "vol_regime" in self.options:
            plan["vol_pct"] = atr_percentile(w1h)
        return plan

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
        if "session" in self.options:
            hour = pd.Timestamp(bar["datetime"]).hour
            if in_window(hour, self.session_utc):
                return None, True  # no entries in the configured window (default 07:00-13:00 UTC)
        if "vol_regime" in self.options:
            v = plan.get("vol_pct")
            if v is None or v > self.vol_max:
                return None, True  # market too volatile for Price Action (vol_regime)
        trend_setup = "BUY-ON-DIPS" in bias or "SELL-ON-RISE" in bias
        if "adx" in self.options and trend_setup and not plan.get("adx_ok"):
            return None, True  # trend too weak (4H ADX) - skip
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
            **({"profit_lock": {"trigger_r": LOCK_TRIGGER_R, "lock_r": LOCK_R}} if "profit_lock" in self.options else {}),
        }, False
