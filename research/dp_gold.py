"""Gold (XAUT) as a third coin, Sep 2026 - Dec 2026 (its option history)."""
import os, sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import numpy as np
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import daily_premium_bt as bt

D0, D1 = datetime(2026, 9, 1, tzinfo=timezone.utc), datetime(2026, 12, 15, tzinfo=timezone.utc)
DAYS = [D0 + timedelta(days=i) for i in range((D1 - D0).days + 1)]


def trades(coins, over=None):
    s = {**bt.DEFAULTS, **(over or {})}
    jobs = [(u, d, h) for d in DAYS for u in coins for h in s["entry_hours_utc"]]
    def one(j):
        u, d, h = j
        try:
            r = bt.simulate_day(u, d, {**s, "entry_hour_utc": h})
        except Exception as e:
            return {"skip": str(e)}
        if "skip" not in r:
            r["entry_hour"] = h
        return r
    with ThreadPoolExecutor(6) as ex:
        return [r for r in ex.map(one, jobs) if "skip" not in r]


def summary(tr, coins):
    tr = bt.max_per_day(bt.one_at_a_time(tr), 5)
    sm = bt._report(tr, [], {**bt.DEFAULTS, "risk_pct": 11.0}, coins, 1000.0, "2026-09-01", "2026-12-15")["summary"]
    return tr, sm


if __name__ == "__main__":
    be = trades(["BTC", "ETH"])
    _, sm = summary(be, ["BTC", "ETH"])
    print(f"BTC+ETH (now)              n {sm['trades']} win {sm['win_rate']} pf {sm['profit_factor']} $1000 -> ${sm['end_capital']:,.0f} ({sm['total_return_pct']:+.0f}%) dd {sm['max_drawdown_pct']}%", flush=True)
    for w in (0.5, 0.75):
        g = trades(["XAUT"], {"w": w})
        r = np.array([t["r"] for t in g])
        pf = r[r > 0].sum() / -r[r < 0].sum() if (r < 0).any() else float("inf")
        print(f"Gold alone (w {w})          n {len(g)} win {100 * (r > 0).mean():.1f} pf {pf:.2f}", flush=True)
        tr, sm = summary(be + g, ["BTC", "ETH", "XAUT"])
        print(f"BTC+ETH+Gold (w {w}), max 5/day n {sm['trades']} win {sm['win_rate']} pf {sm['profit_factor']} $1000 -> ${sm['end_capital']:,.0f} ({sm['total_return_pct']:+.0f}%) dd {sm['max_drawdown_pct']}%", flush=True)
