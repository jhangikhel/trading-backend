"""Entry-time study: same-day and overnight entries (hours relative to 00:00
UTC of the expiry day; -12 = 12:00 UTC the day before = 24 h to expiry)."""
import os, sys, pickle
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import daily_premium_bt as bt

HOURS = [int(x) for x in os.environ.get("HOURS", "-12,0,3,8,10,-6,6").split(",")]
GRID = [dict(entry_hour_utc=h, em_source="straddle", k=k, w=w, tp=tp, sides=sd, trend_hours=24)
        for h in HOURS for sd in ("trend", "both") for k in (1.0, 0.75, 1.25, 1.5) for w in (1.0, 1.5) for tp in (0.7, 0.5)]
if os.environ.get("ONLY_BASE"):
    GRID = [dict(entry_hour_utc=h, em_source="straddle", k=1.0, w=1.0, tp=0.7, sides="trend", trend_hours=24) for h in HOURS]
OUT = os.path.join(bt.CACHE, "grid2.pkl")

if __name__ == "__main__":
    d0 = datetime(2025, 12, 2, tzinfo=timezone.utc)
    days = [d0 + timedelta(days=i) for i in range((datetime(2026, 12, 15, tzinfo=timezone.utc) - d0).days + 1)]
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
