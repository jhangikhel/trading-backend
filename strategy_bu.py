"""Build-up break strategy (4H entries, 1D trend): Bob Volman's build-up break
("Understanding Price Action") with Al Brooks' trend rules ("Trading Price
Action" trilogy: trade with the trend, near the 20 EMA, never into a range).

A build-up is a tight cluster of small candles parked on the 20 EMA while the
trend is still going: the market pauses instead of pulling back, and the break
of the cluster in the trend direction is the entry.

plan() (window of the last 300 closed 4H candles, daily candles for the trend)
finds the build-up the NEXT candle can break:

  trend       the 4H EMA20 rose at least 0.3 ATR over the last 10 candles
              (fell, for a sell build-up)
  cluster     the last 3 to 8 candles (the longest run that fits) span at most
              1 ATR from the highest high to the lowest low
  on the EMA  the cluster's low sits between 0.3 ATR under and 0.6 ATR over the
              EMA20, and the last close is no more than 0.2 ATR under it
              (mirrored for sells)

signal() fires when the next 4H candle trades through the cluster's top (buy)
or bottom (sell) AND closes beyond it, with the daily trend agreeing (daily
EMA20 over EMA50 and the close over EMA50 for a buy; the mirror for a sell).
Entry at that close (strategy_core.market_entry - the same fill the backtest
and the scheduler share) unless the close is more than 0.5 ATR past the break
(chasing) or the stop is more than 2.5 ATR away. Stop 0.05 ATR beyond the
other side of the cluster; targets 1R / 2R / 3R (65% / 25% / 10%, stop to
breakeven after T1 and to T1 after T2 - the app's usual exits). A trade still
open after 72 4H candles (12 days) closes at the market (TIME).

Backtested 2026-12-24 with run_backtest on 3 years of Delta 4H and daily candles
(2024-2025 BTC / ETH / SOL, 2026 all 14 symbols), fees included, 5% risk per
trade: 59 trades, 68% wins, profit factor 1.69, +15.4R, max drawdown 20%;
every year profitable. 12 months: 24 trades, 62.5% wins, PF 1.44, +21%. The
same rules on 1H candles lost money after fees.
"""
import numpy as np
import pandas as pd

ATR_N = 14
SLOPE_N = 10           # EMA20 slope measured over this many candles
SLOPE_MIN = 0.3        # ... at least this many ATRs, in the trade's direction
BOX_MAX_ATR = 1.0      # the whole cluster: highest high - lowest low, in ATRs
BOX_MIN_BARS, BOX_MAX_BARS = 3, 8
NEAR_EMA = (-0.3, 0.6)  # cluster low - EMA20, in ATRs (mirrored for sells)
CLOSE_EMA = 0.2        # last close at most this far on the wrong side of the EMA20
BARRIER_N = 30         # candles before the cluster whose high is the barrier (shown only)
BUF = 0.05             # stop buffer beyond the cluster, in ATRs
CHASE = 0.5            # no entry when the close is further than this past the break (ATRs)
MAX_RISK_ATR = 2.5     # no entry when the stop is further than this (ATRs)
TARGETS_R = (1.0, 2.0, 3.0)
TREND_MIN_BARS = 60    # daily candles needed for the trend
HOLD_HOURS = 72 * 4    # strategy_core.MAX_HOLD_BARS 4H candles: the live time exit (exit_manager)


def _atr(h, l, c, n=ATR_N):
    """Wilder ATR (EWM, alpha 1/n) over the window; the last value."""
    pc = np.r_[c[0], c[:-1]]
    tr = np.maximum(h - l, np.maximum(np.abs(h - pc), np.abs(l - pc)))
    return float(pd.Series(tr).ewm(alpha=1.0 / n, adjust=False).mean().iloc[-1])


def _box_bull(H, L, C, E, a):
    """The bull build-up on (possibly mirrored: -low as high, -high as low)
    arrays, or None. Prices come back in the same (mirrored) space."""
    n = len(C)
    slope = (E[-1] - E[-1 - SLOPE_N]) / a
    if slope < SLOPE_MIN:
        return None
    best = None
    for m in range(BOX_MIN_BARS, BOX_MAX_BARS + 1):      # the longest run of candles that still fits
        top, bot = H[n - m:n].max(), L[n - m:n].min()
        if (top - bot) / a > BOX_MAX_ATR:
            break
        best = (m, float(top), float(bot))
    if best is None:
        return None
    m, top, bot = best
    near = (bot - E[-1]) / a
    if not (NEAR_EMA[0] <= near <= NEAR_EMA[1] and C[-1] >= E[-1] - CLOSE_EMA * a):
        return None
    barrier = float(H[max(0, n - BARRIER_N):n - m].max())
    return {"bars": m, "trigger": top, "stop": bot - BUF * a, "top": top, "bottom": bot,
            "barrier": max(barrier, top), "near_ema": float(near), "slope": float(slope)}


def _trend(w1d):
    """'up' / 'down' / 'flat' from the confirmed daily candles."""
    if w1d is None or len(w1d) < TREND_MIN_BARS:
        return "flat"
    c = float(w1d["close"].iloc[-1])
    e20, e50 = float(w1d["ema20"].iloc[-1]), float(w1d["ema50"].iloc[-1])
    if e20 > e50 and c > e50:
        return "up"
    if e20 < e50 and c < e50:
        return "down"
    return "flat"


class BuildUp:
    name = "buildup"
    label = "Build-up break (4H, Volman / Brooks)"
    run_prefix = "bu_"
    tiers = ("buy", "sell")     # backtest breakdown by side (setup["confluence_tier"])
    timeframe = "4h"            # strategy_core.TIMEFRAMES: 4H entries, 1D trend (scheduler and backtest)
    hold_hours = HOLD_HOURS

    def __init__(self, trend=True, chase=CHASE, max_risk_atr=MAX_RISK_ATR, targets_r=TARGETS_R):
        self.trend = bool(trend)                 # only with the daily trend
        self.chase, self.max_risk_atr = float(chase), float(max_risk_atr)
        self.targets_r = tuple(float(x) for x in targets_r)

    def summary_flags(self):
        return {"buildup_trend": self.trend, "buildup_chase_atr": self.chase,
                "buildup_max_risk_atr": self.max_risk_atr, "buildup_targets_r": list(self.targets_r),
                "buildup_box_max_atr": BOX_MAX_ATR, "buildup_box_bars": [BOX_MIN_BARS, BOX_MAX_BARS],
                "buildup_slope_min_atr": SLOPE_MIN, "buildup_hold_hours": HOLD_HOURS}

    def plan(self, symbol, w4h, w1d=None):
        n = len(w4h)
        if n < 100:
            return None
        H = w4h["high"].to_numpy(float)
        L = w4h["low"].to_numpy(float)
        C = w4h["close"].to_numpy(float)
        E = w4h["ema20"].to_numpy(float)
        a = _atr(H, L, C)
        if not a > 0:
            return None
        t = pd.to_datetime(w4h["datetime"])
        boxes = []
        bull = _box_bull(H, L, C, E, a)
        if bull:
            boxes.append({**bull, "side": "BUY"})
        bear = _box_bull(-L, -H, -C, -E, a)           # the mirror: a sell build-up under a falling EMA
        if bear:
            boxes.append({**bear, "side": "SELL", "trigger": -bear["trigger"], "stop": -bear["stop"],
                          "top": -bear["bottom"], "bottom": -bear["top"], "barrier": -bear["barrier"]})
        for bx in boxes:
            bx["start"] = str(t.iloc[n - bx["bars"]])
        trend = _trend(w1d)
        return {"symbol": symbol, "close": float(C[-1]), "atr": a, "ema20": float(E[-1]), "trend": trend,
                "boxes": boxes, "bias": f"1D {trend}",
                "confluence": f"{len(boxes)} build-up{'' if len(boxes) == 1 else 's'}", "time": str(t.iloc[-1])}

    def signal(self, plan, bar):
        """(setup, rejected): the candle broke a build-up and closed past it."""
        if not plan or not plan["boxes"]:
            return None, False
        h, l, c = (float(bar[k]) for k in ("high", "low", "close"))
        a = plan["atr"]
        rejected = False
        for bx in plan["boxes"]:
            buy = bx["side"] == "BUY"
            trig = bx["trigger"]
            if not ((h > trig) if buy else (l < trig)):
                continue
            if not ((c > trig) if buy else (c < trig)):
                rejected = True                       # broke it but closed back inside
                continue
            if self.trend and plan["trend"] != ("up" if buy else "down"):
                rejected = True
                continue
            sl = bx["stop"]
            risk = (c - sl) if buy else (sl - c)
            if risk <= 0 or risk > self.max_risk_atr * a:
                rejected = True
                continue
            if ((c - trig) if buy else (trig - c)) > self.chase * a:
                rejected = True                       # too far past the break: chasing
                continue
            d = 1 if buy else -1
            r1, r2, r3 = self.targets_r
            return {
                "side": "BUY" if buy else "SELL", "entry_price": c, "sl": sl,
                "t1": c + d * r1 * risk, "t2": c + d * r2 * risk, "t3": c + d * r3 * risk,
                "bias": plan["bias"],
                "confluence": f"Build-up of {bx['bars']} candles {'broken up' if buy else 'broken down'}",
                "confluence_tier": "buy" if buy else "sell", "setup": "buildup", "trigger": trig,
                "box_top": bx["top"], "box_bottom": bx["bottom"], "box_bars": bx["bars"],
                "min_t1_r": r1,                       # T1 at 1R (the app's usual minimum is 1.5R)
            }, False
        return None, rejected
