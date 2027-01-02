"""
Price Action patterns - rules and backtest (paper only)
=======================================================
Breakouts of a chart pattern on the 4-hour candles, traded with the trend. Separate from the Price Action strategy
(strategy_pa.py), which it does not change: its own tables, thread and pages (pattern_trades.py).

Signal, on every closed 4H candle of each coin (mirrored for sells):
  * double bottom break (dbl_break): two lows within 0.6 ATR of each other, 6-80 candles apart, the pattern at least
    2 ATR high; the candle closes above the high between them for the first time, at most 30 candles after the second
    low. Stop: half the pattern below that high (or under the lows when nearer);
  * box break (box_break): 20 candles inside 4 ATR (or 40 inside 5.5 ATR), at least 3 highs near its top and 3 lows
    near its bottom; the candle closes above it. Stop: the middle of the box.
Taken only when
  * the 50 EMA of the 4H closes is on the trade's side of the 200 EMA;
  * the candle did not close at 08:00 or 12:00 UTC (13:30 / 17:30 IST);
  * the stop is at least MIN_STOP_PCT % away;
  * BTC and ETH: the option chain agrees (skew): calls one expected move up against puts one expected move down on the
    next 12:00 UTC expiry, by implied volatility, on the trade's side of SKEW_MID. Other coins have no such options,
    and a coin with no option prices at that time is not filtered;
  * use_adx (off by default): the ADX of the 1H candles at the entry is above adx_min, so a weak trend is not traded.
Entry (retest, on by default): the break alone is not bought. Within RETEST_HOURS of it the price has to come back to
the broken level (RETEST_ATR x ATR or nearer) and, at most RETEST_BARS 1H candles after the touch, a 1H candle has to
close past the level again with a confirming shape (confirms: engulfing, pin bar or a strong close). Entry at that
close, the stop stays the pattern's. A 1H close past the stop first, or no such candle in time: no trade. With retest
off the entry is the 4H candle's close. Targets 2R / 3.5R / 6R (65% / 25% / 10% of the size), the stop moves to the entry after T1
and to T1 after T2 (strategy_core.step_exits, as every futures strategy), the rest closes after HOLD_HOURS. One open
trade per coin; the first signal wins.

Size: risk_pct % of the balance (closed trades) at the entry. The exits are replayed on 1H candles, a stop before a
target inside one candle. After Delta's fees with GST, and extra_cost_r (a part of the amount risked) per trade for
slippage and the spread, which candles do not show. After a retest the stop is nearer than at the break, so the same
slippage is a bigger part of the risk: the extra cost grows with it (setup_cost).

The rules, SKEW_MID (the middle of its values at these signals) and the hours left out were chosen on the same two years
(29 Dec 2024 - 29 Dec 2026) the backtest page shows: expect less from new data.

Box breaks are off by default since 1 Jan 2027: after costs +0.09R a trade on these coins (+0.03R in 2026) with a 23%
drawdown, and about 0R on 30 other Delta coins the rules were not chosen on (2024-2026). Double breaks made about +0.04R
(to 2025) and +0.17R (2026) a trade there.

The retest entry and the coins in EXTRA_SYMBOLS (the most traded of those 30) came on 2 Jan 2027: more wins and smaller
losses in a row than entering at the break, on fewer trades. On the other coins the retest was no better to 2025 and
better in 2026. Triangles, wedges, flags, head and shoulders, cup and handle and triple tops / bottoms were tested the
same day and left out: none beat these breaks on both groups of coins. So were 30 signals on 1H candles alone (candle
shapes, EMA, RSI, MACD, Bollinger, Supertrend, breakouts...): almost all lost after costs. Of 17 filters on these entries
only the 1H ADX raised the average trade on both groups: a smaller drawdown, but fewer trades and less profit in the last
12 months, and it may be chance. So it is a setting, off by default.
"""
import bisect
import json
import math
import os
import pickle
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd

import daily_premium_bt as bt
import fetch_data_range as fdr
import strategy_core as sc
from trade_rules import trade_fees

CACHE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data_backtest", "pattern_trades")
MIN_DATE = "2024-12-29"          # first day tested (the range the rules were checked on)
H1, H4 = 3600, 14400
WARM_BARS = 600                  # closed 4H candles before the first decision, live and in the backtest
WARM_1H = 30
ADX_N = 14
WARM_ADX = 300                   # 1H candles before the first decision when the ADX is used
PIVOT_K = 3
TARGETS_R = (2.0, 3.5, 6.0)
HOLD_HOURS = 168
MIN_STOP_PCT = 0.5
SKIP_CLOSE_HOURS = (8, 12)       # UTC hour of the 4H close: no entry
SKEW_MID = -0.0087
SKEW_COINS = {"BTCUSD": "BTC", "ETHUSD": "ETH"}
PATTERNS = {"dbl_break": "Double top / bottom break", "box_break": "Box break"}
EXTRA_SYMBOLS = ["XRPUSD", "DOGEUSD", "AAVEUSD", "UNIUSD"]       # only this strategy trades them
SYMBOLS = list(sc.SYMBOLS) + EXTRA_SYMBOLS
RETEST_HOURS = 24                # after the break
RETEST_ATR = 0.25                # this near the level (4H ATR at the break) counts as back at it
RETEST_BARS = 3                  # 1H candles from the touch to the confirming candle

DEFAULTS = {"enabled": True, "symbols": SYMBOLS, "dbl_break": True, "box_break": False, "retest": True, "use_skew": True,
            "use_adx": False, "adx_min": 20.0, "risk_pct": 2.0, "extra_cost_r": 0.075, "capital_usd": 1000.0}
LIMITS = {"adx_min": (5.0, 60.0), "risk_pct": (0.1, 10.0), "extra_cost_r": (0.0, 1.0), "capital_usd": (10.0, 10_000_000.0)}
LABELS = {"adx_min": "Lowest ADX", "risk_pct": "Risk per trade (%)", "extra_cost_r": "Extra cost per trade (R)",
          "capital_usd": "Start amount"}


def coin(symbol):
    return symbol[:-3] if symbol.endswith("USD") else symbol


def clean_settings(updates, base=None):
    """base (default DEFAULTS) with the given updates, checked. Raises ValueError with a readable message."""
    s = {**DEFAULTS, **{k: v for k, v in (base or {}).items() if k in DEFAULTS}}
    for k, v in (updates or {}).items():
        if k not in DEFAULTS:
            continue
        if k == "symbols":
            want = [str(x).upper() for x in (v or [])]
            bad = [x for x in want if x not in SYMBOLS]
            if bad or not want:
                raise ValueError(f"Pick at least one coin of {', '.join(coin(x) for x in SYMBOLS)}.")
            s[k] = [x for x in SYMBOLS if x in want]
        elif k in LIMITS:
            lo, hi = LIMITS[k]
            try:
                x = float(v)
            except (TypeError, ValueError):
                raise ValueError(f"{LABELS[k]} must be a number.")
            if not (math.isfinite(x) and lo <= x <= hi):
                raise ValueError(f"{LABELS[k]} must be between {lo:g} and {hi:g}.")
            s[k] = x
        else:
            s[k] = bool(v)
    if not any(s[p] for p in PATTERNS):
        raise ValueError("Switch on at least one pattern.")
    return s


# ---------------------------------------------------------------- the patterns
def _atr(h, l, c, n=14):
    pc = np.r_[c[0], c[:-1]]
    tr = np.maximum(h - l, np.maximum(abs(h - pc), abs(l - pc)))
    return pd.Series(tr).rolling(n, min_periods=n).mean().to_numpy()


def _ema(x, n):
    return pd.Series(x).ewm(span=n, adjust=False).mean().to_numpy()


def adx(d1, n=ADX_N):
    """The ADX (trend strength, 0-100) at the close of each 1H candle of d1."""
    h, l = (d1[k].to_numpy(float) for k in ("high", "low"))
    up, down = np.diff(h, prepend=h[:1]), -np.diff(l, prepend=l[:1])

    def smooth(x):
        return pd.Series(x).ewm(alpha=1 / n, adjust=False).mean().to_numpy()

    p, m = smooth(np.where((up > down) & (up > 0), up, 0.0)), smooth(np.where((down > up) & (down > 0), down, 0.0))
    return smooth(100 * abs(p - m) / (p + m + 1e-15))


def _pivots(h, l, k=PIVOT_K):
    ph, pl = [], []
    for i in range(k, len(h) - k):
        if h[i] == h[i - k:i + k + 1].max() and h[i] > h[i - k:i].max():
            ph.append(i)
        if l[i] == l[i - k:i + k + 1].min() and l[i] < l[i - k:i].min():
            pl.append(i)
    return ph, pl


def _double_break(i, h, l, c, a, lows):
    """(stop, neckline) of a double bottom whose neckline candle i closes above, else None."""
    p2 = lows[-1]
    for p1 in (lows[-2], lows[-3]):
        if 6 <= p2 - p1 <= 80 and abs(l[p1] - l[p2]) <= .6 * a and i - p2 <= 30:
            low, neck = min(l[p1], l[p2]), h[p1:p2 + 1].max()
            if (neck - low >= 2 * a and l[p1:i + 1].min() >= low - 1e-12 and c[i] > neck
                    and c[p2 + 1:i].max(initial=-1e18) <= neck):
                return max(low, neck - (neck - low) / 2) - .1 * a, neck
            return None
    return None


def _box_break(i, h, l, c, a, a_prev):
    """(stop, top) of a box candle i closes above, else None."""
    for n, wide in ((20, 4), (40, 5.5)):
        top, bot = h[i - n:i].max(), l[i - n:i].min()
        w = top - bot
        if (w <= wide * a_prev and (h[i - n:i] >= top - .2 * w).sum() >= 3 and (l[i - n:i] <= bot + .2 * w).sum() >= 3
                and c[i] > top):
            return (top + bot) / 2 - .1 * a, top
    return None


def signals(d4, first=None):
    """The pattern signals with the trend on the closed 4H candles d4 (t = start, high, low, close), from candle index
    `first`: [{i, T (the candle's close, unix), side, pattern, price, sl, level (broken), atr}], in the order they are tried."""
    h, l, c = (d4[k].to_numpy(float) for k in ("high", "low", "close"))
    t = d4["t"].to_numpy()
    if len(c) <= 201:
        return []
    atr, trend = _atr(h, l, c), np.sign(_ema(c, 50) - _ema(c, 200))
    out = []
    for sg, hh, ll, cc in ((1, h, l, c), (-1, -l, -h, -c)):
        highs, lows = _pivots(hh, ll)
        for i in range(max(201, first or 0), len(c)):
            a = atr[i]
            if sg * trend[i] <= 0 or not a > 0:
                continue
            T = int(t[i]) + H4
            if T // H1 % 24 in SKIP_CLOSE_HOURS:
                continue
            nh, nl = bisect.bisect_right(highs, i - PIVOT_K - 1), bisect.bisect_right(lows, i - PIVOT_K - 1)
            if nh < 3 or nl < 3:
                continue
            for pat, got in (("dbl_break", _double_break(i, hh, ll, cc, a, lows[nl - 3:nl])),
                             ("box_break", _box_break(i, hh, ll, cc, a, atr[i - 1]))):
                if got is None or (cc[i] - got[0]) / c[i] < MIN_STOP_PCT / 100:
                    continue
                out.append({"i": i, "T": T, "side": "BUY" if sg > 0 else "SELL", "pattern": pat, "price": float(c[i]),
                            "sl": float(sg * got[0]), "level": float(sg * got[1]), "atr": float(a)})
    out.sort(key=lambda x: x["T"])          # stable: double break before box break on one candle
    return out


def confirms(sg, prev, bar):
    """Whether 1H candle `bar` confirms a trade to side sg (1 buy, -1 sell): it engulfs the candle before it, has a long
    wick against the trade (pin bar), or closes strongly past the candle before it."""
    (po, _, _, pc), (o, h, l, c) = ((sg * x["open"], sg * x["high" if sg > 0 else "low"],
                                     sg * x["low" if sg > 0 else "high"], sg * x["close"]) for x in (prev, bar))
    ph, body, size = sg * prev["high" if sg > 0 else "low"], c - o, max(h - l, 1e-12)
    engulfing = body > 0 and pc < po and c >= po and o <= pc + .1 * size
    pin = min(o, c) - l >= 2 * abs(body) and c >= l + .6 * size
    return engulfing or pin or (body >= .6 * size and c > ph)


def find_retest(sig, rows, i):
    """(state, k) of a break after which the 1H candles rows[i + 1:] closed (rows[i] closed with the break):
    "entry", k = the confirming candle; "waiting", None; "over", None (past the stop first, or too late)."""
    sg, touch = 1 if sig["side"] == "BUY" else -1, None
    level, stop = sg * sig["level"], sg * sig["sl"]
    for k in range(i + 1, len(rows)):
        x = rows[k]
        close = sg * x["close"]
        if x["t"] + H1 > sig["T"] + RETEST_HOURS * H1 or close < stop:
            return "over", None
        if sg * x["low" if sg > 0 else "high"] <= level + RETEST_ATR * sig["atr"]:
            touch = k
        if touch is not None and k - touch <= RETEST_BARS and close > level and confirms(sg, rows[k - 1], x):
            return "entry", k
    return ("over" if rows[-1]["t"] + H1 >= sig["T"] + RETEST_HOURS * H1 else "waiting"), None


def retest_signal(sig, bar):
    """The signal of a break entered at the close of its confirming 1H candle; break_* say where it came from."""
    return {**sig, "T": int(bar["t"]) + H1, "price": float(bar["close"]), "break_T": sig["T"],
            "break_price": sig["price"]}


def setup_cost(sig, entry_price, extra_cost_r):
    """extra_cost_r for an entry at entry_price: it is set for the distance to the stop at the break."""
    dist, first = abs(entry_price - sig["sl"]), abs(sig.get("break_price", entry_price) - sig["sl"])
    return extra_cost_r * max(1.0, first / dist) if dist else extra_cost_r


def setup_at(sig, price):
    """(the trade's levels for an entry at `price`, None) or (None, why not): strategy_core.market_entry with the
    targets in R of the entry price."""
    sg = 1 if sig["side"] == "BUY" else -1
    r = sg * (price - sig["sl"])
    if r <= 0:
        return None, f"The price {price:g} is already past the stop {sig['sl']:g}."
    t1, t2, t3 = (price + sg * m * r for m in TARGETS_R)
    return sc.market_entry({"side": sig["side"], "entry_price": price, "sl": sig["sl"], "t1": t1, "t2": t2, "t3": t3},
                           price, MIN_STOP_PCT)


# ---------------------------------------------------------------- the option chain (skew)
_skew_lock, _skew_mem = threading.Lock(), {"d": None}


def _ncdf(x):
    return .5 * (1 + math.erf(x / 2 ** .5))


def _bs(S, K, t, v, call):
    d = (math.log(S / K) + v * v * t / 2) / (v * t ** .5)
    p = S * _ncdf(d) - K * _ncdf(d - v * t ** .5)
    return p if call else p - S + K


def _iv(S, K, t, price, call):
    a, b = .03, 5.
    if not _bs(S, K, t, a, call) < price < _bs(S, K, t, b, call):
        return None
    for _ in range(50):
        m = (a + b) / 2
        if _bs(S, K, t, m, call) < price:
            a = m
        else:
            b = m
    return m


def _read_skew(u, T, S):
    """{"atm", "skew"} of coin u's options at time T with the coin at S, or None without enough prices."""
    d = datetime.fromtimestamp(T, timezone.utc)
    exp = d.replace(hour=12, minute=0, second=0, microsecond=0)
    if d >= exp - timedelta(hours=2):
        exp += timedelta(days=1)
    t = (exp.timestamp() - T) / 31557600
    seen = {}

    def iv(typ, k):
        if (typ, k) not in seen:
            got = bt._candles("MARK:" + bt.option_symbol(u, typ, k, exp), T - H1, T)
            ok = [x for x in got if T - H1 <= x + bt.BAR <= T and got[x]]
            seen[(typ, k)] = _iv(S, k, t, got[max(ok)], typ == "C") if ok else None
        return seen[(typ, k)]

    kc = bt.first_listed_strike(u, S, 1, lambda k: iv("C", k) is not None)
    kp = bt.first_listed_strike(u, S, -1, lambda k: iv("P", k) is not None)
    if kc is None or kp is None:
        return None
    atm = (iv("C", kc) + iv("P", kp)) / 2
    w = atm * t ** .5

    def wing(typ, sg):
        ks = bt.strike_candidates(u, S, S * math.exp(2.5 * w)) if sg > 0 else \
            bt.strike_candidates(u, S * math.exp(-2.5 * w), S)
        ks.sort(key=lambda k: abs(sg * math.log(k / S) - w))
        return next((iv(typ, k) for k in ks[:14] if iv(typ, k) is not None), None)

    up, down = wing("C", 1), wing("P", -1)
    return {"atm": round(atm, 5), "skew": round((up - down) / atm, 5)} if up and down else None


def skew_at(symbol, T, S):
    """_read_skew of BTCUSD / ETHUSD, kept on disk (a result for good, no prices only once they are a day old)."""
    u, path = SKEW_COINS[symbol], os.path.join(CACHE, "skew.json")
    key = f"{u}|{int(T)}"
    with _skew_lock:
        if _skew_mem["d"] is None:
            try:
                with open(path) as f:
                    _skew_mem["d"] = json.load(f)
            except Exception:
                _skew_mem["d"] = {}
        if key in _skew_mem["d"]:
            return _skew_mem["d"][key]
    got = _read_skew(u, T, S)
    if got is not None or time.time() - T > 86400:
        with _skew_lock:
            _skew_mem["d"][key] = got
            try:
                os.makedirs(CACHE, exist_ok=True)
                tmp = f"{path}.{os.getpid()}.tmp"
                with open(tmp, "w") as f:
                    json.dump(_skew_mem["d"], f)
                os.replace(tmp, path)
            except Exception:
                pass                     # only means it is read again next time
    return got


def skew_ok(sig, got):
    return got is None or (1 if sig["side"] == "BUY" else -1) * (got["skew"] - SKEW_MID) > 0


# ---------------------------------------------------------------- candles
_candle_lock = {}
_candle_guard = threading.Lock()


def _frame(df):
    df = df.copy()
    df["t"] = (pd.to_datetime(df["datetime"], utc=True) - pd.Timestamp("1970-01-01", tz="UTC")) // pd.Timedelta(seconds=1)
    return df[["t", "open", "high", "low", "close"]].astype({"t": "int64"}).reset_index(drop=True)


def candles(symbol, res, a, b):
    """Closed candles of `symbol` ("1h" / "4h") starting in [a, b), kept on disk: only what is missing is fetched."""
    sec, now = {"1h": H1, "4h": H4}[res], int(time.time())
    b = min(b, now)
    path = os.path.join(CACHE, "candles", f"{symbol}_{res}.pkl")
    with _candle_guard:
        lock = _candle_lock.setdefault((symbol, res), threading.Lock())
    with lock:
        try:
            with open(path, "rb") as f:
                have = pickle.load(f)
        except Exception:
            have = None
        if have is None or a < have["from"] or have["to"] < b:
            if have is None or have["to"] < a or b < have["from"]:       # nothing, or a gap between: read it all
                df, lo, hi = _frame(fdr.fetch_candles_range(symbol, res, a, b)), a, b
            else:
                parts, lo, hi = [have["df"]], min(a, have["from"]), max(b, have["to"])
                if a < have["from"]:
                    parts.insert(0, _frame(fdr.fetch_candles_range(symbol, res, a, have["from"])))
                if have["to"] < b:                                       # the last candles again
                    parts.append(_frame(fdr.fetch_candles_range(symbol, res, have["to"] - 3 * sec, b)))
                df = pd.concat(parts).drop_duplicates("t", keep="last").sort_values("t").reset_index(drop=True)
            df = df[df["t"] + sec <= now].reset_index(drop=True)
            # the newest candle is not out yet: read it again next time
            if len(df) and hi > now - H4 and hi - (int(df["t"].iloc[-1]) + sec) >= sec:
                hi = max(lo, int(df["t"].iloc[-1]) + sec)
            have = {"from": lo, "to": hi, "df": df}
            tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
            try:
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(tmp, "wb") as f:
                    pickle.dump(have, f)
                os.replace(tmp, path)
            except OSError:              # another process has the file open: only means it is fetched again next time
                try:
                    os.remove(tmp)
                except OSError:
                    pass
    df = have["df"]
    return df[(df["t"] >= a) & (df["t"] + sec <= b)].reset_index(drop=True)


# ---------------------------------------------------------------- one coin
def simulate(symbol, sig, rows, i1):
    """The trade of `sig` entered at the close of 1H candle i1 and followed to its end (or to the last candle:
    exit_reason "OPEN"). None when market_entry refuses it. r: after fees, per unit risked."""
    st, _ = setup_at(sig, sig["price"])
    if st is None:
        return None
    t = {"symbol": symbol, "pattern": sig["pattern"], "entry_bar": i1, **st, "current_sl": st["sl"], "remaining": 1.0,
         "targets_hit": 0, "exits": []}
    end = i1
    for j in range(i1 + 1, len(rows)):
        end = j
        if sc.step_exits(t, rows[j], j, rows[j]["t"] + H1, hold_bars=HOLD_HOURS):
            break
    else:
        sc._exit_part(t, "OPEN", rows[-1]["close"], t["remaining"], rows[-1]["t"] + H1)
        sc._finish(t, rows[-1]["t"] + H1, end - i1, True)
    return result(t, sig["T"], rows[end]["t"] + H1)


def result(t, entry_T, exit_T):
    dist, sg = abs(t["entry_price"] - t["sl"]), 1 if t["side"] == "BUY" else -1
    fee_r = trade_fees(1 / dist, t["entry_price"], t["exits"], symbol=t["symbol"])
    t.update(T=int(entry_T), exit_T=int(exit_T), fee_r=fee_r, stop_pct=100 * dist / t["entry_price"],
             gross_r=sg * (t["exit_price"] - t["entry_price"]) / dist)
    t["r"] = t["gross_r"] - fee_r
    return t


def free_again(exit_T):
    """The earliest candle close a coin may enter at after a trade that ended at exit_T."""
    return math.ceil(exit_T / H1) * H1 + H1


def symbol_trades(symbol, s, a, b, d4=None, d1=None):
    """(trades, filtered signals, first candle) of one coin entered in [a, b)."""
    d4 = candles(symbol, "4h", a - WARM_BARS * H4, b) if d4 is None else d4
    d1 = candles(symbol, "1h", a - (WARM_ADX if s["use_adx"] else WARM_1H) * H1, b) if d1 is None else d1
    if not len(d4) or not len(d1):
        return [], [], None
    rows, strength = d1.to_dict("records"), adx(d1) if s["use_adx"] else None
    at = {r["t"] + H1: i for i, r in enumerate(rows)}
    first = int(np.searchsorted(d4["t"].to_numpy(), a - H4))
    out, filtered, busy, entries = [], [], 0, []
    for sig in signals(d4, first):
        if not (a <= sig["T"] < b) or not s[sig["pattern"]] or sig["T"] not in at:
            continue
        if s["retest"]:
            k = find_retest(sig, rows, at[sig["T"]])[1]
            if k is None:
                continue
            sig = retest_signal(sig, rows[k])
            if sig["T"] >= b:
                continue
        entries.append(sig)
    entries.sort(key=lambda x: x["T"])      # stable: of two breaks confirmed by one candle, the older first
    for sig in entries:
        if sig["T"] < busy:
            continue
        got, power = None, float(strength[at[sig["T"]]]) if s["use_adx"] else None
        if power is not None and power <= s["adx_min"]:
            filtered.append({"symbol": symbol, **{k: sig[k] for k in ("T", "side", "pattern", "price")},
                             "skew": None, "adx": round(power, 1), "reason": "The 1-hour trend is too weak (ADX)."})
            continue
        if s["use_skew"] and symbol in SKEW_COINS:
            broke = sig.get("break_T", sig["T"])            # the option chain is read at the break
            got = skew_at(symbol, broke, rows[at[broke]]["close"])
            if not skew_ok(sig, got):
                filtered.append({"symbol": symbol, **{k: sig[k] for k in ("T", "side", "pattern", "price")},
                                 "skew": got["skew"], "reason": "The option chain leans the other way."})
                continue
        t = simulate(symbol, sig, rows, at[sig["T"]])
        if t is None:
            continue
        t["skew"], t["adx"] = got["skew"] if got else None, power
        t["break_T"], t["level"] = sig.get("break_T"), sig["level"]
        t["extra_cost_r"] = setup_cost(sig, t["entry_price"], s["extra_cost_r"])
        out.append(t)
        busy = free_again(t["exit_T"])
    return out, filtered, int(d4["t"].iloc[0])


# ---------------------------------------------------------------- the backtest
RUN_LOCK = threading.Lock()


def _day(t):
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%d")


def _iso(t):
    return datetime.fromtimestamp(t, timezone.utc).isoformat()


def span(from_date, to_date):
    """[a, b) unix of the UTC days from..to, b at most now."""
    f, t = (datetime.strptime(x, "%Y-%m-%d").replace(tzinfo=timezone.utc) for x in (from_date, to_date))
    return int(f.timestamp()), min(int(t.timestamp()) + 86400, int(time.time()))


def select_trades(from_date, to_date, settings=None, progress=None, workers=4):
    """(trades in entry order, filtered signals, settings, {symbol: first candle}): in R, not sized yet. r is after fees
    and extra_cost_r. A trade still running at the end has exit_reason "OPEN"."""
    s = clean_settings(settings or {})
    a, b = span(from_date, to_date)
    done, lock, trades, filtered, since = [0], threading.Lock(), [], [], {}

    def one(sym):
        got = symbol_trades(sym, s, a, b)
        with lock:
            done[0] += 1
            if progress:
                progress(done[0], len(s["symbols"]))
        return sym, got

    with ThreadPoolExecutor(max(1, int(workers))) as ex:
        for sym, (tr, fl, first) in ex.map(one, s["symbols"]):
            trades += tr
            filtered += fl
            since[sym] = first
    for t in trades:
        t["r"] -= t["extra_cost_r"]
    trades.sort(key=lambda t: (t["T"], SYMBOLS.index(t["symbol"])))
    filtered.sort(key=lambda x: x["T"])
    return trades, filtered, s, since


def is_open(t):
    return t["exit_reason"] == "OPEN"


def trade_row(t, risk_usd, extra_cost_r, sized_from):
    """A sized trade as the reports list it."""
    return {"day": _day(t["exit_T"]), "symbol": t["symbol"], "underlying": coin(t["symbol"]), "side": t["side"],
            "pattern": t["pattern"], "pattern_name": PATTERNS[t["pattern"]], "entry_time": _iso(t["T"]),
            "break_time": _iso(t["break_T"]) if t.get("break_T") else None, "level": t.get("level"),
            "exit_time": _iso(t["exit_T"]), "entry_price": t["entry_price"], "exit_price": t["exit_price"],
            "sl": t["sl"], "t1": t["t1"], "t2": t["t2"], "t3": t["t3"], "targets_hit": t["targets_hit"],
            "reason": t["exit_reason"], "final_exit": t["final_exit"], "stop_pct": round(t["stop_pct"], 3),
            "skew": t.get("skew"), "adx": None if t.get("adx") is None else round(t["adx"], 1), "r": round(t["r"], 4), "risk_usd": risk_usd, "sized_from": sized_from,
            "notional_usd": risk_usd / (t["stop_pct"] / 100), "fees_usd": risk_usd * t["fee_r"],
            "spread_usd": risk_usd * t.get("extra_cost_r", extra_cost_r), "pnl_usd": risk_usd * t["r"], "win": t["r"] > 0}


def run_backtest(from_date, to_date, settings=None, progress=None, workers=4):
    trades, filtered, s, since = select_trades(from_date, to_date, settings, progress, workers)
    return report(trades, filtered, s, since, from_date, to_date)


def _block(rows):
    pn = [t["pnl_usd"] for t in rows]
    gain, loss = sum(x for x in pn if x > 0), -sum(x for x in pn if x < 0)
    wins = sum(1 for t in rows if t["win"])
    return {"trades": len(rows), "wins": wins, "win_rate": round(100 * wins / len(rows), 1) if rows else None,
            "profit_factor": round(gain / loss, 2) if loss else None, "pnl": round(sum(pn), 2),
            "avg_r": round(sum(t["r"] for t in rows) / len(rows), 3) if rows else None,
            "fees": round(sum(t["fees_usd"] for t in rows), 2)}


def report(trades, filtered, s, since, from_date, to_date):
    """Each trade is sized from the balance of the trades closed by its entry and booked when it ends. Trades still
    running at the end are listed apart and not counted."""
    start = bal = peak = float(s["capital_usd"])
    dd, months, out, running, waiting = 0.0, {}, [], [], []
    curve = [{"time": _iso(span(from_date, to_date)[0]), "equity": round(bal, 2)}]
    most_open, most_used = 0, 0.0

    def book(until):
        nonlocal bal, peak, dd
        waiting.sort(key=lambda x: x[0])
        while waiting and waiting[0][0] <= until:
            T, row = waiting.pop(0)
            m = months.setdefault(row["day"][:7], {"month": row["day"][:7], "start": bal, "rows": []})
            bal += row["pnl_usd"]
            row["balance_after"] = bal
            m["rows"].append(row)
            m["end"] = bal
            out.append(row)
            peak = max(peak, bal)
            dd = max(dd, (peak - bal) / peak)
            curve.append({"time": row["exit_time"], "equity": round(bal, 2)})

    for t in trades:
        book(t["T"])
        row = trade_row(t, max(bal, 0.0) * s["risk_pct"] / 100, s["extra_cost_r"], bal)
        (running if is_open(t) else waiting).append(row if is_open(t) else (t["exit_T"], row))
        held = [x[1] for x in waiting] + running
        most_open = max(most_open, len(held))
        most_used = max(most_used, sum(x["notional_usd"] for x in held) / bal if bal > 0 else 0)
    book(float("inf"))
    rows = [{"month": k, **{x: v for x, v in _block(m["rows"]).items()}, "balance_start": round(m["start"], 2),
             "balance_end": round(m["end"], 2),
             "return_pct": round(100 * (m["end"] / m["start"] - 1), 2) if m["start"] > 0 else None}
            for k, m in sorted(months.items())]
    rets = [m["return_pct"] for m in rows if m["return_pct"] is not None]
    a = span(from_date, to_date)[0]
    summary = {**_block(out), "from_date": from_date, "to_date": to_date, "start_capital": start,
               "end_capital": round(bal, 2), "net_profit": round(bal - start, 2),
               "total_return_pct": round(100 * (bal / start - 1), 2), "max_drawdown_pct": round(100 * dd, 2),
               "months": len(rows), "losing_months": sum(1 for x in rets if x < 0),
               "worst_month_pct": min(rets, default=None), "best_month_pct": max(rets, default=None),
               "extra_costs": round(sum(t["spread_usd"] for t in out), 2), "filtered_by_options": sum(1 for x in filtered if x.get("adx") is None),
               "filtered_by_adx": sum(1 for x in filtered if x.get("adx") is not None),
               "most_open": most_open, "most_leverage": round(most_used, 1),
               "open_trades": len(running), "open_pnl": round(sum(t["pnl_usd"] for t in running), 2),
               "stopped": sum(1 for t in out if t["reason"] == "SL"),
               "reached_t1": sum(1 for t in out if t["targets_hit"] >= 1)}
    late = {k: _day(v) for k, v in since.items() if v is not None and v > a - (WARM_BARS - 20) * H4}
    return {"summary": summary, "settings": s, "months": rows,
            "by_symbol": [{"symbol": x, "coin": coin(x), "from_day": late.get(x), **_block([t for t in out if t["symbol"] == x])}
                          for x in s["symbols"]],
            "by_pattern": [{"pattern": p, "name": n, **_block([t for t in out if t["pattern"] == p])}
                           for p, n in PATTERNS.items() if s[p]],
            "by_side": [{"side": x, **_block([t for t in out if t["side"] == x])} for x in ("BUY", "SELL")],
            "equity_curve": curve, "trades": out, "open_trades": running,
            "filtered": [{**x, "time": _iso(x["T"]), "coin": coin(x["symbol"]), "pattern_name": PATTERNS[x["pattern"]]}
                         for x in filtered]}
