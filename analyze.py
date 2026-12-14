"""
Price-Action Analysis Engine
=============================
Implements a rule-based "12-year price action trader" style read of the
chart using pure OHLC structure (no lagging indicators driving decisions,
though EMA20/EMA50 are used only to describe the prevailing trend bias).

Logic:
1. Swing detection: fractal method (5-bar: high/low surrounded by 2 lower/
   higher bars on each side).
2. Trend structure: sequence of swing highs/lows -> HH/HL (uptrend),
   LH/LL (downtrend), or sideways (range).
3. Support/Resistance: cluster of recent swing levels + round numbers.
4. Trade plan: pullback-to-structure entries in the direction of the
   dominant trend, plus a breakout/breakdown alternative, each with a
   structure-based stop loss and a measured-move target.
"""
import pandas as pd
import numpy as np
import os
import json
import analysis_store
from trade_rules import MIN_T1_R, enforce_min_reward, extend_target

DATA_DIR = os.path.join(os.path.dirname(__file__), "data")


def load(symbol, res):
    df = pd.read_csv(os.path.join(DATA_DIR, f"{symbol}_{res}.csv"), parse_dates=["datetime"])
    return df


def find_swings(df, left=2, right=2):
    """Fractal swing high/low detection: bar i is a swing high if it holds the
    FIRST maximum of bars [i-left, i+right] (ties go to the earlier bar), and
    likewise for lows. Needs `right` bars after i, so the last `right` bars of
    any series are never swings. Vectorized (same result as the loop)."""
    highs = df["high"].values
    lows = df["low"].values
    n = len(df)
    swing_high = np.zeros(n, dtype=bool)
    swing_low = np.zeros(n, dtype=bool)
    width = left + right + 1
    if n >= width:
        from numpy.lib.stride_tricks import sliding_window_view
        swing_high[left:n - right] = np.argmax(sliding_window_view(highs, width), axis=1) == left
        swing_low[left:n - right] = np.argmin(sliding_window_view(lows, width), axis=1) == left
    df = df.copy()
    df["swing_high"] = swing_high
    df["swing_low"] = swing_low
    return df


def trend_structure(df, lookback_swings=4):
    """Classify recent trend using last N swing highs/lows."""
    sh = df[df["swing_high"]].tail(lookback_swings)
    sl = df[df["swing_low"]].tail(lookback_swings)
    bias = "Sideways / Range"
    if len(sh) >= 2 and len(sl) >= 2:
        hh = sh["high"].is_monotonic_increasing
        hl = sl["low"].is_monotonic_increasing
        lh = sh["high"].is_monotonic_decreasing
        ll = sl["low"].is_monotonic_decreasing
        if hh and hl:
            bias = "Uptrend (HH-HL)"
        elif lh and ll:
            bias = "Downtrend (LH-LL)"
        elif hh and not hl:
            bias = "Uptrend weakening (HH, lower low)"
        elif ll and not lh:
            bias = "Downtrend weakening (LL, higher high)"
    return bias


def key_levels(df, n_levels=3):
    """Cluster recent swing highs/lows into resistance/support levels."""
    sh = df[df["swing_high"]].tail(10)["high"].values
    sl = df[df["swing_low"]].tail(10)["low"].values

    def cluster(vals, tol_pct=0.0015):
        vals = sorted(vals, reverse=True)
        clusters = []
        for v in vals:
            placed = False
            for c in clusters:
                if abs(v - c["level"]) / c["level"] <= tol_pct:
                    c["members"].append(v)
                    c["level"] = float(np.mean(c["members"]))
                    placed = True
                    break
            if not placed:
                clusters.append({"level": float(v), "members": [v]})
        return [c["level"] for c in clusters]

    res_levels = cluster(sh)[:n_levels] if len(sh) else []
    sup_levels = cluster(sl)[:n_levels] if len(sl) else []
    return sorted(sup_levels), sorted(res_levels, reverse=True)


def ema(series, span):
    return series.ewm(span=span, adjust=False).mean()


def last_atr(df, period=14):
    """Average True Range of the last `period` bars (simple mean of TR) - one number."""
    h, l, c = (df[k].to_numpy(float) for k in ("high", "low", "close"))
    if len(c) < 2:
        return 0.0
    prev = np.concatenate([[c[0]], c[:-1]])
    tr = np.maximum(h - l, np.maximum(np.abs(h - prev), np.abs(l - prev)))
    return float(np.mean(tr[-period:]))


def compute_adx(df, period=14):
    """Wilder's ADX (trend strength, 0-100) at the last bar of `df`."""
    h, l, c = (df[k].to_numpy(float) for k in ("high", "low", "close"))
    n = len(c)
    if n < 2 * period + 1:
        return float("nan")
    up = h[1:] - h[:-1]
    down = l[:-1] - l[1:]
    plus_dm = np.where((up > down) & (up > 0), up, 0.0)
    minus_dm = np.where((down > up) & (down > 0), down, 0.0)
    tr = np.maximum(h[1:] - l[1:], np.maximum(np.abs(h[1:] - c[:-1]), np.abs(l[1:] - c[:-1])))

    def wilder(x):
        out = np.empty_like(x)
        out[period - 1] = x[:period].sum()
        for i in range(period, len(x)):
            out[i] = out[i - 1] - out[i - 1] / period + x[i]
        return out[period - 1:]

    atr, pdm, mdm = wilder(tr), wilder(plus_dm), wilder(minus_dm)
    with np.errstate(divide="ignore", invalid="ignore"):
        pdi = 100 * pdm / atr
        mdi = 100 * mdm / atr
        dx = 100 * np.abs(pdi - mdi) / (pdi + mdi)
    dx = np.nan_to_num(dx)
    adx = dx[:period].mean()
    for v in dx[period:]:
        adx = (adx * (period - 1) + v) / period
    return float(adx)


def compute_rsi(series, period=14):
    """Standard Wilder-smoothed RSI. Only depends on data up to and
    including each index - safe to precompute on a trailing window with
    no lookahead, exactly like the EMA columns."""
    delta = series.diff()
    gain = delta.clip(lower=0)
    loss = -delta.clip(upper=0)
    avg_gain = gain.ewm(alpha=1 / period, adjust=False, min_periods=period).mean()
    avg_loss = loss.ewm(alpha=1 / period, adjust=False, min_periods=period).mean()
    rs = avg_gain / avg_loss.replace(0, np.nan)
    rsi = 100 - (100 / (1 + rs))
    return rsi.fillna(50)  # neutral default while warming up / flat loss


def is_bullish_confirmation(open_, high, low, close_):
    """A trigger candle qualifies as confirming a BUY at support if it closes
    bullish (close > open) AND closes in the upper half of its own range -
    i.e. buyers were in control into the close, not just a brief poke above
    the level that then faded. This operationalizes the 'wait for the candle
    close, not just a touch' price-action rule as a hard entry filter."""
    rng = high - low
    if rng <= 0:
        return close_ >= open_
    close_position = (close_ - low) / rng
    return close_ > open_ and close_position >= 0.5


def is_bearish_confirmation(open_, high, low, close_):
    """Mirror of is_bullish_confirmation for a SELL at resistance: candle
    must close bearish AND close in the lower half of its own range."""
    rng = high - low
    if rng <= 0:
        return close_ <= open_
    close_position = (high - close_) / rng
    return close_ < open_ and close_position >= 0.5


def compute_volume_ma(volume_series, period=20, min_periods=10):
    """Rolling average volume computed over the PRIOR `period` bars only
    (shift(1) before the rolling window) - the current bar's own volume is
    never included in its own baseline, so comparing current volume against
    this average is a clean, no-lookahead confirmation check."""
    return volume_series.shift(1).rolling(window=period, min_periods=min_periods).mean()


def is_volume_confirmed(cur_volume, avg_volume, mult=1.0):
    """Classic price-action principle: 'volume precedes price' - a genuine
    breakout, rejection, or continuation move should be accompanied by
    participation (volume) at least in line with (or above) its recent
    average. A trigger candle on below-average volume is a weak-hands move
    and more likely to fail / reverse. Returns True (don't block the trade)
    if there isn't yet enough history to compute a reliable average, since
    the filter should never block early-period trades on a data artifact."""
    if avg_volume is None or pd.isna(avg_volume) or avg_volume <= 0:
        return True
    return cur_volume >= avg_volume * mult


def fit_trendlines(df, lookback_swings=5):
    """
    Fit diagonal trendlines using least-squares regression through recent
    swing lows (potential rising support trendline) and recent swing highs
    (potential falling resistance trendline). This complements the purely
    horizontal support/resistance zones with the diagonal structure a
    discretionary price-action trader would draw by hand.

    Returns dict with slope/intercept (in integer-bar-index units matching
    the full df passed in), the trendline's extrapolated value at the last
    bar, its direction, and df length (n_total) so chart code can realign
    the line onto a shorter plotted window.
    """
    n = len(df)
    sh = df[df["swing_high"]].tail(lookback_swings)
    sl = df[df["swing_low"]].tail(lookback_swings)

    result = {"support_trend": None, "resistance_trend": None, "n_total": n}

    if len(sl) >= 2:
        x = sl.index.values.astype(float)
        y = sl["low"].values.astype(float)
        slope, intercept = np.polyfit(x, y, 1)
        current_val = slope * (n - 1) + intercept
        result["support_trend"] = {
            "slope": float(slope), "intercept": float(intercept),
            "current_value": float(current_val),
            "direction": "rising" if slope > 1e-9 else ("falling" if slope < -1e-9 else "flat"),
        }

    if len(sh) >= 2:
        x = sh.index.values.astype(float)
        y = sh["high"].values.astype(float)
        slope, intercept = np.polyfit(x, y, 1)
        current_val = slope * (n - 1) + intercept
        result["resistance_trend"] = {
            "slope": float(slope), "intercept": float(intercept),
            "current_value": float(current_val),
            "direction": "rising" if slope > 1e-9 else ("falling" if slope < -1e-9 else "flat"),
        }

    return result


def trendline_signal(trendlines, last_close):
    """Translate fitted trendlines + current price into a plain-English
    diagonal-structure read (intact / broken) for the narrative."""
    notes = []
    st = trendlines.get("support_trend")
    rt = trendlines.get("resistance_trend")

    if st and st["direction"] == "rising":
        if last_close > st["current_value"]:
            notes.append(f"Price is holding ABOVE the rising diagonal support trendline "
                         f"(~{st['current_value']:.2f}) - bullish diagonal structure intact.")
        else:
            notes.append(f"Price has broken BELOW the rising diagonal support trendline "
                         f"(~{st['current_value']:.2f}) - a diagonal trendline breakdown warning "
                         f"that bullish structure may be fading.")
    elif st and st["direction"] == "falling":
        if last_close < st["current_value"]:
            notes.append(f"Price is below a falling diagonal support trendline "
                         f"(~{st['current_value']:.2f}), consistent with continued downside structure.")

    if rt and rt["direction"] == "falling":
        if last_close < rt["current_value"]:
            notes.append(f"Price is holding BELOW the falling diagonal resistance trendline "
                         f"(~{rt['current_value']:.2f}) - bearish diagonal structure intact.")
        else:
            notes.append(f"Price has broken ABOVE the falling diagonal resistance trendline "
                         f"(~{rt['current_value']:.2f}) - a diagonal breakout warning that "
                         f"bearish structure may be fading.")
    elif rt and rt["direction"] == "rising":
        if last_close > rt["current_value"]:
            notes.append(f"Price is above a rising diagonal resistance trendline "
                         f"(~{rt['current_value']:.2f}), consistent with continued upside structure.")

    if not notes:
        notes.append("Not enough recent swing points to fit a reliable diagonal trendline on this timeframe.")
    return " ".join(notes)


def analyze_df(df, symbol=None, res=None, compute_trendlines=True):
    """
    Core, reusable analysis step: given an OHLC dataframe that ALREADY has
    `swing_high`, `swing_low`, `ema20`, `ema50` columns computed, derive the
    trend bias, support/resistance zones, nearest levels, and (optionally)
    diagonal trendlines - purely from the data in `df`, with no file I/O.

    This is used both by the live pipeline (`analyze()` below, which loads a
    CSV then calls this) and by the backtest engine (which passes in a
    no-lookahead historical slice at each simulated bar) - guaranteeing both
    paths run the exact same rules.
    """
    bias = trend_structure(df)
    support, resistance = key_levels(df)
    last = df.iloc[-1]
    last_close = float(last["close"])
    ema20 = float(last["ema20"])
    ema50 = float(last["ema50"])
    ema_bias = "Bullish (EMA20 above EMA50, price above EMA20)" if ema20 > ema50 and last_close > ema20 else (
        "Bearish (EMA20 below EMA50, price below EMA20)" if ema20 < ema50 and last_close < ema20 else "Mixed / Transition")

    # Recent swing extremes for stop placement (computed before nearest_sup/res
    # so they can serve as a directionally-safe fallback for both).
    recent_sl = df[df["swing_low"]].tail(3)["low"]
    recent_sh = df[df["swing_high"]].tail(3)["high"]
    structure_low = float(recent_sl.min()) if len(recent_sl) else float(df["low"].tail(20).min())
    structure_high = float(recent_sh.max()) if len(recent_sh) else float(df["high"].tail(20).max())

    # Nearest support below price, nearest resistance above price.
    # IMPORTANT: the clustered swing levels in `support`/`resistance` are built
    # from a fixed recent-swing lookback and can end up entirely on the WRONG
    # side of the current price after a sharp move (e.g. price gaps down through
    # every recently-clustered "support" zone, leaving old support now acting as
    # resistance). The original fallback only guarded against an empty list, not
    # against "no elements on the correct side of price" - that let BUY entries
    # end up ABOVE current price and SELL entries end up BELOW it. We now always
    # fall back to the most recent swing low/high already on the correct side of
    # price (or a small buffer from price if even that isn't available), so
    # nearest_support < last_close < nearest_resistance holds unconditionally.
    sup_below = [s for s in support if s < last_close]
    res_above = [r for r in resistance if r > last_close]
    if sup_below:
        nearest_sup = max(sup_below)
    else:
        nearest_sup = structure_low if structure_low < last_close else last_close * 0.995
    if res_above:
        nearest_res = min(res_above)
    else:
        nearest_res = structure_high if structure_high > last_close else last_close * 1.005

    if compute_trendlines:
        trendlines = fit_trendlines(df)
        trend_note = trendline_signal(trendlines, last_close)
    else:
        trendlines, trend_note = None, None

    result = {
        "symbol": symbol,
        "resolution": res,
        "last_close": last_close,
        "last_time": str(last["datetime"]),
        "trend_bias": bias,
        "ema_bias": ema_bias,
        "support": support,
        "resistance": resistance,
        "nearest_support": nearest_sup,
        "nearest_resistance": nearest_res,
        "structure_low": structure_low,
        "structure_high": structure_high,
        "trendlines": trendlines,
        "trendline_note": trend_note,
    }
    return result


def analyze(symbol, res):
    df = load(symbol, res)
    df = find_swings(df)
    df["ema20"] = ema(df["close"], 20)
    df["ema50"] = ema(df["close"], 50)
    result = analyze_df(df, symbol=symbol, res=res)
    return result, df


def order_targets(entry, risk, measured, structural, direction):
    """Return (t1, t2) with t1 always the nearer target and t2 the further one.
    Filters out any candidate that ends up on the wrong side of entry (a
    defensive guard against bad upstream support/resistance data), and
    guarantees t2 is strictly further than t1 by at least 1R if they'd
    otherwise collide."""
    candidates = [measured, structural]
    if direction == "up":
        valid = sorted(c for c in candidates if c > entry) or [measured]
        t1 = valid[0]
        t2 = valid[1] if len(valid) > 1 else t1 + risk
        if t2 <= t1:
            t2 = t1 + risk
    else:
        valid = sorted((c for c in candidates if c < entry), reverse=True) or [measured]
        t1 = valid[0]
        t2 = valid[1] if len(valid) > 1 else t1 - risk
        if t2 >= t1:
            t2 = t1 - risk
    return t1, t2


# ---------------------------------------------------------------------------
# Four independent, high-accuracy target-projection methods, each computed
# PER TIMEFRAME (4H / 1H / 15M) using that timeframe's own OHLC data. Each
# method is a well-established, standalone price-action/technical technique;
# showing all four side-by-side (plus their average as a "consensus" target)
# lets a trader see where several independent methods agree - agreement
# across methods is itself a confidence signal, exactly like confluence
# across timeframes.
# ---------------------------------------------------------------------------

def compute_atr(df, period=14):
    """Average True Range (Wilder-smoothed) - a volatility-normalized
    distance measure. Only ever looks backward from each row, so it is safe
    to compute on a trailing window with no lookahead."""
    high, low, close = df["high"], df["low"], df["close"]
    prev_close = close.shift(1)
    tr = pd.concat([
        high - low,
        (high - prev_close).abs(),
        (low - prev_close).abs(),
    ], axis=1).max(axis=1)
    return tr.ewm(alpha=1 / period, adjust=False, min_periods=period).mean()


def risk_multiple_target(entry, sl, direction, mult=1.5):
    """Method 1 - Risk-Multiple (R-Multiple) Target.
    The classic reward:risk projection: target = entry +/- mult x (the
    trade's own stop-loss distance). Purely a risk-management construct -
    independent of any chart structure - so it always scales with how tight
    or wide the actual stop is on this timeframe."""
    risk = abs(entry - sl)
    if risk <= 0:
        return None
    return entry + mult * risk if direction == "up" else entry - mult * risk


def last_swing_leg(df):
    """Identify the most recently COMPLETED swing leg (the move from the
    last confirmed swing low to the last confirmed swing high, or vice
    versa) for Fibonacci projection."""
    sh = df[df["swing_high"]]
    sl = df[df["swing_low"]]
    if len(sh) == 0 or len(sl) == 0:
        return None
    last_sh, last_sl = sh.iloc[-1], sl.iloc[-1]
    leg_low, leg_high = float(last_sl["low"]), float(last_sh["high"])
    if leg_high <= leg_low:
        return None
    leg_dir = "up" if last_sh.name > last_sl.name else "down"
    return leg_low, leg_high, leg_dir


def fibonacci_extension_target(df, direction, extension=1.618):
    """Method 2 - Fibonacci Extension Target.
    Classic technical-analysis projection: measures the most recent
    completed swing leg's range and projects a 161.8% extension of that
    range from the leg's origin - a widely used, independent way to
    estimate how far a continuation move can travel."""
    leg = last_swing_leg(df)
    if leg is None:
        return None
    leg_low, leg_high, _ = leg
    leg_range = leg_high - leg_low
    if direction == "up":
        return leg_low + leg_range * extension
    return leg_high - leg_range * extension


def atr_volatility_target(df, entry, direction, mult=2.0):
    """Method 3 - ATR Volatility Target.
    Projects the target as a multiple of the current Average True Range
    from entry - adapts automatically to how volatile this specific
    instrument/timeframe currently is, independent of any support/
    resistance structure."""
    atr_series = compute_atr(df)
    if atr_series.isna().all():
        return None
    last_atr = float(atr_series.iloc[-1])
    if not last_atr or last_atr <= 0 or pd.isna(last_atr):
        return None
    return entry + mult * last_atr if direction == "up" else entry - mult * last_atr


def classical_pivot_levels(df):
    """Classical floor-trader pivots, built from the last FULLY CLOSED bar's
    High/Low/Close (the second-to-last row of the window, since the last
    row is 'now')."""
    if len(df) < 2:
        return None
    prior = df.iloc[-2]
    H, L, C = float(prior["high"]), float(prior["low"]), float(prior["close"])
    pivot = (H + L + C) / 3
    return {
        "pivot": pivot,
        "R1": 2 * pivot - L, "R2": pivot + (H - L),
        "S1": 2 * pivot - H, "S2": pivot - (H - L),
    }


def pivot_point_target(df, entry, direction):
    """Method 4 - Classical Pivot-Point Target.
    Uses the prior bar's High/Low/Close to derive floor-trader pivot
    levels, then picks the nearest resistance pivot (for longs) or support
    pivot (for shorts) beyond the entry - a time-tested intraday target
    method independent of swing structure or volatility."""
    piv = classical_pivot_levels(df)
    if piv is None:
        return None
    if direction == "up":
        candidates = sorted(v for k, v in piv.items() if k in ("R1", "R2") and v > entry)
        return candidates[0] if candidates else piv["R2"]
    candidates = sorted((v for k, v in piv.items() if k in ("S1", "S2") and v < entry), reverse=True)
    return candidates[0] if candidates else piv["S2"]


def compute_target_methods(df, entry, sl, direction):
    """Run all four independent target methods for one entry/direction on
    one timeframe's data, plus their consensus (simple average)."""
    m1 = risk_multiple_target(entry, sl, direction, 1.5)
    m2 = fibonacci_extension_target(df, direction, 1.618)
    m3 = atr_volatility_target(df, entry, direction, 2.0)
    m4 = pivot_point_target(df, entry, direction)
    vals = [v for v in (m1, m2, m3, m4) if v is not None]
    consensus = sum(vals) / len(vals) if vals else None
    return {
        "risk_multiple_1_5R": m1,
        "fibonacci_ext_1618": m2,
        "atr_2x": m3,
        "pivot_classical": m4,
        "consensus_avg": consensus,
    }


def build_trade_plan(h4, h1, m15, stop_buffer=None):
    """
    Strategy applied: "Multi-Timeframe Trend-Aligned Support/Resistance
    Pullback" (MTF-TASR) - a classic top-down price-action approach:
      - 4-Hour chart sets the DOMINANT TREND (the only direction we want
        to trade with full conviction).
      - 1-Hour chart maps the STRUCTURE (swing-based support/resistance
        zones + confirms/denies the 4H trend is still intact).
      - 15-Minute chart times the ENTRY TRIGGER (price tags the 1H zone
        and prints a rejection/continuation candle).
    A trade is flagged HIGH PROBABILITY when 4H and 1H trend agree (full
    alignment); MEDIUM when 4H trends but 1H is ranging (pullback-in-trend);
    and LOW / RANGE-ONLY when 4H itself has no clear trend (trade the range
    edges on 1H/15M only, with reduced size).
    """
    price = m15["last_close"]
    plan = {"symbol": h1["symbol"], "current_price": price,
            "trend_4h": h4["trend_bias"], "ema_4h": h4["ema_bias"],
            "trend_1h": h1["trend_bias"], "ema_1h": h1["ema_bias"],
            "trend_15m": m15["trend_bias"], "ema_15m": m15["ema_bias"],
            "trendline_note_4h": h4["trendline_note"],
            "trendline_note_1h": h1["trendline_note"]}

    bullish_4h = "Uptrend" in h4["trend_bias"] or "Bullish" in h4["ema_bias"]
    bearish_4h = "Downtrend" in h4["trend_bias"] or "Bearish" in h4["ema_bias"]
    bullish_1h = "Uptrend" in h1["trend_bias"] or "Bullish" in h1["ema_bias"]
    bearish_1h = "Downtrend" in h1["trend_bias"] or "Bearish" in h1["ema_bias"]

    if bullish_4h and not bearish_4h:
        dom_trend = "bullish"
    elif bearish_4h and not bullish_4h:
        dom_trend = "bearish"
    else:
        dom_trend = "range"

    if dom_trend == "bullish" and bullish_1h and not bearish_1h:
        bias, confluence = "BUY-ON-DIPS (bullish structure)", "HIGH PROBABILITY - 4H & 1H both bullish (full alignment)"
    elif dom_trend == "bearish" and bearish_1h and not bullish_1h:
        bias, confluence = "SELL-ON-RISE (bearish structure)", "HIGH PROBABILITY - 4H & 1H both bearish (full alignment)"
    elif dom_trend == "bullish":
        bias, confluence = "BUY-ON-DIPS (bullish structure)", "MEDIUM PROBABILITY - 4H bullish, 1H pulling back/ranging"
    elif dom_trend == "bearish":
        bias, confluence = "SELL-ON-RISE (bearish structure)", "MEDIUM PROBABILITY - 4H bearish, 1H pulling back/ranging"
    else:
        bias, confluence = "RANGE / NEUTRAL - trade both sides at extremes", "LOW PROBABILITY / RANGE-ONLY - no clear 4H trend, use reduced size, fade range edges only"

    buy_entry = m15["nearest_support"]
    # Stop: the structure low with a 0.3% minimum gap below the entry - or,
    # with stop_buffer (e.g. 0.5 x ATR), that buffer below the structure/entry.
    buy_sl = (min(m15["structure_low"], buy_entry) - stop_buffer if stop_buffer
              else min(m15["structure_low"], buy_entry * 0.997))
    buy_risk = buy_entry - buy_sl
    measured_buy = buy_entry + buy_risk * 1.5
    structural_buy = h1["nearest_resistance"]
    buy_t1, buy_t2 = order_targets(buy_entry, buy_risk, measured_buy, structural_buy, "up")

    sell_entry = m15["nearest_resistance"]
    sell_sl = (max(m15["structure_high"], sell_entry) + stop_buffer if stop_buffer
               else max(m15["structure_high"], sell_entry * 1.003))
    sell_risk = sell_sl - sell_entry
    measured_sell = sell_entry - sell_risk * 1.5
    structural_sell = h1["nearest_support"]
    sell_t1, sell_t2 = order_targets(sell_entry, sell_risk, measured_sell, structural_sell, "down")

    breakout_entry = h1["nearest_resistance"]
    breakout_sl = m15["nearest_support"]
    breakout_risk = breakout_entry - breakout_sl
    measured_breakout = breakout_entry + breakout_risk * 1.5
    # Structural target = next 4H resistance level above the breakout entry
    # (the next higher-timeframe ceiling); falls back to a 2.5R measured move
    # if no higher 4H level is mapped.
    higher_4h_res = [r for r in h4["resistance"] if r > breakout_entry]
    structural_breakout = min(higher_4h_res) if higher_4h_res else breakout_entry + breakout_risk * 2.5
    breakout_t1, breakout_t2 = order_targets(breakout_entry, breakout_risk, measured_breakout, structural_breakout, "up")

    breakdown_entry = h1["nearest_support"]
    breakdown_sl = m15["nearest_resistance"]
    breakdown_risk = breakdown_sl - breakdown_entry
    measured_breakdown = breakdown_entry - breakdown_risk * 1.5
    # Structural target = next 4H support level below the breakdown entry
    lower_4h_sup = [s for s in h4["support"] if s < breakdown_entry]
    structural_breakdown = max(lower_4h_sup) if lower_4h_sup else breakdown_entry - breakdown_risk * 2.5
    breakdown_t1, breakdown_t2 = order_targets(breakdown_entry, breakdown_risk, measured_breakdown, structural_breakdown, "down")

    # Third target: the next 4H level beyond T2, else one more T1->T2 step.
    def third_target(t1, t2, levels, up):
        beyond = [lv for lv in levels if (lv > t2 if up else lv < t2)]
        if beyond:
            return min(beyond) if up else max(beyond)
        return extend_target(t1, t2)

    buy_t3 = third_target(buy_t1, buy_t2, h4["resistance"], True)
    sell_t3 = third_target(sell_t1, sell_t2, h4["support"], False)
    breakout_t3 = third_target(breakout_t1, breakout_t2, h4["resistance"], True)
    breakdown_t3 = third_target(breakdown_t1, breakdown_t2, h4["support"], False)

    # Minimum reward (trade_rules.py): T1 must be >= 1.5x the stop distance;
    # a closer T1 is moved out (the stop stays), T2/T3 pushed beyond it if needed.
    target_adjustments = {}
    levels = {
        "buy": ["buy", buy_entry, buy_sl, buy_t1, buy_t2, buy_t3],
        "sell": ["sell", sell_entry, sell_sl, sell_t1, sell_t2, sell_t3],
        "breakout": ["buy", breakout_entry, breakout_sl, breakout_t1, breakout_t2, breakout_t3],
        "breakdown": ["sell", breakdown_entry, breakdown_sl, breakdown_t1, breakdown_t2, breakdown_t3],
    }
    for setup, (side, entry_, sl_, t1_, t2_, t3_) in levels.items():
        n1, n2, n3, adjusted = enforce_min_reward(side, entry_, sl_, t1_, t2_, t3_)
        if adjusted:
            target_adjustments[setup] = {"original": [t1_, t2_, t3_], "adjusted": [n1, n2, n3]}
            levels[setup][3:6] = [n1, n2, n3]
    buy_t1, buy_t2, buy_t3 = levels["buy"][3:6]
    sell_t1, sell_t2, sell_t3 = levels["sell"][3:6]
    breakout_t1, breakout_t2, breakout_t3 = levels["breakout"][3:6]
    breakdown_t1, breakdown_t2, breakdown_t3 = levels["breakdown"][3:6]

    plan.update({
        "target_adjustments": target_adjustments,
        "min_t1_r": MIN_T1_R,
        "strategy": "Multi-Timeframe Trend-Aligned Support/Resistance Pullback (MTF-TASR)",
        "bias": bias,
        "confluence": confluence,
        "buy_entry": buy_entry, "buy_sl": buy_sl, "buy_t1": buy_t1, "buy_t2": buy_t2, "buy_t3": buy_t3,
        "sell_entry": sell_entry, "sell_sl": sell_sl, "sell_t1": sell_t1, "sell_t2": sell_t2, "sell_t3": sell_t3,
        "breakout_entry": breakout_entry, "breakout_sl": breakout_sl,
        "breakout_t1": breakout_t1, "breakout_t2": breakout_t2, "breakout_t3": breakout_t3,
        "breakdown_entry": breakdown_entry, "breakdown_sl": breakdown_sl,
        "breakdown_t1": breakdown_t1, "breakdown_t2": breakdown_t2, "breakdown_t3": breakdown_t3,
        "support_4h": h4["support"], "resistance_4h": h4["resistance"],
        "support_1h": h1["support"], "resistance_1h": h1["resistance"],
        "support_15m": m15["support"], "resistance_15m": m15["resistance"],
    })
    return plan


def targets_by_timeframe(h4, df_h4, h1, df_h1, m15, df_m15):
    """Compute the 4 independent target methods (+ consensus) for BOTH the
    BUY and SELL direction, on EACH of the three timeframes - using each
    timeframe's own nearest support/resistance as the entry and its own
    structure_low/structure_high as the stop-loss reference, so the result
    is a true per-timeframe read, not just one blended set of numbers."""
    out = {}
    for label, info, df in [("4h", h4, df_h4), ("1h", h1, df_h1), ("15m", m15, df_m15)]:
        buy_entry = info["nearest_support"]
        buy_sl = min(info["structure_low"], buy_entry * 0.997)
        sell_entry = info["nearest_resistance"]
        sell_sl = max(info["structure_high"], sell_entry * 1.003)
        out[label] = {
            "buy": compute_target_methods(df, buy_entry, buy_sl, "up"),
            "sell": compute_target_methods(df, sell_entry, sell_sl, "down"),
        }
    return out


def run_live_analysis():
    """Analyze all 5 assets across 4H/1H/15M and write data/plans.json.
    Callable entry point (used by both the CLI and the FastAPI service)."""
    ASSETS = ["BTCUSD", "ETHUSD", "SOLUSD", "XAUTUSD", "SLVONUSD", "QQQBUSD", "NVDABUSD", "ANTBUSD", "GOOGLBUSD", "TSLABUSD", "MSFTBUSD", "AAPLBUSD", "AMZNBUSD", "METABUSD"]
    all_plans = {}
    # The trade plan comes from the SAME strategy code the backtest and the
    # live scheduler run (strategy_core / strategy_pa): the plan that applies
    # to the next 1H bar, built from the closed bars only. The per-timeframe
    # analyses below are kept for the chart drawings and context notes.
    import pandas as pd
    import strategy_core
    from strategy_pa import PriceAction
    strategy = PriceAction()
    for symbol in ASSETS:
        h4, df_h4 = analyze(symbol, "4h")
        h1, df_h1 = analyze(symbol, "1h")
        m15, df_m15 = analyze(symbol, "15m")
        raw_1h = pd.read_csv(os.path.join(DATA_DIR, f"{symbol}_1h.csv"), parse_dates=["datetime"])
        raw_4h = pd.read_csv(os.path.join(DATA_DIR, f"{symbol}_4h.csv"), parse_dates=["datetime"])
        plan = strategy_core.live_signal(strategy, symbol, raw_1h, raw_4h)["next_plan"]
        if plan is None:  # not enough closed history yet - fall back to the full-series view
            plan = build_trade_plan(h4, h1, h1)
        plan["current_price"] = m15["last_close"]
        plan["trendline_note_4h"] = h4["trendline_note"]
        plan["trendline_note_1h"] = h1["trendline_note"]
        plan["plan_basis"] = "strategy_core: closed 1H bars (same as backtest and live trading)"
        plan["targets_by_timeframe"] = targets_by_timeframe(h4, df_h4, h1, df_h1, m15, df_m15)
        all_plans[symbol] = {"h4": h4, "h1": h1, "m15": m15, "plan": plan}
        print(f"\n=== {symbol} ===")
        print(json.dumps(plan, indent=2, default=str))
    analysis_store.save_plans(all_plans)
    return all_plans


if __name__ == "__main__":
    run_live_analysis()
