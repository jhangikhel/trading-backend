"""Smaller stop-loss study, 5 entries a day, one trade per coin at a time:
  A) narrower protection (W 0.5 / 0.75 / 1.0)
  B) stop-loss at sl_x x credit, sized on the max loss or on the stop
Best return with 1-year drawdown <= 30%, plus 2000-shuffle drawdown risk."""
import os, sys, random
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import numpy as np
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import daily_premium_bt as bt

D0, D1 = datetime(2025, 12, 2, tzinfo=timezone.utc), datetime(2026, 12, 15, tzinfo=timezone.utc)
DAYS = [D0 + timedelta(days=i) for i in range((D1 - D0).days + 1)]
VARIANTS = [("now (W1.0, no stop)", {}),
            ("A: W 0.75", {"w": 0.75}), ("A: W 0.5", {"w": 0.5})] + \
           [(f"B: stop {x}x credit", {"sl_x": x}) for x in (1.5, 2.0, 3.0, 4.0)] + \
           [(f"B: stop {x}x, sized on stop", {"sl_x": x, "size_on_stop": True}) for x in (2.0, 3.0, 4.0)]


def trades(over):
    s = {**bt.DEFAULTS, **over}
    jobs = [(u, d, h) for d in DAYS for u in s["underlyings"] for h in s["entry_hours_utc"]]
    def one(j):
        u, d, h = j
        try:
            r = bt.simulate_day(u, d, {**s, "entry_hour_utc": h})
            r["entry_hour"] = h
            return r
        except Exception as e:
            return {"skip": str(e)}
    with ThreadPoolExecutor(6) as ex:
        out = [r for r in ex.map(one, jobs) if "skip" not in r]
    return bt.one_at_a_time(out)


def best(tr):
    b = None
    for risk in [x / 2 for x in range(2, 121)]:
        sm = bt._report(tr, [], {"risk_pct": risk}, ["BTC", "ETH"], 1000.0, "a", "b")["summary"]
        if sm["max_drawdown_pct"] > 30: break
        b = (risk, sm)
    return b


def mc(tr, risk, n=2000):
    days = {}
    for t in tr:
        days[t["day"]] = days.get(t["day"], 0.0) + risk / 100 * t["r"]
    dr = np.array([days[k] for k in sorted(days)])
    rng = random.Random(7); dds = []
    for _ in range(n):
        x = dr.copy(); rng.shuffle(x); e = np.cumprod(1 + x)
        dds.append((1 - e / np.maximum.accumulate(e)).max())
    return float(np.median(dds)), float((np.array(dds) > 0.30).mean()), float(dr.min())


if __name__ == "__main__":
    for name, over in VARIANTS:
        tr = trades(over)
        b = best(tr)
        if not b:
            print(name, "no risk level keeps drawdown <= 30%", flush=True); continue
        risk, sm = b
        med, p30, worst = mc(tr, risk)
        stops = sum(1 for t in tr if t["reason"] == "STOP_LOSS")
        print(f"{name:32} risk {risk:5.1f}% | year {sm['total_return_pct']:7.0f}% dd {sm['max_drawdown_pct']:4.1f}% "
              f"win {sm['win_rate']} pf {sm['profit_factor']} n {sm['trades']} stops {stops} avgM {sm['avg_month_pct']} "
              f"| shuffled dd median {100*med:4.1f}% P(dd>30%) {100*p30:4.1f}% worst day {100*worst:5.1f}%", flush=True)
