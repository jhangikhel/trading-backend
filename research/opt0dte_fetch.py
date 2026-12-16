"""Fetch 5m MARK candles for same-day (12:00 UTC) expiring options, a strike
ladder +-7% around 00:00 UTC spot, 00:00..12:05 UTC, every day.
Output: data_backtest/intraday/opt0dte_<U>/<YYYY-MM-DD>.pkl (dict symbol -> DataFrame)."""
import os, sys, time, pickle
from datetime import datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor
import pandas as pd, requests

B = "https://api.india.delta.exchange/v2"
U = os.environ.get("U", "BTC")
STEP = {"BTC": 200, "ETH": 10}[U]
D = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "data_backtest", "intraday")
OUT = os.path.join(D, f"opt0dte_{U}"); os.makedirs(OUT, exist_ok=True)
sess = requests.Session()


def get(sym, a, b):
    for k in range(5):
        try:
            x = sess.get(f"{B}/history/candles", params={"resolution": "5m", "symbol": sym, "start": a, "end": b}, timeout=30).json()
            return x.get("result") or []
        except Exception:
            time.sleep(2 + 3 * k)
    return []


def spot_at(t):
    r = get(f"{U}USD", t, t + 600)
    return r[-1]["open"] if r else None


def day(d):
    path = os.path.join(OUT, d.strftime("%Y-%m-%d") + ".pkl")
    if os.path.exists(path):
        return d, "cached"
    t0 = int(d.timestamp()); t1 = t0 + 12 * 3600 + 300
    s = spot_at(t0)
    if not s:
        return d, "no spot"
    tag = d.strftime("%d%m%y")
    lo, hi = int(s * 0.93 // STEP * STEP), int(s * 1.07 // STEP * STEP) + STEP
    syms = [f"C-{U}-{k}-{tag}" for k in range(lo, hi + 1, STEP) if k >= s * 0.99] + \
           [f"P-{U}-{k}-{tag}" for k in range(lo, hi + 1, STEP) if k <= s * 1.01]
    res = {"spot0": s}
    for sym in syms:
        r = get("MARK:" + sym, t0, t1)
        if r:
            df = pd.DataFrame(r).drop_duplicates("time").sort_values("time")
            res[sym] = df.set_index("time")["close"].astype(float)
        time.sleep(0.03)
    pickle.dump(res, open(path, "wb"))
    return d, len(res) - 1


if __name__ == "__main__":
    start = datetime(2025, 12, 1, tzinfo=timezone.utc)
    days = [start + timedelta(days=i) for i in range((datetime(2026, 12, 15, tzinfo=timezone.utc) - start).days + 1)]
    with ThreadPoolExecutor(4) as ex:
        for d, n in ex.map(day, days):
            if d.day == 1 or n in ("no spot",) or (isinstance(n, int) and n < 10):
                print(d.date(), n, flush=True)
    print("DONE", flush=True)
