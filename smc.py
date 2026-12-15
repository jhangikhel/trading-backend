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
import pandas as pd

from analyze import analyze_df
from trade_rules import enforce_min_reward, extend_target, validate_targets

ZONE_LOOKBACK = 120     # 1H bars searched for zones
STRUCTURE_BARS = 10     # bars whose high/low the impulse must break
IMPULSE_ATR = 1.0       # minimum impulse size (ATR multiples)
FVG_MIN_ATR = 0.2       # minimum gap size
MAX_DISTANCE_ATR = 3.0  # zones further than this from the price are ignored
SL_BUFFER_ATR = 0.1
SWEEP_RECENT = 3        # bars before the zone's origin that may do the sweep
SWEEP_LOOKBACK = 25     # ...of the swing low/high formed in the bars before that

# Optional confirmations (each can be switched on; chosen by backtest - see
# research/smc_filters.py and DEFAULT_FILTERS):
#   rejection  the touching bar closes back out of the zone as a rejection
#              (bullish close / long lower wick for buys; mirrored for sells)
#   pd         premium/discount: buys only below the middle of the latest 1H
#              swing range (discount), sells only above it (premium)
#   rsi_ema    RSI14 on the pullback side of 50 and the close on the trend
#              side of the 1H EMA50
#   sweep      the zone formed right after price took out a prior swing low
#              (buys) / high (sells) - a liquidity sweep
#   volume     the impulse that created the zone had >= average volume
#   ltf        after the 1H tap, a 15m candle in the same hour closes beyond
#              the last 15m swing (market-structure shift); entry at that 15m
#              close, stop just beyond the 15m low/high since the tap
#   htf        the 1H zone overlaps a 4H order block / FVG on the same side, or
#              sits at a 4H support (buys) / resistance (sells) level
#   cooldown   after COOLDOWN_LOSSES stop-outs in a row on a symbol, no new
#              SMC entries there for COOLDOWN_HOURS (strategy_core)
#   adx        the 4H trend is strong enough: 4H ADX(14) >= ADX_MIN
#   ema200     the 1H close is on the trend side of the 1H EMA200
#   mid        enter at the zone's 50% level (mean threshold), not its edge
#   recent     only zones formed in the last RECENT_BARS 1H bars
#   narrow     skip zones wider than NARROW_ATR x ATR (very wide stops)
#   displacement  the move that created the zone is >= DISPLACEMENT_ATR x ATR
#   natural_rr the 1H/4H structure target T1 is already >= 1.5R (T1 not pushed
#              out by the minimum-reward rule)
#   session    the tap happens 07:00-20:00 UTC (London + New York)
#   skip_window       no entries on signals whose 1H bar opens 07:00-13:00 UTC
#                     (12:30-18:30 IST) - SMC's worst window in both research periods
#   strong_rejection  the tapping bar must CLOSE at least STRONG_REJECTION_ATR x ATR
#                     beyond the zone edge (a weak close back out of the zone lost most)
#   skip_btc          no SMC trades on SKIP_SYMBOLS (BTC lost in both periods)
#   vol_regime        enter only when the 1H ATR(14)/close percentile of the last 200
#                     hours is >= the configured minimum (lively market)
FILTERS = ("rejection", "pd", "rsi_ema", "sweep", "volume", "ltf", "htf", "cooldown",
           "skip_window", "strong_rejection", "skip_btc", "vol_regime",
           "adx", "ema200", "mid", "recent", "narrow", "displacement", "natural_rr", "session")
ADX_MIN = 20
RECENT_BARS = 48
NARROW_ATR = 1.5
DISPLACEMENT_ATR = 1.5
SESSION_HOURS_UTC = (7, 20)
COOLDOWN_LOSSES = 2
COOLDOWN_HOURS = 12
LTF_STRUCTURE_BARS = 3   # 15m candles (incl. the tap) whose high/low must be broken
HTF_LEVEL_ATR = 0.25     # 4H level counts if within this x 1H ATR of the zone
# Chosen by research/smc_filters.py (tune 2026-07-17..11-13, verify 11-14..12-13):
# rejection + htf raised the profit factor 1.42 -> 2.67 and cut the max
# drawdown 53% -> 21% when tuning, and held up on the unseen month
# (PF 1.11 -> 1.82, DD 62% -> 19%). ltf, cooldown, pd, rsi_ema, sweep, volume
# didn't help and stay off.
# skip_window + strong_rejection + skip_btc added 2026-12-15 (user choice, paper
# first): research/pa_winrate.py with WINRATE_STRATEGY=smc, live-style fills +
# fees, 5 symbols - Jan-Oct win 42.8% -> 50.5%, PF 0.85 -> 1.19, -28.3R -> +9.2R,
# max DD 41.9R -> 6.6R; Nov-Dec (10 trades) 50% win, PF 1.11.
DEFAULT_FILTERS = ("rejection", "htf", "skip_window", "strong_rejection", "skip_btc")
SKIP_WINDOW_UTC = (7, 13)         # [start, end) hour of the signal bar's open
STRONG_REJECTION_ATR = 0.5
SKIP_SYMBOLS = ("BTCUSD",)


def _atr(df, period=14):
    h, l, c = df["high"].to_numpy(float), df["low"].to_numpy(float), df["close"].to_numpy(float)
    prev = np.concatenate([[c[0]], c[:-1]])
    tr = np.maximum(h - l, np.maximum(np.abs(h - prev), np.abs(l - prev)))
    return float(np.mean(tr[-period:])) if len(tr) else 0.0


def find_zones(df, atr, fresh_only=True):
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
                zones.append({"kind": "OB", "side": "bull", "top": h[j], "bottom": l[j], "formed_at": k, "origin": j,
                              "impulse": float(c[k] - o[j + 1])})
                break
            if c[j] > o[j] and c[k] < prior_low and o[j + 1] - c[k] >= IMPULSE_ATR * atr:
                zones.append({"kind": "OB", "side": "bear", "top": h[j], "bottom": l[j], "formed_at": k, "origin": j,
                              "impulse": float(o[j + 1] - c[k])})
                break
    for k in range(start, n):
        if l[k] - h[k - 2] >= FVG_MIN_ATR * atr:
            zones.append({"kind": "FVG", "side": "bull", "top": l[k], "bottom": h[k - 2], "formed_at": k, "origin": k - 2,
                          "impulse": float(abs(c[k - 1] - o[k - 1]))})
        if l[k - 2] - h[k] >= FVG_MIN_ATR * atr:
            zones.append({"kind": "FVG", "side": "bear", "top": l[k - 2], "bottom": h[k], "formed_at": k, "origin": k - 2,
                          "impulse": float(abs(c[k - 1] - o[k - 1]))})
    fresh = []
    for z in zones:
        after = slice(z["formed_at"] + 1, n)
        if z["side"] == "bull":
            touched = (l[after] <= z["top"]).any()
        else:
            touched = (h[after] >= z["bottom"]).any()
        if (not touched or not fresh_only) and z["top"] > z["bottom"]:
            fresh.append(z)
    # Extra facts for the optional filters (see FILTERS).
    vol = df["volume"].to_numpy(float) if "volume" in df else None
    vol_ma = df["vol_ma"].to_numpy(float) if "vol_ma" in df else None
    for z in fresh:
        org, k = z["origin"], z["formed_at"]
        z["age"] = n - 1 - k
        if vol is not None and vol_ma is not None:
            impulse = vol[org + 1:k + 1].max() if k > org else vol[k]
            base = vol_ma[k]
            z["volume_ok"] = bool(base != base or impulse >= base)  # NaN baseline -> don't block
        else:
            z["volume_ok"] = True
        recent = slice(max(0, org - SWEEP_RECENT), k + 1)
        before = slice(max(0, org - SWEEP_LOOKBACK), max(0, org - SWEEP_RECENT))
        if before.stop > before.start:
            if z["side"] == "bull":
                z["sweep"] = bool(l[recent].min() < l[before].min())
            else:
                z["sweep"] = bool(h[recent].max() > h[before].max())
        else:
            z["sweep"] = False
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

    def __init__(self, filters=None, window_utc=None, vol_min=None):
        """filters=None: DEFAULT_FILTERS with skip_window following the header
        "Entry window" setting (shared with Price Action: on/off and hours) -
        scheduler and app backtests. Explicit filters (research) use window_utc
        or the fixed SKIP_WINDOW_UTC."""
        self._h4_src, self._h4 = None, None
        if filters is None:
            from strategy_pa import configured_entry_window  # lazy: avoids an import cycle
            enabled, window = configured_entry_window()
            filters = [f for f in DEFAULT_FILTERS if f != "skip_window" or enabled]
            window_utc = window_utc or window
            from strategy_pa import configured_vol_regime
            vol_on, _, smc_min = configured_vol_regime()
            if vol_on:
                filters.append("vol_regime")
                vol_min = smc_min if vol_min is None else vol_min
        self.filters = frozenset(filters)
        self.window_utc = tuple(window_utc or SKIP_WINDOW_UTC)
        self.vol_min = float(0.55 if vol_min is None else vol_min)
        unknown = self.filters - set(FILTERS)
        if unknown:
            raise ValueError(f"unknown SMC filters: {sorted(unknown)}")
        if self.filters:
            self.label = f"{SMC.label} + {', '.join(f for f in FILTERS if f in self.filters)}"
        self.needs_ltf = "ltf" in self.filters
        self.cooldown = (COOLDOWN_LOSSES, COOLDOWN_HOURS) if "cooldown" in self.filters else None
        self._ltf_t, self._ltf = None, None

    def set_ltf(self, df):
        """15m candles for the "ltf" confirmation (strategy_core passes them;
        live: closed candles only)."""
        if df is None or not len(df):
            self._ltf_t, self._ltf = None, None
            return
        df = df.sort_values("datetime").reset_index(drop=True)
        t = pd.to_datetime(df["datetime"], utc=True)
        self._ltf_t = t.to_numpy(dtype="datetime64[ns]")
        self._ltf = {k: df[k].to_numpy(float) for k in ("open", "high", "low", "close")}

    def _ltf_confirm(self, key, s, bar, atr):
        """(entry, stop) from a 15m market-structure shift inside the tapping
        1H bar, or None if there's none."""
        if self._ltf_t is None:
            return None
        start = pd.Timestamp(bar["datetime"])
        start = (start.tz_localize("UTC") if start.tzinfo is None else start.tz_convert("UTC")).tz_localize(None)
        a = np.searchsorted(self._ltf_t, np.datetime64(start, "ns"))
        b = np.searchsorted(self._ltf_t, np.datetime64(start + pd.Timedelta(hours=1), "ns"))
        if b - a < 2:
            return None
        h, l, c = self._ltf["high"], self._ltf["low"], self._ltf["close"]
        for t in range(a, b):
            if (l[t] <= s["entry"]) if key == "buy" else (h[t] >= s["entry"]):
                break
        else:
            return None
        lo = max(0, t - LTF_STRUCTURE_BARS + 1)
        ref = h[lo:t + 1].max() if key == "buy" else l[lo:t + 1].min()
        for q in range(t + 1, b):
            if (c[q] > ref) if key == "buy" else (c[q] < ref):
                if key == "buy":
                    stop = l[t:q + 1].min() - SL_BUFFER_ATR * atr
                    return (float(c[q]), float(stop)) if stop < c[q] else None
                stop = h[t:q + 1].max() + SL_BUFFER_ATR * atr
                return (float(c[q]), float(stop)) if stop > c[q] else None
        return None

    def summary_flags(self):
        return {"zone_lookback_bars": ZONE_LOOKBACK, "impulse_atr": IMPULSE_ATR, "fvg_min_atr": FVG_MIN_ATR,
                "smc_filters": [f for f in FILTERS if f in self.filters]}

    def plan(self, symbol, w1h, w4h):
        if "skip_btc" in self.filters and symbol in SKIP_SYMBOLS:
            price = float(w1h["close"].iloc[-1])
            return {"symbol": symbol, "current_price": price, "atr": _atr(w1h), "trend_4h": "range",
                    "trend_bias_4h": "", "zones": [], "buy": None, "sell": None,
                    "bias": "SMC NOT TRADED - symbol excluded by the skip_btc filter",
                    "confluence": f"{symbol} is excluded for SMC (it lost in every research period)"}
        if self._h4_src is not w4h:
            self._h4_src, self._h4 = w4h, analyze_df(w4h, symbol=symbol, res="4h", compute_trendlines=False)
        h4 = self._h4
        trend = _trend(h4)
        price = float(w1h["close"].iloc[-1])
        atr = _atr(w1h)
        zones = find_zones(w1h, atr) if atr > 0 else []
        plan = {"symbol": symbol, "current_price": price, "atr": atr, "trend_4h": trend or "range",
                "trend_bias_4h": h4["trend_bias"], "zones": [
                    {k: (float(v) if isinstance(v, (np.floating, float)) else v) for k, v in z.items()
                     if k not in ("formed_at", "origin")}
                    for z in zones], "buy": None, "sell": None}
        if "vol_regime" in self.filters:
            from strategy_pa import atr_percentile
            plan["vol_pct"] = atr_percentile(w1h)
        plan["bias"] = {"bull": "SMC BULLISH (4H) - buy fresh demand zones",
                        "bear": "SMC BEARISH (4H) - sell fresh supply zones"}.get(trend, "SMC NO TREND - no trades")
        if trend is None:
            plan["confluence"] = "No 4H trend"
            return plan
        side = "buy" if trend == "bull" else "sell"
        if "volume" in self.filters:
            zones_f = [z for z in zones if z.get("volume_ok", True)]
        else:
            zones_f = zones
        if "sweep" in self.filters:
            zones_f = [z for z in zones_f if z.get("sweep")]
        if "pd" in self.filters:
            sh = w1h.loc[w1h["swing_high"], "high"]
            sl_ = w1h.loc[w1h["swing_low"], "low"]
            if len(sh) and len(sl_):
                eq = (float(sh.iloc[-1]) + float(sl_.iloc[-1])) / 2
                plan["equilibrium"] = eq
                zones_f = [z for z in zones_f if (z["top"] < eq if trend == "bull" else z["bottom"] > eq)]
        if "htf" in self.filters:
            atr4 = _atr(w4h)
            zones4 = [z4 for z4 in find_zones(w4h, atr4, fresh_only=False) if z4["side"] == trend] if atr4 > 0 else []
            h4_levels = h4["support"] if trend == "bull" else h4["resistance"]
            pad = HTF_LEVEL_ATR * atr

            def htf_ok(z):
                if any(z["bottom"] <= z4["top"] and z["top"] >= z4["bottom"] for z4 in zones4):
                    return True
                return any(z["bottom"] - pad <= lv <= z["top"] + pad for lv in h4_levels)
            zones_f = [z for z in zones_f if htf_ok(z)]
        if "adx" in self.filters:
            from analyze import compute_adx
            adx = compute_adx(w4h)
            plan["adx_4h"] = adx
            if adx == adx and adx < ADX_MIN:
                plan["confluence"] = f"4H trend too weak (ADX {adx:.0f} < {ADX_MIN})"
                return plan
        if "ema200" in self.filters:
            ema200 = float(w1h["close"].ewm(span=200, adjust=False).mean().iloc[-1])
            if (price < ema200) if trend == "bull" else (price > ema200):
                plan["confluence"] = f"Price on the wrong side of the 1H EMA200 ({ema200:.6g})"
                return plan
        if "recent" in self.filters:
            zones_f = [z for z in zones_f if z.get("age", 0) <= RECENT_BARS]
        if "narrow" in self.filters:
            zones_f = [z for z in zones_f if z["top"] - z["bottom"] <= NARROW_ATR * atr]
        if "displacement" in self.filters:
            zones_f = [z for z in zones_f if z.get("impulse", 0) >= DISPLACEMENT_ATR * atr]
        cands = [z for z in zones_f if z["side"] == trend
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
        if "mid" in self.filters:
            entry = (float(z["top"]) + float(z["bottom"])) / 2
        t1, t2, t3 = _levels(side, entry, sl, swings, h4)
        if "natural_rr" in self.filters and abs(t1 - entry) < 1.5 * abs(entry - sl):
            plan["confluence"] = "Structure target under 1.5R - skipped"
            return plan
        t1, t2, t3, adjusted = enforce_min_reward(side, entry, sl, t1, t2, t3)
        if validate_targets(side, entry, t1, t2, t3):
            plan["confluence"] = "Targets out of order - skipped"
            return plan
        plan[side] = {"entry": entry, "sl": sl, "t1": t1, "t2": t2, "t3": t3, "zone_kind": z["kind"],
                      "zone_top": float(z["top"]), "zone_bottom": float(z["bottom"]), "targets_adjusted": adjusted}
        plan["confluence"] = f"Fresh {z['kind']} {z['bottom']:.6g}-{z['top']:.6g}"
        return plan

    def _confirmed(self, key, s, bar, atr=0.0):
        o, h, l, c = float(bar["open"]), float(bar["high"]), float(bar["low"]), float(bar["close"])
        if "skip_window" in self.filters:
            from strategy_pa import in_window
            t = pd.Timestamp(bar["datetime"])
            if in_window((t.tz_convert("UTC") if t.tzinfo else t).hour, self.window_utc):
                return False
        if "strong_rejection" in self.filters:
            past = (c - s["entry"]) if key == "buy" else (s["entry"] - c)
            if not atr or past < STRONG_REJECTION_ATR * atr:
                return False
        if "session" in self.filters:
            t = pd.Timestamp(bar["datetime"])
            if not (SESSION_HOURS_UTC[0] <= (t.tz_convert("UTC") if t.tzinfo else t).hour < SESSION_HOURS_UTC[1]):
                return False
        if "rejection" in self.filters:
            rng = h - l
            if key == "buy":
                ok = c > s["entry"] and (c > o or (rng > 0 and (min(o, c) - l) >= 0.5 * rng))
            else:
                ok = c < s["entry"] and (c < o or (rng > 0 and (h - max(o, c)) >= 0.5 * rng))
            if not ok:
                return False
        if "rsi_ema" in self.filters:
            rsi, ema50 = float(bar["rsi14"]), float(bar["ema50"])
            ok = (rsi <= 50 and c > ema50) if key == "buy" else (rsi >= 50 and c < ema50)
            if not ok:
                return False
        return True

    def signal(self, plan, bar):
        for key, side in (("buy", "BUY"), ("sell", "SELL")):
            s = plan.get(key)
            if not s:
                continue
            low, high = float(bar["low"]), float(bar["high"])
            touched = low <= s["entry"] if key == "buy" else high >= s["entry"]
            holds = low > s["sl"] if key == "buy" else high < s["sl"]
            if touched and holds and "vol_regime" in self.filters:
                v = plan.get("vol_pct")
                if v is None or v < self.vol_min:
                    return None, True  # market too quiet for SMC (vol_regime)
            if touched and holds and not self._confirmed(key, s, bar, plan.get("atr") or 0.0):
                return None, True  # touched the zone but failed the confirmation filters
            if touched and holds:
                entry, sl, t1, t2, t3 = s["entry"], s["sl"], s["t1"], s["t2"], s["t3"]
                if "ltf" in self.filters:
                    got = self._ltf_confirm(key, s, bar, plan.get("atr") or 0.0)
                    if got is None:
                        return None, True  # no 15m structure shift inside the tapping hour
                    entry, sl = got
                    if not ((entry < t1) if key == "buy" else (entry > t1)):
                        return None, True  # confirmation came too late - already at T1
                    t1, t2, t3, _ = enforce_min_reward(key, entry, sl, t1, t2, t3)
                return {"side": side, "entry_price": entry, "sl": sl, "t1": t1, "t2": t2,
                        "t3": t3, "bias": plan["bias"], "confluence": plan["confluence"],
                        "confluence_tier": s["zone_kind"], "setup": key}, False
            if touched:
                return None, True  # the zone was broken through - no trade
        return None, False
