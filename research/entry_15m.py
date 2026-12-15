"""
1-hour vs 15-minute entry confirmation (same plans, same exits, live-style
market fills, fees), Price Action and SMC on their current default settings.
Run from the repo root:  python research/entry_15m.py DATA_DIR_WITH_15M VERIFY_FROM LAST_DAY
"""
import os
import sys
from concurrent.futures import ProcessPoolExecutor

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pandas as pd  # noqa: E402

import strategy_core as sc  # noqa: E402
from research.meta_label import stats  # noqa: E402
from smc import SMC  # noqa: E402
from strategy_pa import PriceAction  # noqa: E402
from trade_rules import trade_fees  # noqa: E402

SYMBOLS = ["BTCUSD", "ETHUSD", "SOLUSD", "XAUTUSD", "SLVONUSD"]


def run(job):
    kind, tf, symbol, d = job
    s = PriceAction() if kind == "pa" else SMC()
    s.entry_tf = tf
    df1 = pd.read_csv(f"{d}/{symbol}_1h.csv", parse_dates=["datetime"])
    df4 = pd.read_csv(f"{d}/{symbol}_4h.csv", parse_dates=["datetime"])
    df15 = pd.read_csv(f"{d}/{symbol}_15m.csv", parse_dates=["datetime"]) if tf == "15m" else None
    out = []
    for t in sc.simulate_symbol(s, symbol, df1, df4, df15)[0]:
        if t["exit_reason"] == "OPEN":
            continue
        e, risk = t["entry_price"], abs(t["entry_price"] - t["sl"])
        dd = 1 if t["side"] == "BUY" else -1
        gross = sum(x["fraction"] * (x["price"] - e) * dd for x in t["exits"])
        r = (gross - trade_fees(1.0, e, t["exits"])) / risk
        out.append((pd.Timestamp(t["entry_time"]), r, t["exit_reason"], risk / e * 100))
    return kind, tf, out


def main():
    d, verify_from, last_day = sys.argv[1:4]
    jobs = [(k, tf, s, d) for k in ("pa", "smc") for tf in ("1h", "15m") for s in SYMBOLS]
    with ProcessPoolExecutor(os.cpu_count() or 2) as pool:
        res = list(pool.map(run, jobs))
    vf, end = pd.Timestamp(verify_from, tz="UTC"), pd.Timestamp(last_day + " 23:59", tz="UTC")
    for k in ("pa", "smc"):
        for tf in ("1h", "15m"):
            tr = sorted(x for kk, t, xs in res if kk == k and t == tf for x in xs if x[0] <= end)
            for name, sel in (("Jan-Oct", lambda x: x[0] < vf), ("Nov-Dec", lambda x: x[0] >= vf)):
                sub = [x for x in tr if sel(x)]
                stop_pct = sum(x[3] for x in sub) / len(sub) if sub else 0
                print(f"{k.upper():4s} {tf:4s} {name} {stats([x[1] for x in sub])}  avg stop {stop_pct:.2f}%", flush=True)


if __name__ == "__main__":
    main()
