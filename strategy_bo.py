"""Breakout / breakdown strategy (1H).

plan() reads the last 300 closed 1H candles and finds the lines price can
break on the next candle:

  trendline     rising line through 2+ pivot lows (break DOWN -> SELL) or
                falling line through 2+ pivot highs (break UP -> BUY), still
                unbroken (no close through it since its first point)
  level         horizontal support / resistance: 2+ pivots at the same price
  range         a level pair price has stayed between for 20+ candles
                (top -> BUY on a break up, bottom -> SELL on a break down)
  ma200         the 200-candle simple moving average
  pattern       head and shoulders (neckline break -> SELL) and the inverse
                (-> BUY); descending triangle (flat support break -> SELL) and
                ascending triangle (flat resistance break -> BUY)

signal() fires when the next candle CLOSES through a line it opened on the
other side of (by at least 0.1 x ATR). Entry at that close (market_entry, the
same fill the backtest and live trading share), stop 0.5 x ATR back on the
other side of the line, T1 = 2 x risk - or a pattern's measured move when that
is further - then T2 / T3 one and two risks beyond T1.

The plan also carries every line for drawing (plan["lines"]); the frontend
draws exactly what the strategy trades.
"""
import numpy as np
import pandas as pd

SIGNALS = ("trendline", "level", "range", "ma200", "pattern")
DEFAULT_SIGNALS = SIGNALS

ATR_N = 14
PIVOT_N = 3              # a pivot is the highest high / lowest low of 3 candles either side
LOOKBACK = 150           # trendlines / levels / patterns from the last 150 candles
LEVEL_TOL = 0.25         # pivots within 0.25 ATR are the same level
LINE_TOL = 0.2           # a pivot within 0.2 ATR of a trendline touches it
BREAK_MIN = 0.1          # close at least 0.1 ATR through the line
STOP_ATR = 0.5           # stop 0.5 ATR back on the other side of the line
T1_R = 2.0
RANGE_MIN_BARS = 20
RANGE_MAX_ATR = 8.0
PRIORITY = {"pattern": 4, "range": 3, "trendline": 3, "level": 2, "ma200": 1}
# Default (chosen for a high win rate with a small profit; 14 symbols, fees):
# only the 200 MA, only with the 4H trend, close >= 0.5 ATR through it on a
# high-volume candle (>= 1.5x its average), stop 1 ATR back across the line,
# T1 = 0.75 x the risk. Wins 62% / 69% / 66%, +0.10R per trade over 12
# months. (T1 2R / stop 0.5 ATR / no volume made more per trade, +0.11R,
# but won only 40%.) Everything else lost.
BEST = {"signals": ["ma200"], "trend": True, "break_min": 0.5, "t1_r": 0.75, "stop_atr": 1.0, "vol_mult": 1.5}


def _atr(h, l, c, n=ATR_N):
    tr = np.maximum(h[1:] - l[1:], np.maximum(abs(h[1:] - c[:-1]), abs(l[1:] - c[:-1])))
    if len(tr) < n:
        return None
    a = tr[:n].mean()
    for x in tr[n:]:
        a = (a * (n - 1) + x) / n
    return float(a)


def _pivots(h, l, n=PIVOT_N):
    """(highs, lows): lists of (index, price) - only confirmed pivots."""
    highs, lows = [], []
    for i in range(n, len(h) - n):
        if h[i] == h[i - n:i + n + 1].max() and h[i] > h[i - n:i].max():
            highs.append((i, float(h[i])))
        if l[i] == l[i - n:i + n + 1].min() and l[i] < l[i - n:i].min():
            lows.append((i, float(l[i])))
    return highs, lows


def _best_trendline(points, c, a, rising, nxt):
    """Best unbroken line through two of `points` (pivot lows for rising,
    highs for falling): most touches, then the latest anchor. Returns a dict
    or None. nxt = index of the candle being tested."""
    best = None
    pts = points[-12:]
    for x in range(len(pts)):
        for y in range(x + 1, len(pts)):
            (i, p), (j, q) = pts[x], pts[y]
            if j - i < 5 or (q <= p if rising else q >= p):
                continue
            slope = (q - p) / (j - i)
            line = p + slope * (np.arange(i, nxt) - i)
            seg = c[i:nxt]
            # still holding: no close through it since the first anchor
            if rising and (seg < line - LINE_TOL * a).any():
                continue
            if not rising and (seg > line + LINE_TOL * a).any():
                continue
            touches = sum(1 for k, v in pts if k >= i and abs(v - (p + slope * (k - i))) <= LINE_TOL * a)
            cand = {"touches": touches, "j": j, "i": i, "p": p, "slope": slope, "value": p + slope * (nxt - i)}
            if best is None or (touches, j) > (best["touches"], best["j"]):
                best = cand
    return best


def _levels(highs, lows, a):
    """Horizontal levels: groups of pivots (highs and lows) within LEVEL_TOL ATR."""
    pts = sorted([(p, i) for i, p in highs] + [(p, i) for i, p in lows])
    groups, cur = [], []
    for p, i in pts:
        if cur and p - np.mean([q for q, _ in cur]) > LEVEL_TOL * a:
            groups.append(cur)
            cur = []
        cur.append((p, i))
    if cur:
        groups.append(cur)
    return [{"price": float(np.mean([q for q, _ in g])), "touches": len(g), "first": min(i for _, i in g),
             "last": max(i for _, i in g)} for g in groups if len(g) >= 2]


def _head_shoulders(highs, lows, l, h, a, nxt, inverse=False):
    """Most recent head & shoulders (or inverse) whose neckline is unbroken."""
    piv = lows if inverse else highs
    for k in range(len(piv) - 1, 1, -1):
        (i1, s1), (i2, hd), (i3, s2) = piv[k - 2], piv[k - 1], piv[k]
        if nxt - i3 > 30:
            break
        head_out = (hd < min(s1, s2) - a) if inverse else (hd > max(s1, s2) + a)
        if not head_out or abs(s1 - s2) > 1.5 * a:
            continue
        # troughs (peaks for the inverse) between the shoulders and the head
        if inverse:
            j1 = i1 + int(np.argmax(h[i1:i2 + 1]))
            j2 = i2 + int(np.argmax(h[i2:i3 + 1]))
            n1, n2 = float(h[j1]), float(h[j2])
        else:
            j1 = i1 + int(np.argmin(l[i1:i2 + 1]))
            j2 = i2 + int(np.argmin(l[i2:i3 + 1]))
            n1, n2 = float(l[j1]), float(l[j2])
        # A real pattern: spread over 12+ candles, neckline close to flat.
        if j2 == j1 or i3 - i1 < 12 or abs(n2 - n1) > a:
            continue
        slope = (n2 - n1) / (j2 - j1)
        value = n1 + slope * (nxt - j1)
        depth = abs(hd - (n1 + slope * (i2 - j1)))
        return {"points": [(i1, s1), (j1, n1), (i2, hd), (j2, n2), (i3, s2)], "neck": (j1, n1, slope),
                "value": value, "height": depth}
    return None


def _triangle(highs, lows, a, nxt, descending=True):
    """Descending: flat support (2+ lows within 0.3 ATR) + 2+ lower highs.
    Ascending: flat resistance + 2+ higher lows. Within the last 80 candles."""
    flat = [x for x in (lows if descending else highs) if nxt - x[0] <= 80]
    slope_pts = [x for x in (highs if descending else lows) if nxt - x[0] <= 80]
    if len(flat) < 2 or len(slope_pts) < 2:
        return None
    base = flat[-2:]
    if abs(base[0][1] - base[1][1]) > 0.3 * a:
        return None
    level = float(np.mean([p for _, p in base]))
    s = slope_pts[-2:]
    if descending and not (s[1][1] < s[0][1] - 0.2 * a and s[1][1] > level + 0.5 * a):
        return None
    if not descending and not (s[1][1] > s[0][1] + 0.2 * a and s[1][1] < level - 0.5 * a):
        return None
    height = abs(s[0][1] - level)
    return {"value": level, "height": height, "flat": base, "edge": s}


class Breakout:
    name = "breakout"
    label = "Breakout (trendlines, levels, 200 MA, patterns)"
    run_prefix = "bo_"
    tiers = SIGNALS        # backtest breakdown by line type (setup["confluence_tier"] = the line kind)

    def __init__(self, signals=None, trend=False, vol_mult=None, break_min=BREAK_MIN, stop="line", t1_r=T1_R,
                 fade=False, stop_atr=STOP_ATR, sides=("BUY", "SELL")):
        """signals: which line kinds may trade (all are drawn). Research knobs:
        trend - only with the 4H trend (close vs its EMA50); vol_mult - breakout
        candle volume >= vol_mult x its 20-candle average; break_min - how far
        (ATR) the close must be through the line; stop - "line" (0.5 ATR back
        across the line) or "candle" (the breakout candle's far end); t1_r -
        T1 in risks; fade - trade AGAINST the breakout (false-breakout fade)."""
        self.signals = frozenset(DEFAULT_SIGNALS if signals is None else signals)
        unknown = self.signals - set(SIGNALS)
        if unknown:
            raise ValueError(f"unknown breakout signals: {sorted(unknown)}")
        self.trend, self.vol_mult, self.break_min = trend, vol_mult, break_min
        self.stop, self.t1_r, self.fade, self.stop_atr = stop, t1_r, fade, stop_atr
        self.sides = tuple(sides)     # ("BUY", "SELL") both; ("SELL",) breakdowns only

    @classmethod
    def configured(cls):
        """The live / app version: settings from the risk config (Breakouts page).
        Defaults = the rule that tested best (200 MA, with the 4H trend, close
        >= 0.5 ATR through it); falls back to them if the config can't be read."""
        try:
            import risk_manager as rm
            cfg = rm.get_config()
        except Exception:
            cfg = {}
        signals = [s for s in (cfg.get("breakout_signals") or BEST["signals"]) if s in SIGNALS] or BEST["signals"]
        vol = float(cfg.get("breakout_vol_mult", BEST["vol_mult"]) or 0)
        return cls(signals=signals, trend=bool(cfg.get("breakout_trend", BEST["trend"])),
                   break_min=float(cfg.get("breakout_break_min", BEST["break_min"])),
                   t1_r=float(cfg.get("breakout_t1_r", BEST["t1_r"])),
                   stop_atr=float(cfg.get("breakout_stop_atr", BEST["stop_atr"])),
                   vol_mult=vol or None)

    def summary_flags(self):
        return {"breakout_signals": [s for s in SIGNALS if s in self.signals], "breakout_trend": self.trend,
                "breakout_break_min": self.break_min, "breakout_t1_r": self.t1_r,
                "breakout_stop_atr": self.stop_atr, "breakout_vol_mult": self.vol_mult}

    def plan(self, symbol, w1h, w4h=None):
        h = w1h["high"].to_numpy(float)
        l = w1h["low"].to_numpy(float)
        c = w1h["close"].to_numpy(float)
        t = pd.to_datetime(w1h["datetime"]).tolist()
        n = len(c)
        a = _atr(h, l, c)
        if a is None or a <= 0 or n < 60:
            return None
        nxt = n                                   # index of the candle signal() tests
        start = max(0, n - LOOKBACK)
        hi_all, lo_all = _pivots(h, l)
        highs = [x for x in hi_all if x[0] >= start]
        lows = [x for x in lo_all if x[0] >= start]
        close = float(c[-1])
        lines = []                                # every line: drawn, and tested by signal()

        def tm(i):
            return str(t[i]) if i < n else str(t[-1] + (t[-1] - t[-2]) * (i - n + 1))

        def add(kind, side, value, label, touches=0, target=None, draw=None):
            lines.append({"kind": kind, "side": side, "value": float(value), "label": label,
                          "touches": touches, "target_height": target, "draw": draw or {}})

        if True:
            up = _best_trendline(lows, c, a, True, nxt)
            if up and up["value"] < close:
                add("trendline", "SELL", up["value"], f"Rising trendline ({up['touches']} touches)", up["touches"],
                    draw={"from": [tm(up["i"]), up["p"]], "to": [tm(nxt), up["value"]]})
            dn = _best_trendline(highs, c, a, False, nxt)
            if dn and dn["value"] > close:
                add("trendline", "BUY", dn["value"], f"Falling trendline ({dn['touches']} touches)", dn["touches"],
                    draw={"from": [tm(dn["i"]), dn["p"]], "to": [tm(nxt), dn["value"]]})

        levels = _levels(highs, lows, a)
        res = min((x for x in levels if x["price"] > close), key=lambda x: x["price"], default=None)
        sup = max((x for x in levels if x["price"] < close), key=lambda x: x["price"], default=None)
        is_range = False
        if res and sup and res["price"] - sup["price"] <= RANGE_MAX_ATR * a:
            k = n - RANGE_MIN_BARS
            is_range = k > 0 and (c[k:] < res["price"] + 0.1 * a).all() and (c[k:] > sup["price"] - 0.1 * a).all()
            if is_range:
                height = res["price"] - sup["price"]
                frm = tm(max(start, min(res["first"], sup["first"])))
                add("range", "BUY", res["price"], "Top of the range", res["touches"], height,
                    draw={"from": [frm, res["price"]], "to": [tm(nxt), res["price"]]})
                add("range", "SELL", sup["price"], "Bottom of the range", sup["touches"], height,
                    draw={"from": [frm, sup["price"]], "to": [tm(nxt), sup["price"]]})
        if not is_range:
            if res:
                add("level", "BUY", res["price"], f"Resistance ({res['touches']} touches)", res["touches"],
                    draw={"from": [tm(res["first"]), res["price"]], "to": [tm(nxt), res["price"]]})
            if sup:
                add("level", "SELL", sup["price"], f"Support ({sup['touches']} touches)", sup["touches"],
                    draw={"from": [tm(sup["first"]), sup["price"]], "to": [tm(nxt), sup["price"]]})

        if n >= 200:
            ma = float(c[-200:].mean())
            add("ma200", "BUY" if close <= ma else "SELL", ma, "200 moving average", draw={"ma": True})

        if True:
            hs = _head_shoulders(highs, lows, l, h, a, nxt)
            if hs and hs["value"] < close:
                j1, n1, s = hs["neck"]
                add("pattern", "SELL", hs["value"], "Head and shoulders neckline", 2, hs["height"],
                    draw={"from": [tm(j1), n1], "to": [tm(nxt), hs["value"]],
                          "points": [[tm(i), p] for i, p in hs["points"]], "pattern": "head_shoulders"})
            ihs = _head_shoulders(highs, lows, l, h, a, nxt, inverse=True)
            if ihs and ihs["value"] > close:
                j1, n1, s = ihs["neck"]
                add("pattern", "BUY", ihs["value"], "Inverse head and shoulders neckline", 2, ihs["height"],
                    draw={"from": [tm(j1), n1], "to": [tm(nxt), ihs["value"]],
                          "points": [[tm(i), p] for i, p in ihs["points"]], "pattern": "inverse_head_shoulders"})
            dt = _triangle(highs, lows, a, nxt, descending=True)
            if dt and dt["value"] < close:
                add("pattern", "SELL", dt["value"], "Descending triangle support", 2, dt["height"],
                    draw={"from": [tm(dt["flat"][0][0]), dt["value"]], "to": [tm(nxt), dt["value"]],
                          "edge": [[tm(i), p] for i, p in dt["edge"]], "pattern": "descending_triangle"})
            at = _triangle(highs, lows, a, nxt, descending=False)
            if at and at["value"] > close:
                add("pattern", "BUY", at["value"], "Ascending triangle resistance", 2, at["height"],
                    draw={"from": [tm(at["flat"][0][0]), at["value"]], "to": [tm(nxt), at["value"]],
                          "edge": [[tm(i), p] for i, p in at["edge"]], "pattern": "ascending_triangle"})

        trend = None
        if w4h is not None and len(w4h) >= 60:
            c4 = w4h["close"].astype(float)
            e50 = c4.ewm(span=50, adjust=False).mean()
            trend = "up" if c4.iloc[-1] > e50.iloc[-1] and e50.iloc[-1] > e50.iloc[-6] else (
                "down" if c4.iloc[-1] < e50.iloc[-1] and e50.iloc[-1] < e50.iloc[-6] else "flat")
        return {"symbol": symbol, "close": close, "atr": a, "lines": lines, "bias": "BREAKOUT", "trend_4h": trend,
                "confluence": f"{len(lines)} lines", "time": str(t[-1])}

    def signal(self, plan, bar):
        """(setup, rejected): the strongest line the candle closed through."""
        if not plan or not plan["lines"]:
            return None, False
        c = float(bar["close"])
        prev, a = plan["close"], plan["atr"]
        hits = []
        for ln in plan["lines"]:
            if ln["kind"] not in self.signals:
                continue
            v = ln["value"]
            if ln["side"] == "BUY" and prev <= v and c >= v + self.break_min * a:
                hits.append(ln)
            elif ln["side"] == "SELL" and prev >= v and c <= v - self.break_min * a:
                hits.append(ln)
        if not hits:
            return None, False
        ln = max(hits, key=lambda x: (PRIORITY[x["kind"]], x["touches"]))
        buy = ln["side"] == "BUY"
        if ("BUY" if buy else "SELL") not in self.sides:
            return None, True
        if self.trend and plan.get("trend_4h") != ("up" if buy else "down"):
            return None, True
        if self.vol_mult:
            vol, vma = float(bar.get("volume", 0) or 0), bar.get("vol_ma")
            if not (vma == vma and vma and vol >= self.vol_mult * float(vma)):
                return None, True
        hi, lo = float(bar["high"]), float(bar["low"])
        if self.fade:                              # bet the break fails: back inside the line
            buy = not buy
            sl = lo - 0.25 * a if buy else hi + 0.25 * a
        elif self.stop == "candle":
            sl = lo - 0.1 * a if buy else hi + 0.1 * a
        else:
            sl = ln["value"] - self.stop_atr * a if buy else ln["value"] + self.stop_atr * a
        risk = abs(c - sl)
        if risk <= 0:
            return None, True
        # A quick T1 (under the default 2R) is used as is; otherwise the
        # pattern's measured move when that is further.
        quick = self.fade or self.t1_r < T1_R
        move = self.t1_r * risk if quick else max(self.t1_r * risk, ln["target_height"] or 0)
        t1 = c + move if buy else c - move
        t2 = t1 + risk if buy else t1 - risk
        t3 = t1 + 2 * risk if buy else t1 - 2 * risk
        return {
            "side": "BUY" if buy else "SELL", "entry_price": c, "sl": sl, "t1": t1, "t2": t2, "t3": t3,
            "bias": "BREAKOUT" if buy else "BREAKDOWN", "confluence": ln["label"],
            "confluence_tier": ln["kind"],
            "setup": ln["kind"], "line": ln["label"], "line_value": ln["value"],
            "min_t1_r": self.t1_r,          # our own T1 (may be under the usual 1.5R)
            # limit entries (research / backtest option): wait for a retest of the broken line
            **({} if self.fade else {"limit_price": ln["value"]}),
        }, False
