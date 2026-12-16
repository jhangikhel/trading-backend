"""Adjustment study for Daily Premium (real Delta 5-minute marks).

Base trade = daily_premium_bt rules (trend-side credit spread, TP 70% of the
open credit, settle at 12:00 UTC). Optional adjustments, each at most once:
  add_profit : kept >= 50% of the first credit -> also sell the opposite spread
  roll_loss  : price within 0.25 x EM_t of the short strike -> close it, sell the
               same side again 1.0 x EM_t from the price
  add_loss   : buy-back cost >= 1.5 x credit -> also sell the opposite spread
  pyramid    : kept >= 50% -> sell a second same-side spread 1.0 x EM_t away
EM_t = entry expected move x sqrt(time left / time left at entry).
Take profit on the whole position: open cost <= 30% of the open credit.
Result per coin; r = P&L / max loss of the FIRST spread (sizing basis).
"""
import math
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import daily_premium_bt as bt

D0, D1 = datetime(2025, 12, 2, tzinfo=timezone.utc), datetime(2026, 12, 15, tzinfo=timezone.utc)
DAYS = [D0 + timedelta(days=i) for i in range((D1 - D0).days + 1)]
BAR = bt.BAR


def _open(d, u, typ, target, em_t, t, spot, w):
    step = bt.STEP[u]
    ks, a = d.first_listed(typ, target, +1 if typ == "C" else -1, t)
    if ks is None:
        return None
    kl, b = d.first_listed(typ, ks + (1 if typ == "C" else -1) * max(step, w * em_t), +1 if typ == "C" else -1, t)
    if kl is None:
        return None
    ps, pl = a[t], b[t]
    credit = (ps - bt.half_spread(u, ps)) - (pl + bt.half_spread(u, pl))
    fees = bt.fee(spot, ps) + bt.fee(spot, pl)
    if credit <= 0:
        return None
    return {"typ": typ, "ks": ks, "kl": kl, "a": a, "b": b, "credit": credit, "fees": fees,
            "width": abs(kl - ks), "opened": t}


def _cost(u, sp_, t, spot):
    ps, pl = sp_["a"].get(t), sp_["b"].get(t)
    if ps is None or pl is None:
        return None
    return (ps + bt.half_spread(u, ps)) - max(pl - bt.half_spread(u, pl), 0.0), bt.fee(spot, ps) + bt.fee(spot, pl)


def _settle(sp_, s):
    k = sp_["ks"]
    v = (s - k) if sp_["typ"] == "C" else (k - s)
    return max(0.0, min(sp_["width"], v))


def simulate(u, day, hour, adj, base=None):
    s = {**bt.DEFAULTS, **(base or {}), "entry_hour_utc": hour}
    first = bt.simulate_day(u, day, s)          # reuses the exact entry rules
    if "skip" in first:
        return first
    d = bt.Day(u, day)
    try:
        sp = d.spot()
        te = d.t0 + hour * 3600
        texp = d.texp
        em0 = first["expected_move"]
        typ0 = first["sides"]
        ks0 = first["short_put"] if typ0 == "P" else first["short_call"]
        kl0 = first["long_put"] if typ0 == "P" else first["long_call"]
        a0, b0 = d.option(typ0, ks0, te), d.option(typ0, kl0, te)
        pos = [{"typ": typ0, "ks": ks0, "kl": kl0, "a": a0, "b": b0, "credit": first["credit"],
                "fees": first["fees"], "width": abs(kl0 - ks0), "opened": te}]
        first_maxloss = first["max_loss"]
        realized, done, events = 0.0, set(), []
        exit_t, reason = texp, "EXPIRY"
        for t in range(te + BAR, texp, BAR):
            spot = sp.get(t)
            if spot is None:
                continue
            cf = [_cost(u, p, t, spot) for p in pos]
            if any(c is None for c in cf):
                continue
            costs = [c + f for c, f in cf]                 # buy-back incl. closing fees
            open_credit = sum(p["credit"] for p in pos)
            # take profit on the whole open position (same test as the engine: before closing fees)
            if sum(c for c, f in cf) <= (1 - s["tp"]) * open_credit:
                realized += sum(p["credit"] - p["fees"] for p in pos) - sum(costs)
                pos, exit_t, reason = [], t + BAR, "TAKE_PROFIT"
                break
            frac_left = math.sqrt(max(texp - t, BAR) / max(texp - te, BAR))
            em_t = em0 * frac_left
            p0 = pos[0]
            kept = 1 - cf[0][0] / p0["credit"] if p0["credit"] else 0
            opp = "C" if p0["typ"] == "P" else "P"
            if "add_profit" in adj and "add_profit" not in done and kept >= 0.5:
                tgt = spot + em_t * s["k"] if opp == "C" else spot - em_t * s["k"]
                n = _open(d, u, opp, tgt, em_t, t, spot, s["w"])
                done.add("add_profit")
                if n:
                    pos.append(n); events.append(("add_profit", t))
            if "pyramid" in adj and "pyramid" not in done and kept >= 0.5:
                tgt = spot - em_t * s["k"] if p0["typ"] == "P" else spot + em_t * s["k"]
                n = _open(d, u, p0["typ"], tgt, em_t, t, spot, s["w"])
                done.add("pyramid")
                if n:
                    pos.append(n); events.append(("pyramid", t))
            dist = (spot - p0["ks"]) if p0["typ"] == "P" else (p0["ks"] - spot)
            if "roll_loss" in adj and "roll_loss" not in done and dist <= 0.25 * em_t:
                tgt = spot - em_t * s["k"] if p0["typ"] == "P" else spot + em_t * s["k"]
                n = _open(d, u, p0["typ"], tgt, em_t, t, spot, s["w"])
                done.add("roll_loss")
                if n:
                    realized += p0["credit"] - p0["fees"] - costs[0]
                    pos[0] = n; events.append(("roll_loss", t))
            if "add_loss" in adj and "add_loss" not in done and cf[0][0] >= 1.5 * p0["credit"]:
                tgt = spot + em_t * s["k"] if opp == "C" else spot - em_t * s["k"]
                n = _open(d, u, opp, tgt, em_t, t, spot, s["w"])
                done.add("add_loss")
                if n:
                    pos.append(n); events.append(("add_loss", t))
        if pos:
            settle = sp.get(texp - BAR, first["settle"])
            realized += sum(p["credit"] - p["fees"] - _settle(p, settle) for p in pos)
        pnl = realized
        return {**{k: v for k, v in first.items() if k != "path"}, "pnl": pnl, "r": pnl / first_maxloss,
                "reason": reason, "exit_time": bt._iso(exit_t), "events": events, "entry_hour": hour}
    finally:
        d.save()


def run(adj, base=None):
    s = {**bt.DEFAULTS, **(base or {})}
    jobs = [(u, dd, h) for dd in DAYS for u in s["underlyings"] for h in s["entry_hours_utc"]]

    def one(j):
        try:
            return simulate(j[0], j[1], j[2], adj, base)
        except Exception as e:
            return {"skip": str(e)}
    with ThreadPoolExecutor(6) as ex:
        out = [r for r in ex.map(one, jobs) if "skip" not in r]
    return bt.one_at_a_time(out)


if __name__ == "__main__":
    import random
    import numpy as np
    combos = [(), ("add_profit",), ("roll_loss",), ("add_loss",), ("pyramid",),
              ("add_profit", "roll_loss"), ("add_profit", "add_loss"), ("add_profit", "pyramid"),
              ("add_profit", "roll_loss", "add_loss", "pyramid")]
    for adj in combos:
        tr = run(set(adj))
        line = f"{'+'.join(adj) or 'none (now)':42}"
        r = np.array([t["r"] for t in tr])
        line += f" n {len(tr)} win {100 * (r > 0).mean():.1f}% pf {r[r > 0].sum() / -r[r < 0].sum():.2f} worst r {r.min():.2f}"
        for risk in (5.0, 8.0, 11.0):
            sm = bt._report(tr, [], {"risk_pct": risk}, ["BTC", "ETH"], 1000.0, "a", "b")["summary"]
            line += f" | {risk:g}%: ${sm['end_capital']:,.0f} ({sm['total_return_pct']:+.0f}%) dd {sm['max_drawdown_pct']:.0f}%"
        ev = {}
        for t in tr:
            for e, _ in t.get("events", []):
                ev[e] = ev.get(e, 0) + 1
        print(line, "| events", ev, flush=True)
