"""Intraday strategy study (15m signals, 5m exit simulation).

Fill model (live-like): signal on a closed 15m bar -> market entry at the next
5m bar's open plus SLIP; exits on 5m bars; a 5m bar touching both stop and
target counts as the stop. Fees: taker entry/stop/time, maker target.
Tune = Dec 2025..Aug 2026, Verify = Sep..Dec 2026.
"""
import os, sys, itertools
import numpy as np, pandas as pd
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from fetch_data_range import DATA_BACKTEST_ROOT, SYMBOLS
from trade_rules import TAKER_FEE, MAKER_FEE

D = os.path.join(DATA_BACKTEST_ROOT, "intraday")
SLIP = 0.0002
SPLIT = pd.Timestamp("2026-09-01", tz="UTC")


def load(sym, res):
    df = pd.read_csv(os.path.join(D, f"{sym}_{res}.csv"))
    df["dt"] = pd.to_datetime(df["time"], unit="s", utc=True)
    return df.set_index("dt")[["open", "high", "low", "close", "volume"]].astype(float)


def rsi(c, n):
    d = c.diff()
    up = d.clip(lower=0).ewm(alpha=1 / n, adjust=False).mean()
    dn = (-d.clip(upper=0)).ewm(alpha=1 / n, adjust=False).mean()
    return 100 - 100 / (1 + up / dn.replace(0, np.nan))


def atr(df, n=14):
    pc = df["close"].shift()
    tr = pd.concat([df["high"] - df["low"], (df["high"] - pc).abs(), (df["low"] - pc).abs()], axis=1).max(axis=1)
    return tr.ewm(alpha=1 / n, adjust=False).mean()


def adx(df, n=14):
    h, l = df["high"], df["low"]
    up, dn = h.diff(), -l.diff()
    pdm = np.where((up > dn) & (up > 0), up, 0.0)
    mdm = np.where((dn > up) & (dn > 0), dn, 0.0)
    a = atr(df, n)
    pdi = 100 * pd.Series(pdm, df.index).ewm(alpha=1 / n, adjust=False).mean() / a
    mdi = 100 * pd.Series(mdm, df.index).ewm(alpha=1 / n, adjust=False).mean() / a
    dx = 100 * (pdi - mdi).abs() / (pdi + mdi).replace(0, np.nan)
    return dx.ewm(alpha=1 / n, adjust=False).mean()


def features(sym, tf="15m"):
    m15 = load(sym, "15m")
    step = pd.Timedelta(tf)
    f = m15.copy() if tf == "15m" else m15.resample(tf, label="left", closed="left").agg(
        {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"}).dropna()
    c = f["close"]
    f["atr"] = atr(f)
    f["rsi2"] = rsi(c, 2)
    f["rsi14"] = rsi(c, 14)
    mid = c.rolling(20).mean(); sd = c.rolling(20).std()
    f["bbz"] = (c - mid) / sd
    f["ema20"] = c.ewm(span=20, adjust=False).mean()
    # 1H trend from closed 1H bars only (shifted so a 15m bar sees the last finished hour)
    h1 = m15.resample("1h", label="left", closed="left").agg({"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"}).dropna()
    h1["e50"] = h1["close"].ewm(span=50, adjust=False).mean()
    h1["e200"] = h1["close"].ewm(span=200, adjust=False).mean()
    h1["adx"] = adx(h1)
    h1["slope"] = h1["e50"].diff(5)
    h1.index = h1.index + pd.Timedelta(hours=1)  # a 1H bar is known at its close
    f.index = f.index + step  # a row is indexed by its close time
    for k in ("e50", "e200", "adx", "slope"):
        f["h_" + k] = h1[k].reindex(f.index, method="ffill")
    # daily VWAP (UTC day), anchored, plus deviation in ATR
    tp = (f["high"] + f["low"] + f["close"]) / 3
    day = (f.index - step).floor("D")
    pv = (tp * f["volume"]).groupby(day).cumsum(); vv = f["volume"].groupby(day).cumsum()
    f["vwap"] = pv / vv.replace(0, np.nan)
    f["vdev"] = (c - f["vwap"]) / f["atr"]
    f["hour"] = (f.index - step).hour
    f["hh20"] = f["high"].rolling(20).max().shift(1)
    f["ll20"] = f["low"].rolling(20).min().shift(1)
    # opening ranges (UTC): London 07-08, New York 13-14; known from 08:00 / 14:00
    op = f.index - step
    for name, h0 in (("lon", 7), ("ny", 13)):
        inr = (op.hour == h0)
        g = op.floor("D")
        hi = f["high"].where(inr).groupby(g).transform("max")
        lo = f["low"].where(inr).groupby(g).transform("min")
        f[name + "_hi"], f[name + "_lo"] = hi, lo
        f[name + "_win"] = (op.hour >= h0 + 1) & (op.hour < h0 + 4)
    return f


def _first(mask):
    k = mask.argmax()
    return k if mask[k] else 10 ** 9


def simulate(sig, m5, sl_atr, tp_r, max_bars, be_at=None, eod=True):
    """sig: DataFrame (index = signal close time) with side (+1/-1), atr.
    Returns list of trades (R net of fees). Same rules as a bar loop:
    stop checked before target in each 5m bar; break-even (+0.1R) applies
    from the bar after the trigger."""
    t5 = m5.index.values.astype("datetime64[ns]")
    o, h, l, c = (m5[k].to_numpy() for k in ("open", "high", "low", "close"))
    ts_arr = sig.index.tz_convert(None).values.astype("datetime64[ns]")
    idx = np.searchsorted(t5, ts_arr)
    ok = (idx < len(t5))
    ok[ok] &= t5[idx[ok]] == ts_arr[ok]
    day_end = (sig.index.floor("D") + pd.Timedelta(days=1)).tz_convert(None).values.astype("datetime64[ns]")
    eidx = np.searchsorted(t5, day_end)
    sides, atrs = sig["side"].to_numpy(), sig["atr"].to_numpy()
    out, busy = [], np.datetime64("1970-01-01", "ns")
    for n in np.flatnonzero(ok):
        if ts_arr[n] < busy:
            continue
        i, side = idx[n], sides[n]
        entry = o[i] * (1 + SLIP * side)
        risk = sl_atr * atrs[n]
        if not (risk > 0):
            continue
        stop, tgt = entry - side * risk, entry + side * risk * tp_r
        end = min(len(t5), i + max_bars, eidx[n] if eod else 10 ** 12)
        if end <= i:
            continue
        H, L = h[i:end], l[i:end]
        adv, fav = (L, H) if side > 0 else (-H, -L)   # adverse/favourable in "long" terms
        st, tg = side * stop, side * tgt
        ks, kt = _first(adv <= st), _first(fav >= tg)
        reason = "TIME"; k = end - i - 1; px = c[end - 1]
        if be_at:
            kb = _first(fav >= side * (entry + side * risk * be_at))
            if kb < min(ks, kt) and kb + 1 < end - i:
                st2 = side * (entry + side * risk * 0.1)
                ks2 = kb + 1 + _first(adv[kb + 1:] <= st2)
                if ks2 <= kt:
                    ks, stop = ks2, entry + side * risk * 0.1
        if ks <= kt and ks < 10 ** 9:
            k, px, reason = ks, stop, ("SL" if side * (stop - entry) < 0 else "BE")
        elif kt < 10 ** 9:
            k, px, reason = kt, tgt, "TP"
        fee = entry * TAKER_FEE + px * (MAKER_FEE if reason == "TP" else TAKER_FEE)
        pnl = side * (px - entry) - fee
        xt = t5[i + k] + np.timedelta64(5, "m")
        out.append({"time": pd.Timestamp(ts_arr[n], tz="UTC"), "side": int(side), "entry": entry, "exit": px,
                    "reason": reason, "r": pnl / risk, "risk_pct": risk / entry, "exit_time": pd.Timestamp(xt, tz="UTC")})
        busy = xt
    return out


def stats(tr):
    if not tr:
        return dict(n=0, win=0, pf=0, R=0, dd=0)
    r = np.array([t["r"] for t in tr])
    eq = np.cumsum(r); dd = (np.maximum.accumulate(np.concatenate([[0], eq]))[1:] - eq).max()
    g, ls = r[r > 0].sum(), -r[r < 0].sum()
    return dict(n=len(r), win=round(100 * (r > 0).mean(), 1), pf=round(g / ls, 2) if ls else 99, R=round(r.sum(), 1), dd=round(dd, 1))
