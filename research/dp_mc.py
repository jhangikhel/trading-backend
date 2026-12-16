"""Tail risk of candidate combos: worst day / week, and Monte Carlo of the
drawdown when trading days come in a random order (2000 shuffles)."""
import os, sys, random, json
from concurrent.futures import ProcessPoolExecutor
import numpy as np
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import dp_opt, dp_combo
import daily_premium_bt as bt

CANDS = [((2, 4, 5, 6, 7), "1", 11.0), ((2, 4, 5, 6, 7), "1", 12.0), ((2, 3, 4, 5, 7), "1", 13.0), ((2, 3, 4, 5, 6, 7), "1", 10.5),
         ((2, 3, 5, 6, 7), "1", 10.5)] if os.environ.get("FIVE") else [((2, 6), "1", 13.0), ((2, 6), "1", 9.0), ((2, 3), "i", 12.5), ((2, 3), "i", 8.0),
         ((2, 4, 6), "1", 12.5), ((2, 3, 4, 6), "1", 10.0), ((2, 3, 4, 6), "1", 7.0)]

if __name__ == "__main__":
    hours = sorted({h for c in CANDS for h in c[0]})
    configs = [dict(dp_combo.BASE, entry_hour_utc=h, underlyings=["BTC", "ETH"]) for h in hours]
    with ProcessPoolExecutor(6) as ex:
        per = {g["entry_hour_utc"]: tr for g, tr in ex.map(dp_opt.trades_for, configs)}
    rng = random.Random(7)
    for combo, mode, risk in CANDS:
        allt = [dict(t, stream=h) for h in combo for t in per[h]]
        tr = dp_combo.one_at_a_time(allt) if mode == "1" else allt
        # daily return multipliers (same sizing as bt._report: risk% of day-start equity per trade)
        days = {}
        for t in tr:
            cv = bt.CONTRACT_VALUE[t["underlying"]]
            days.setdefault(t["day"], 0.0)
            days[t["day"]] += risk / 100 * t["r"]   # pnl / equity = risk * (pnl / max_loss)
        keys = sorted(days)
        dr = np.array([days[k] for k in keys])
        eq = np.cumprod(1 + dr)
        dd = (1 - eq / np.maximum.accumulate(eq)).max()
        week = max((np.prod(1 + dr[i:i + 7]) - 1) for i in range(len(dr) - 6))
        worst_week = min((np.prod(1 + dr[i:i + 7]) - 1) for i in range(len(dr) - 6))
        mcs = []
        for _ in range(2000):
            x = dr.copy(); rng.shuffle(x)
            e = np.cumprod(1 + x); mcs.append((1 - e / np.maximum.accumulate(e)).max())
        mcs = np.array(mcs)
        print(f"{str(combo):13} {'1-at-a-time' if mode == '1' else 'independent'} risk {risk:4.1f}% | year {100 * (eq[-1] - 1):6.0f}% dd {100 * dd:4.1f}% | "
              f"worst day {100 * dr.min():5.1f}% worst week {100 * worst_week:5.1f}% | shuffled dd median {100 * np.median(mcs):4.1f}% "
              f"p90 {100 * np.percentile(mcs, 90):4.1f}% P(dd>30%) {100 * (mcs > 0.30).mean():4.1f}% P(dd>50%) {100 * (mcs > 0.5).mean():4.1f}%", flush=True)
