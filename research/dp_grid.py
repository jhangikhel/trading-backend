"""Unbiased re-study with the production engine (daily_premium_bt): every
listed strike is available. Stores every trade so filters can be applied after."""
import os, sys, pickle, itertools
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import daily_premium_bt as bt

GRID = [dict(em_source=e, k=k, w=w, tp=tp, entry_hour_utc=h)
        for h in (6, 2, 9) for e in ("realized", "straddle") for k in (0.75, 1.0, 1.25, 1.5, 2.0)
        for w in (1.0, 1.5, 2.0) for tp in (0.5, 0.7)]
OUT = os.path.join(bt.CACHE, "grid.pkl")

if __name__ == "__main__":
    d0 = datetime(2025, 12, 1, tzinfo=timezone.utc)
    days = [d0 + timedelta(days=i) for i in range(380)]
    days = [d for d in days if d < datetime(2026, 12, 16, tzinfo=timezone.utc)]
    res = pickle.load(open(OUT, "rb")) if os.path.exists(OUT) else {}
    for gi, g in enumerate(GRID):
        key = tuple(sorted(g.items()))
        if key in res:
            continue
        s = {**bt.DEFAULTS, **g}
        jobs = [(u, d) for d in days for u in ("BTC", "ETH")]
        def one(j):
            try:
                return j, bt.simulate_day(j[0], j[1], s)
            except Exception as e:
                return j, {"skip": f"error {e}"}
        with ThreadPoolExecutor(6) as ex:
            res[key] = dict(ex.map(one, jobs))
        pickle.dump(res, open(OUT, "wb"))
        n = sum(1 for r in res[key].values() if "skip" not in r)
        print(gi, g, "trades", n, flush=True)
    print("DONE", flush=True)
