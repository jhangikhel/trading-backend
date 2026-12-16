"""Stage 2: 1H-signal intraday strategies, exits on 15m bars.

Entry: 'mkt' = next 15m open (+slip, taker) | 'lim' = limit at close -/+ LIM*ATR1H,
valid for the next 4 15m bars, filled only if price trades THROUGH it (maker).
Exits: stop SL*ATR1H; first target TP1 (R); optional scale-out: SCALE fraction
at TP1 then stop -> entry+0.05R and the rest targets TP2 (R); time exit at
MAXH hours or UTC day end (flat overnight). Same-bar stop+target = stop.
Fees: entry taker (mkt) / maker (lim); targets maker; stop/time taker.
"""
import os, sys, itertools, pickle
from concurrent.futures import ProcessPoolExecutor
import numpy as np, pandas as pd
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from intraday_edge import frame
from intraday_study import SPLIT
from trade_rules import TAKER_FEE, MAKER_FEE

D = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "data_backtest", "intraday")
SLIP = 0.0002
SUFFIX = os.environ.get("SUFFIX", "")


def m15(sym):
    d = pd.read_csv(os.path.join(D, f"{sym}_15m{SUFFIX}.csv"))
    d.index = pd.to_datetime(d.time, unit="s", utc=True)
    return d[["open", "high", "low", "close"]].astype(float).iloc[:-1]


def enrich(sym):
    f = frame(sym)  # 1H features, index = bar OPEN time; fwd cols unused
    b = m15(sym).resample("1h").agg({"open": "first", "high": "max", "low": "min", "close": "last"}).dropna()
    from intraday_study import atr
    f["atr"] = atr(b).reindex(f.index)
    f["close"] = b.close.reindex(f.index)
    f["sig_time"] = f.index + pd.Timedelta("1h")  # known at bar close
    return f


def entries(f, fam, p):
    up4, dn4 = f.h4slope > 0, f.h4slope < 0
    if fam == "TREND_PB":   # 4H trend + 1H RSI(2) washout against it
        L = up4 & (f.rsi2 < p); S = dn4 & (f.rsi2 > 100 - p)
    elif fam == "FADE4":    # big 4h move -> fade (p = ATRs)
        L = f.ret4 < -p; S = f.ret4 > p
    elif fam == "FADE4_T":  # fade only when it is a pullback in the 4H trend
        L = up4 & (f.ret4 < -p); S = dn4 & (f.ret4 > p)
    elif fam == "PDBRK":    # first close beyond previous day high/low, with 4H trend (p unused)
        L = up4 & (f.vs_pdh > 0) & (f.vs_pdh.shift() <= 0); S = dn4 & (f.vs_pdl < 0) & (f.vs_pdl.shift() >= 0)
    elif fam == "WICK_T":   # rejection wick in trend direction (p = min wick in ATR)
        L = up4 & (f.wick_dn > p) & (f.body > 0); S = dn4 & (f.wick_up > p) & (f.body < 0)
    elif fam == "BB_T":     # Bollinger stretch against the 4H trend
        L = up4 & (f.bbz < -p); S = dn4 & (f.bbz > p)
    side = np.where(L, 1, np.where(S, -1, 0))
    s = f.loc[side != 0, ["sig_time", "atr", "close", "hour", "dow"]].copy(); s["side"] = side[side != 0]
    return s.dropna()


def _first(mask):
    if not len(mask):
        return 10 ** 9
    k = mask.argmax()
    return k if len(mask) and mask[k] else 10 ** 9


def simulate(sig, m, mode, lim, sl, tp1, scale, tp2, maxh, hours=None):
    t = m.index.values.astype("datetime64[ns]")
    o, h, l, c = (m[k].to_numpy() for k in ("open", "high", "low", "close"))
    st = sig.sig_time.dt.tz_convert(None).values.astype("datetime64[ns]")
    idx = np.searchsorted(t, st)
    dayend = np.searchsorted(t, (sig.sig_time.dt.floor("D") + pd.Timedelta(days=1)).dt.tz_convert(None).values.astype("datetime64[ns]"))
    S, A, C, HR = sig.side.to_numpy(), sig.atr.to_numpy(), sig.close.to_numpy(), (sig.sig_time.dt.hour.to_numpy())
    out, busy = [], np.datetime64("1970-01-01", "ns")
    for n in range(len(sig)):
        if st[n] < busy or idx[n] >= len(t):
            continue
        if hours is not None and HR[n] not in hours:
            continue
        i, side, a = idx[n], S[n], A[n]
        if not (a > 0):
            continue
        end = min(len(t), i + maxh * 4, dayend[n])
        if end - i < 2:
            continue
        if mode == "mkt":
            entry, efee, j0 = o[i] * (1 + SLIP * side), TAKER_FEE, i
        else:
            px = C[n] - side * lim * a
            w = min(end, i + 4)
            hit = _first((l[i:w] < px) if side > 0 else (h[i:w] > px))
            if hit >= 10 ** 9:
                continue
            entry, efee, j0 = px, MAKER_FEE, i + hit
        risk = sl * a
        stop, t1, t2 = entry - side * risk, entry + side * tp1 * risk, entry + side * tp2 * risk
        H, L = h[j0:end], l[j0:end]
        adv, fav = (L, H) if side > 0 else (-H, -L)
        # fill bar: for limit fills, only the stop can be hit in the fill bar (conservative)
        ks = _first(adv <= side * stop)
        kt = _first(fav >= side * t1)
        if mode == "lim" and kt == 0:
            kt = 1 + _first(fav[1:] >= side * t1) if len(fav) > 1 else 10 ** 9
        legs = []  # (fraction, price, fee)
        if ks <= kt and ks < 10 ** 9:
            legs.append((1.0, stop, TAKER_FEE)); k_end = ks
        elif kt < 10 ** 9:
            if scale >= 1:
                legs.append((1.0, t1, MAKER_FEE)); k_end = kt
            else:
                legs.append((scale, t1, MAKER_FEE))
                be = entry + side * 0.05 * risk
                rest_adv, rest_fav = adv[kt + 1:], fav[kt + 1:]
                k2s, k2t = _first(rest_adv <= side * be), _first(rest_fav >= side * t2)
                if k2s <= k2t and k2s < 10 ** 9:
                    legs.append((1 - scale, be, TAKER_FEE)); k_end = kt + 1 + k2s
                elif k2t < 10 ** 9:
                    legs.append((1 - scale, t2, MAKER_FEE)); k_end = kt + 1 + k2t
                else:
                    legs.append((1 - scale, c[end - 1], TAKER_FEE)); k_end = end - 1 - j0
        else:
            legs.append((1.0, c[end - 1], TAKER_FEE)); k_end = end - 1 - j0
        pnl = sum(fr * (side * (px - entry) - entry * efee - px * fe) for fr, px, fe in legs)
        r = pnl / risk
        reason = "SL" if ks <= kt and ks < 10 ** 9 else ("TP" if kt < 10 ** 9 else "TIME")
        xt = t[min(j0 + k_end, len(t) - 1)] + np.timedelta64(15, "m")
        out.append((pd.Timestamp(st[n], tz="UTC"), int(side), r, risk / entry, reason, pd.Timestamp(xt, tz="UTC")))
        busy = xt
    return out


def stats(tr):
    if not tr:
        return dict(n=0, win=0.0, pf=0.0, R=0.0, dd=0.0, exp=0.0)
    r = np.array([x[2] for x in tr])
    eq = np.cumsum(r); dd = (np.maximum.accumulate(np.concatenate([[0], eq]))[1:] - eq).max()
    g, ls = r[r > 0].sum(), -r[r < 0].sum()
    return dict(n=len(r), win=round(100 * (r > 0).mean(), 1), pf=round(g / ls, 2) if ls else 99.0,
                R=round(r.sum(), 1), dd=round(dd, 1), exp=round(r.mean(), 3))


FAMS = {"TREND_PB": [5, 10, 20], "FADE4": [2, 3], "FADE4_T": [1.5, 2.5], "PDBRK": [0],
        "WICK_T": [0.5, 1.0], "BB_T": [1.5, 2.0]}
ENTRY = [("mkt", 0)] + [("lim", x) for x in (0.2, 0.4)]
EXIT = [(sl, tp1, sc, tp2, mh) for sl in (1.0, 1.5, 2.0) for (tp1, sc, tp2) in
        [(0.5, 1, 0), (0.75, 1, 0), (1.0, 1, 0), (0.5, 0.5, 1.5), (0.6, 0.6, 2.0), (1.0, 0.5, 2.0)]
        for mh in (6, 12, 24)]

_cache = {}


def run_task(task):
    sym, fam, p = task
    if sym not in _cache:
        _cache[sym] = (enrich(sym), m15(sym))
    f, m = _cache[sym]
    s = entries(f, fam, p)
    res = {}
    for (mode, lim), ex in itertools.product(ENTRY, EXIT):
        res[(fam, p, mode, lim) + ex] = [x + (sym,) for x in simulate(s, m, mode, lim, *ex)]
    return res


if __name__ == "__main__":
    syms = os.environ.get("SYMS", "BTCUSD,ETHUSD,SOLUSD,XAUTUSD,SLVONUSD").split(",")
    tasks = [(s, fam, p) for s in syms for fam, ps in FAMS.items() for p in ps]
    allres = {}
    with ProcessPoolExecutor(8) as ex:
        for r in ex.map(run_task, tasks):
            for k, v in r.items(): allres.setdefault(k, []).extend(v)
    tag = os.environ.get("TAG", "v2")
    pickle.dump(allres, open(os.path.join(D, f"{tag}.pkl"), "wb"))
    split = pd.Timestamp(os.environ.get("SPLIT", str(SPLIT.date())), tz="UTC")
    rows = []
    for k, tr in allres.items():
        tr = sorted(tr, key=lambda x: x[0])
        a = stats([x for x in tr if x[0] < split]); b = stats([x for x in tr if x[0] >= split])
        rows.append(dict(cfg=k, **{"t_" + x: y for x, y in a.items()}, **{"v_" + x: y for x, y in b.items()}))
    df = pd.DataFrame(rows)
    df.to_pickle(os.path.join(D, f"{tag}_table.pkl"))
    pd.set_option("display.width", 260); pd.set_option("display.max_rows", 200)
    ok = df[(df.t_n >= 60) & (df.t_pf > 1.05) & (df.v_pf > 1.0) & (df.t_win >= 60) & (df.v_win >= 60)]
    print("passing both periods:", len(ok))
    print(ok.sort_values("t_exp", ascending=False).head(40).to_string())
    print(df.sort_values("t_exp", ascending=False).head(15).to_string())
