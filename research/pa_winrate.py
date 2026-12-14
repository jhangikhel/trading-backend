"""
How can Price Action reach a higher win rate WITH T1 >= 1.5R kept?
(win = the trade ends with a profit after fees)

For every Price Action signal (live settings, live-style fill = market at the
confirmation bar's close, the real engine) over the data:
  1. frontier   share of trades that reach +x R before the stop
                (a bar touching both is counted as the stop first)
  2. profit-lock variants: once the trade has been +trigger R (at a bar
     close... conservative: from the next bar), the stop moves to entry +
     lock R; T1/T2/T3 and the 65/25/10 exits unchanged, breakeven after T1,
     72h time exit. Win %, avg R, total R, PF, max drawdown in R, after fees.
  3. segments   win % and total R of the baseline by setup / symbol / run past
                the level / 4H ADX / volatility / hour - which filters could
                lift the win rate (chosen on SELECT, checked on VERIFY)
Run from the repo root:
  python research/pa_winrate.py DATA_DIR VERIFY_FROM LAST_DAY
"""
import os
import sys
from concurrent.futures import ProcessPoolExecutor

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

import strategy_core as sc  # noqa: E402
from research.meta_label import Recorder, stats  # noqa: E402
from smc import SMC  # noqa: E402
from strategy_pa import PriceAction  # noqa: E402

KIND = os.environ.get("WINRATE_STRATEGY", "pa")   # "pa" (Price Action, live options except the lock) or "smc"


def base_strategy():
    """The strategy to diagnose, WITHOUT a profit lock (the lock variants are replayed here)."""
    if KIND == "smc":
        return SMC()
    return PriceAction(options=("adx",))

SYMBOLS = ["BTCUSD", "ETHUSD", "SOLUSD", "XAUTUSD", "SLVONUSD"]
TAKER, MAKER = 0.0005, 0.0002
SPLITS = (0.65, 0.25, 0.10)
FRONTIER = (0.3, 0.5, 0.8, 1.0, 1.25, 1.5)
LOCKS = [(None, None)] + [(trig, 0.1) for trig in (0.6, 0.8, 1.0, 1.2)] + [(0.8, 0.25), (1.0, 0.3)]


def _sim(job):
    symbol, data_dir = job
    df_1h = pd.read_csv(os.path.join(data_dir, f"{symbol}_1h.csv"), parse_dates=["datetime"])
    df_4h = pd.read_csv(os.path.join(data_dir, f"{symbol}_4h.csv"), parse_dates=["datetime"])
    trades = sc.simulate_symbol(Recorder(base_strategy()), symbol, df_1h, df_4h)[0]
    h, l, c = (df_1h[k].to_numpy(float) for k in ("high", "low", "close"))
    out = []
    for t in trades:
        if t["exit_reason"] == "OPEN" or not t.get("_f"):
            continue
        ts = pd.Timestamp(t["entry_time"])
        out.append({**t["_f"],          # features first: their signed "side" must not replace BUY/SELL
                    "symbol": symbol, "entry_time": ts, "hour": ts.hour, "side": t["side"],
                    "entry": t["entry_price"], "sl": t["sl"], "t1": t["t1"], "t2": t["t2"], "t3": t["t3"],
                    "bias": t.get("bias") or "", "tier": t.get("confluence_tier"),
                    "path": (h[t["entry_bar"] + 1:t["entry_bar"] + 1 + sc.MAX_HOLD_BARS],
                             l[t["entry_bar"] + 1:t["entry_bar"] + 1 + sc.MAX_HOLD_BARS],
                             c[t["entry_bar"] + 1:t["entry_bar"] + 1 + sc.MAX_HOLD_BARS])})
    return out


def replay(t, trig=None, lock=None):
    """Exit replay in R after fees (same rules as the engine + optional profit lock)."""
    buy = t["side"] == "BUY"
    e, risk = t["entry"], abs(t["entry"] - t["sl"])
    R = lambda px: (px - e) / risk if buy else (e - px) / risk  # noqa: E731
    stop, remaining, hit, gross, fee = t["sl"], 1.0, 0, 0.0, e * TAKER / risk
    targets = (t["t1"], t["t2"], t["t3"])
    best = 0.0
    hs, ls, cs = t["path"]
    for k in range(len(hs)):
        hi, lo = hs[k], ls[k]
        if (lo <= stop) if buy else (hi >= stop):                 # stop first (conservative)
            gross += remaining * R(stop)
            fee += remaining * stop * TAKER / risk
            remaining = 0.0
            break
        while hit < 3 and remaining > 1e-12 and ((hi >= targets[hit]) if buy else (lo <= targets[hit])):
            part = SPLITS[hit] if hit < 2 else remaining
            gross += part * R(targets[hit])
            fee += part * targets[hit] * MAKER / risk
            remaining -= part
            hit += 1
            new = e if hit == 1 else targets[0]                   # breakeven after T1, T1 after T2
            stop = max(stop, new) if buy else min(stop, new)
        if remaining <= 1e-12:
            break
        best = max(best, R(hi if buy else lo))
        if trig is not None and hit == 0 and best >= trig:       # profit lock, active from the next bar
            new = e + (lock * risk if buy else -lock * risk)
            stop = max(stop, new) if buy else min(stop, new)
    if remaining > 1e-12:                                        # 72h time exit at the last close
        gross += remaining * R(cs[-1])
        fee += remaining * cs[-1] * TAKER / risk
    return gross - fee


def reached(t, x):
    d = 1 if t["side"] == "BUY" else -1
    e, risk = t["entry"], abs(t["entry"] - t["sl"])
    hs, ls, _ = t["path"]
    for k in range(len(hs)):
        adverse = (ls[k] <= t["sl"]) if d > 0 else (hs[k] >= t["sl"])
        if adverse:
            return False
        if (hs[k] - e if d > 0 else e - ls[k]) / risk >= x:
            return True
    return False


def main():
    data_dir, verify_from, last_day = sys.argv[1:4]
    with ProcessPoolExecutor(max_workers=os.cpu_count() or 2) as pool:
        trades = [t for part in pool.map(_sim, [(s, data_dir) for s in SYMBOLS]) for t in part]
    end = pd.Timestamp(last_day + " 23:59", tz="UTC")
    trades = sorted((t for t in trades if t["entry_time"] <= end), key=lambda t: t["entry_time"])
    vf = pd.Timestamp(verify_from, tz="UTC")
    periods = {"SELECT": [t for t in trades if t["entry_time"] < vf], "VERIFY": [t for t in trades if t["entry_time"] >= vf]}
    for name, ts in periods.items():
        print(f"\n===== {name}: {len(ts)} {KIND.upper()} trades =====")
        print("  frontier (reach +x R before the stop): " +
              ", ".join(f"{x}R {np.mean([reached(t, x) for t in ts]) * 100:.0f}%" for x in FRONTIER))
        for trig, lock in LOCKS:
            r = [replay(t, trig, lock) for t in ts]
            label = "baseline (stop to BE after T1)" if trig is None else f"lock +{lock}R after +{trig}R"
            print(f"  {label:32s} {stats(r)}")
    base = pd.DataFrame([{**{k: v for k, v in t.items() if k != "path"}, "r": replay(t)} for t in trades])
    base["period"] = np.where(base["entry_time"] < vf, "SELECT", "VERIFY")
    base["setup"] = np.where(base["bias"].str.contains("RANGE"), "range fade", "trend")
    base["run_past"] = pd.cut(base["run_past_atr"], [-9, 0.25, 0.5, 1.0, 99], labels=["<=0.25", "0.25-0.5", "0.5-1", ">1"])
    base["adx_4h"] = pd.cut(base["adx4h"], [0, 20, 25, 35, 100], labels=["<20", "20-25", "25-35", ">35"])
    base["atr_pct_q"] = pd.qcut(base["atr_pct"], 3, labels=["low vol", "mid vol", "high vol"])
    base["session"] = pd.cut(base["hour"], [-1, 6, 12, 18, 23], labels=["00-07", "07-13", "13-19", "19-24"])
    for col in ("setup", "symbol", "run_past", "adx_4h", "atr_pct_q", "session", "tier"):
        print(f"\n  by {col}:")
        for v, g in base.groupby(col, observed=True):
            s_, v_ = g[g.period == "SELECT"]["r"], g[g.period == "VERIFY"]["r"]
            print(f"    {str(v):22s} SELECT {stats(s_)['trades']:>3} trades {stats(s_)['win']:>5}% win {stats(s_)['totalR']:>7}R"
                  f" | VERIFY {stats(v_)['trades']:>3} trades {stats(v_)['win']:>5}% win {stats(v_)['totalR']:>7}R")


if __name__ == "__main__":
    main()
