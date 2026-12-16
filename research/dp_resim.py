"""Re-price finished dp_grid settings from the cache only (no downloads), with
the current cost model in daily_premium_bt. SPREAD_MULT env for stress."""
import os, sys, pickle
from concurrent.futures import ProcessPoolExecutor
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import daily_premium_bt as bt

def _offline(*a, **k):
    raise RuntimeError("not cached")

def work(args):
    key, days = args
    bt._candles = _offline
    bt.SPREAD_MULT = float(os.environ.get("SPREAD_MULT", "1"))
    import json
    s = {**bt.DEFAULTS, **dict(key), **json.loads(os.environ.get("EXTRA", "{}"))}
    out = {}
    for (u, d) in days:
        try:
            out[(u, d)] = bt.simulate_day(u, d, s)
        except Exception as e:
            out[(u, d)] = {"skip": f"error {e}"}
    return key, out

if __name__ == "__main__":
    grid = pickle.load(open(os.path.join(bt.CACHE, "grid.pkl"), "rb"))
    tag = os.environ.get("TAG", "resim")
    path = os.path.join(bt.CACHE, f"{tag}.pkl")
    res = pickle.load(open(path, "rb")) if os.path.exists(path) else {}
    todo = [(k, list(v.keys())) for k, v in grid.items() if k not in res]
    with ProcessPoolExecutor(6) as ex:
        for k, out in ex.map(work, todo):
            res[k] = out
    pickle.dump(res, open(path, "wb"))
    print("resimulated", len(todo), "total", len(res))
