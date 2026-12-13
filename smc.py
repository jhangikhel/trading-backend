"""
Smart Money Concepts strategy: order blocks + fair value gaps
==============================================================
Trades the FIRST retest of a fresh order block (OB) or fair value gap (FVG)
in the direction of the 4H trend. Runs through strategy_core, so the
backtest and live/paper trading use exactly the same rules.

Direction (4H): bullish -> longs only, bearish -> shorts only, no clear
trend -> no trade (same 4H trend read as the price-action strategy).

Zones (1H, last ZONE_LOOKBACK bars of the window):
  Bullish OB   the last down-close candle before an impulsive up move that
               closes above the highest high of the 10 bars before it
               (break of structure) and travels >= 1 ATR. Zone = that candle's
               low..high.
  Bullish FVG  three-candle gap: low[k] > high[k-2] by >= 0.2 ATR.
               Zone = high[k-2]..low[k].
  (Bearish zones are the mirror image.)
  Fresh = price has not traded back into the zone since it formed. The
  nearest fresh zone within 3 ATR of the price is the setup.

Levels (long; short is mirrored):
  entry  zone top (proximal edge)        SL  zone bottom - 0.1 ATR
  T1     first 1H swing high >= 1R above the entry, else entry + 2R
  T2     next 1H swing high or 4H resistance beyond T1, else T1 + (T1 - entry)
  T3     next 4H level beyond T2, else T2 + (T2 - T1)
  then the minimum reward rule (T1 >= 1.5x the stop distance - T1 moved out
  if closer, T2/T3 pushed beyond it) and the 65/25/10 exits
  with a trailing stop (trade_rules.py / exit_manager.py).

Signal (next closed 1H bar): price trades into the zone (touches the entry)
and the bar does not break the stop (the zone holds).
"""
import numpy as np

from analyze import analyze_df
from trade_rules import enforce_min_reward, extend_target, validate_targets

ZONE_LOOKBACK = 120     # 1H bars searched for zones
STRUCTURE_BARS = 10     # bars whose high/low the impulse must break
IMPULSE_ATR = 1.0       # minimum impulse size (ATR multiples)
FVG_MIN_ATR = 0.2       # minimum gap size
MAX_DISTANCE_ATR = 3.0  # zones further than this from the price are ignored
SL_BUFFER_ATR = 0.1


def _atr(df, period=14):
    h, l, c = df["high"].to_numpy(float), df["low"].to_numpy(float), df["close"].to_numpy(float)
    prev = np.concatenate([[c[0]], c[:-1]])
    tr = np.maximum(h - l, np.maximum(np.abs(h - prev), np.abs(l - prev)))
    return float(np.mean(tr[-period:])) if len(tr) else 0.0


def find_zones(df, atr):
    """Fresh order blocks and FVGs in the window: list of dicts
    {kind: OB/FVG, side: bull/bear, top, bottom, formed_at (bar index)}."""
    o, h, l, c = (df[k].to_numpy(float) for k in ("open", "high", "low", "close"))
    n = len(df)
    start = max(STRUCTURE_BARS + 2, n - ZONE_LOOKBACK)
    zones = []
    for j in range(start, n - 1):
        # Order blocks: candle j against the move that follows within 3 bars.
        for k in range(j + 1, min(j + 4, n)):
            prior_high = h[j - STRUCTURE_BARS:j + 1].max()
            prior_low = l[j - STRUCTURE_BARS:j + 1].min()
            if c[j] < o[j] and c[k] > prior_high and c[k] - o[j + 1] >= IMPULSE_ATR * atr:
                zones.append({"kind": "OB", "side": "bull", "top": h[j], "bottom": l[j], "formed_at": k})
                break
            if c[j] > o[j] and c[k] < prior_low and o[j + 1] - c[k] >= IMPULSE_ATR * atr:
                zones.append({"kind": "OB", "side": "bear", "top": h[j], "bottom": l[j], "formed_at": k})
                break
    for k in range(start, n):
        if l[k] - h[k - 2] >= FVG_MIN_ATR * atr:
            zones.append({"kind": "FVG", "side": "bull", "top": l[k], "bottom": h[k - 2], "formed_at": k})
        if l[k - 2] - h[k] >= FVG_MIN_ATR * atr:
            zones.append({"kind": "FVG", "side": "bear", "top": l[k - 2], "bottom": h[k], "formed_at": k})
    fresh = []
    for z in zones:
        after = slice(z["formed_at"] + 1, n)
        if z["side"] == "bull":
            touched = (l[after] <= z["top"]).any()
        else:
            touched = (h[after] >= z["bottom"]).any()
        if not touched and z["top"] > z["bottom"]:
            fresh.append(z)
    return fresh


def _trend(h4):
    bull = "Uptrend" in h4["trend_bias"] or "Bullish" in h4["ema_bias"]
    bear = "Downtrend" in h4["trend_bias"] or "Bearish" in h4["ema_bias"]
    if bull and not bear:
        return "bull"
    if bear and not bull:
        return "bear"
    return None


def _levels(side, entry, sl, swings, h4):
    """T1/T2/T3 from 1H swing liquidity and 4H levels (see module docstring)."""
    risk = abs(entry - sl)
    up = side == "buy"
    beyond = (lambda x, ref: x > ref) if up else (lambda x, ref: x < ref)
    nearest = min if up else max
    s1 = [x for x in swings if beyond(x, entry) and abs(x - entry) >= risk]
    t1 = nearest(s1) if s1 else (entry + 2 * risk if up else entry - 2 * risk)
    h4_levels = h4["resistance"] if up else h4["support"]
    c2 = [x for x in list(swings) + list(h4_levels) if beyond(x, t1) and abs(x - t1) >= 0.5 * risk]
    t2 = nearest(c2) if c2 else t1 + (t1 - entry)
    c3 = [x for x in h4_levels if beyond(x, t2)]
    t3 = nearest(c3) if c3 else extend_target(t1, t2)
    return float(t1), float(t2), float(t3)


class SMC:
    name = "smc"
    label = "Smart Money Concepts (OB + FVG)"
    run_prefix = "smc_"
    tiers = ("OB", "FVG")

    def __init__(self):
        self._h4_src, self._h4 = None, None

    def summary_flags(self):
        return {"zone_lookback_bars": ZONE_LOOKBACK, "impulse_atr": IMPULSE_ATR, "fvg_min_atr": FVG_MIN_ATR}

    def plan(self, symbol, w1h, w4h):
        if self._h4_src is not w4h:
            self._h4_src, self._h4 = w4h, analyze_df(w4h, symbol=symbol, res="4h", compute_trendlines=False)
        h4 = self._h4
        trend = _trend(h4)
        price = float(w1h["close"].iloc[-1])
        atr = _atr(w1h)
        zones = find_zones(w1h, atr) if atr > 0 else []
        plan = {"symbol": symbol, "current_price": price, "atr": atr, "trend_4h": trend or "range",
                "trend_bias_4h": h4["trend_bias"], "zones": [
                    {k: (float(v) if isinstance(v, (np.floating, float)) else v) for k, v in z.items() if k != "formed_at"}
                    for z in zones], "buy": None, "sell": None}
        plan["bias"] = {"bull": "SMC BULLISH (4H) - buy fresh demand zones",
                        "bear": "SMC BEARISH (4H) - sell fresh supply zones"}.get(trend, "SMC NO TREND - no trades")
        if trend is None:
            plan["confluence"] = "No 4H trend"
            return plan
        side = "buy" if trend == "bull" else "sell"
        cands = [z for z in zones if z["side"] == trend
                 and ((z["top"] < price) if side == "buy" else (z["bottom"] > price))
                 and abs(price - (z["top"] if side == "buy" else z["bottom"])) <= MAX_DISTANCE_ATR * atr]
        if not cands:
            plan["confluence"] = "No fresh zone near price"
            return plan
        z = max(cands, key=lambda z: z["top"]) if side == "buy" else min(cands, key=lambda z: z["bottom"])
        if side == "buy":
            entry, sl = float(z["top"]), float(z["bottom"]) - SL_BUFFER_ATR * atr
            swings = w1h.loc[w1h["swing_high"], "high"].to_numpy(float)
        else:
            entry, sl = float(z["bottom"]), float(z["top"]) + SL_BUFFER_ATR * atr
            swings = w1h.loc[w1h["swing_low"], "low"].to_numpy(float)
        t1, t2, t3 = _levels(side, entry, sl, swings, h4)
        t1, t2, t3, adjusted = enforce_min_reward(side, entry, sl, t1, t2, t3)
        if validate_targets(side, entry, t1, t2, t3):
            plan["confluence"] = "Targets out of order - skipped"
            return plan
        plan[side] = {"entry": entry, "sl": sl, "t1": t1, "t2": t2, "t3": t3, "zone_kind": z["kind"],
                      "zone_top": float(z["top"]), "zone_bottom": float(z["bottom"]), "targets_adjusted": adjusted}
        plan["confluence"] = f"Fresh {z['kind']} {z['bottom']:.6g}-{z['top']:.6g}"
        return plan

    def signal(self, plan, bar):
        for key, side in (("buy", "BUY"), ("sell", "SELL")):
            s = plan.get(key)
            if not s:
                continue
            low, high = float(bar["low"]), float(bar["high"])
            touched = low <= s["entry"] if key == "buy" else high >= s["entry"]
            holds = low > s["sl"] if key == "buy" else high < s["sl"]
            if touched and holds:
                return {"side": side, "entry_price": s["entry"], "sl": s["sl"], "t1": s["t1"], "t2": s["t2"],
                        "t3": s["t3"], "bias": plan["bias"], "confluence": plan["confluence"],
                        "confluence_tier": s["zone_kind"], "setup": key}, False
            if touched:
                return None, True  # the zone was broken through - no trade
        return None, False
