"""Grid over intraday signal families x exit settings; prints tune/verify stats."""
import os, sys, itertools, pickle
from concurrent.futures import ProcessPoolExecutor
import numpy as np, pandas as pd
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from intraday_study import features, load, simulate, stats, SPLIT, SYMBOLS


def signals(f, fam, p):
    up = (f.h_e50 > f.h_e200) & (f.h_slope > 0)
    dn = (f.h_e50 < f.h_e200) & (f.h_slope < 0)
    if fam == "PB":      # trend pullback, RSI(2) extreme against trend
        L = up & (f.rsi2 < p); S = dn & (f.rsi2 > 100 - p)
    elif fam == "PBA":   # same, strong trend only
        L = up & (f.rsi2 < p) & (f.h_adx > 25); S = dn & (f.rsi2 > 100 - p) & (f.h_adx > 25)
    elif fam == "VW":    # stretched from VWAP in a quiet market, fade back
        quiet = f.h_adx < 20
        L = quiet & (f.vdev < -p) & (f.close > f.open); S = quiet & (f.vdev > p) & (f.close < f.open)
    elif fam == "BB":    # Bollinger 2.5 sd fade, any regime, reversal bar
        L = (f.bbz < -p) & (f.close > f.open); S = (f.bbz > p) & (f.close < f.open)
    elif fam == "CONT":  # short-term momentum with the 1H trend
        L = up & (f.rsi2 > 100 - p); S = dn & (f.rsi2 < p)
    elif fam == "BRK":   # 20-bar breakout with the 1H trend (p = min 1H ADX)
        L = up & (f.close > f.hh20) & (f.h_adx > p); S = dn & (f.close < f.ll20) & (f.h_adx > p)
    elif fam in ("ORB_lon", "ORB_ny"):  # opening-range breakout, first close outside the range
        k = fam[4:]
        hi, lo, win = f[k + "_hi"], f[k + "_lo"], f[k + "_win"]
        rng_ok = (hi - lo) < p * f.atr * (4 if f.index.freq is None else 1)
        L = win & (f.close > hi) & (f.close.shift() <= hi) & rng_ok
        S = win & (f.close < lo) & (f.close.shift() >= lo) & rng_ok
        if "trend" in str(p): pass
    elif fam == "PBV":   # trend pullback to below VWAP
        L = up & (f.vdev < -p); S = dn & (f.vdev > p)
    side = np.where(L, 1, np.where(S, -1, 0))
    s = f.loc[side != 0, ["atr"]].copy(); s["side"] = side[side != 0]
    return s.dropna()


FAMS = {"PB": [10], "CONT": [5, 10], "BRK": [0, 25], "ORB_lon": [2, 99], "ORB_ny": [2, 99],
        "VW": [1.5, 2.5], "BB": [2.0, 2.5], "PBV": [1.0, 2.0]}
TF = os.environ.get("TF", "15m")
EXITS = list(itertools.product([1.0, 1.5, 2.0, 3.0], [0.5, 0.75, 1.0], [48, 144], [None, 0.6]))


_cache = {}


def _data(sym):
    if sym not in _cache:
        _cache[sym] = (features(sym, TF).iloc[:-1], load(sym, "5m"))
    return _cache[sym]


def run_task(task):
    sym, fam, p = task
    f, m5 = _data(sym)
    s = signals(f, fam, p)
    res = {}
    for ex in EXITS:
        tr = simulate(s, m5, *ex)
        for t in tr: t["sym"] = sym
        res[(fam, p) + ex] = tr
    return res


if __name__ == "__main__":
    allres = {}
    syms = sys.argv[1].split(",") if len(sys.argv) > 1 else SYMBOLS
    tasks = [(s, fam, p) for s in syms for fam, ps in FAMS.items() for p in ps]
    with ProcessPoolExecutor(8) as ex:
        for r in ex.map(run_task, tasks):
            for k, v in r.items(): allres.setdefault(k, []).extend(v)
    pickle.dump(allres, open(os.path.join(os.path.dirname(__file__), "..", "data_backtest", "intraday", f"grid_{TF}.pkl"), "wb"))
    rows = []
    for k, tr in allres.items():
        a = stats([t for t in tr if t["time"] < SPLIT]); b = stats([t for t in tr if t["time"] >= SPLIT])
        rows.append(dict(cfg=k, **{"t_" + x: y for x, y in a.items()}, **{"v_" + x: y for x, y in b.items()}))
    df = pd.DataFrame(rows)
    pd.set_option("display.width", 250); pd.set_option("display.max_rows", 200)
    good = df[(df.t_pf > 1.0) & (df.t_n >= 40)].sort_values("t_pf", ascending=False)
    print(good.head(60).to_string())
    print("\nbest by tune R:\n", df.sort_values("t_R", ascending=False).head(20).to_string())
