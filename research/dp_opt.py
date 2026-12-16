"""Best return with max drawdown <= DD_CAP: for each setting (cache only), the
largest risk % whose 1-year drawdown stays under the cap."""
import os, sys, pickle, itertools, json
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime, timedelta, timezone
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import daily_premium_bt as bt
DD_CAP = float(os.environ.get("DD_CAP", "30"))
D0, D1 = datetime(2025, 12, 2, tzinfo=timezone.utc), datetime(2026, 12, 15, tzinfo=timezone.utc)
DAYS = [D0 + timedelta(days=i) for i in range((D1 - D0).days + 1)]


def _offline(*a, **k):
    raise RuntimeError("not cached")


def trades_for(g):
    bt._candles = _offline
    s = {**bt.DEFAULTS, **g}
    out = []
    for d in DAYS:
        for u in s["underlyings"]:
            try:
                r = bt.simulate_day(u, d, s)
            except Exception:
                continue
            if "skip" not in r:
                out.append(r)
    return g, out


def best_risk(trades, unders):
    best = None
    for risk in [x / 2 for x in range(2, 101)]:
        rep = bt._report(trades, [], {"risk_pct": risk}, unders, 1000.0, "2025-12-02", "2026-12-15")
        s = rep["summary"]
        if s["max_drawdown_pct"] > DD_CAP:
            break
        best = (risk, s)
    return best


if __name__ == "__main__":
    grid = json.loads(os.environ["GRID"]) if "GRID" in os.environ else [
        dict(entry_hour_utc=6, em_source="straddle", k=k, w=w, tp=tp, sides="trend", trend_hours=th, underlyings=["BTC", "ETH"])
        for k in (0.75, 1.0, 1.25, 1.5) for w in (1.0, 1.5, 2.0) for tp in (0.5, 0.6, 0.7, 0.8, 0.9) for th in (24, 72)]
    rows = []
    with ProcessPoolExecutor(6) as ex:
        for g, tr in ex.map(trades_for, grid):
            b = best_risk(tr, g["underlyings"])
            if b:
                risk, s = b
                rows.append((s["total_return_pct"], risk, g, s["trades"], s["win_rate"], s["profit_factor"], s["max_drawdown_pct"], s["avg_month_pct"], s["losing_months"]))
    rows.sort(key=lambda r: -r[0])
    for r in rows[:25]:
        g = r[2]
        print(f"ret {r[0]:7.1f}%  risk {r[1]:4.1f}%  k{g['k']} w{g['w']} tp{g['tp']} th{g['trend_hours']} h{g['entry_hour_utc']} | n {r[3]} win {r[4]} pf {r[5]} dd {r[6]} avgM {r[7]} losingM {r[8]}")
