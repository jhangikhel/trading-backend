"""Extra trade study: BUY a same-day option (call above the 24-hour average,
put below) whose price is ~TARGET_USD (BTC; ETH scaled by the ETH/BTC price),
stop-loss when its price halves, take profit at 2x / 1.5x / none, else expiry.
Fills: buy at mark + half spread, sell at mark - half spread, Delta fees.
Sizing basis (size_loss): the loss at the stop. r = P&L / size_loss."""
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import daily_premium_bt as bt

D0, D1 = datetime(2025, 12, 2, tzinfo=timezone.utc), datetime(2026, 12, 15, tzinfo=timezone.utc)
DAYS = [D0 + timedelta(days=i) for i in range((D1 - D0).days + 1)]
TARGET_USD = 100.0
BAR = bt.BAR


def _btc_spot(day, t):
    d = bt.Day("BTC", day)
    try:
        return d.spot().get(t)
    finally:
        d.save()


def simulate(u, day, hour, target_mult, sl_frac=0.5):
    d = bt.Day(u, day)
    try:
        te = d.t0 + hour * 3600
        texp = d.texp
        sp = d.spot(need_from=te - 24 * 3600)
        spot = sp.get(te)
        if spot is None or (texp - BAR) not in sp:
            return {"skip": "no price"}
        hist = [sp[t] for t in sorted(sp) if te - 24 * 3600 <= t < te]
        if len(hist) < 24 * 6:
            return {"skip": "no history"}
        typ = "C" if spot > sum(hist) / len(hist) else "P"
        target = TARGET_USD if u == "BTC" else TARGET_USD * spot / (_btc_spot(day, te) or 1e18)
        step = bt.STEP[u]
        atm = round(spot / step) * step
        # walk from the at-the-money strike toward the target price (calls get cheaper
        # with higher strikes, puts with lower ones) and keep the closest price
        def price(k):
            s_ = d.option(typ, k, te)
            return (s_[te], s_) if s_ and te in s_ and s_[te] > 0 else (None, None)
        cheaper = +1 if typ == "C" else -1
        p0, s0 = price(atm)
        k0 = atm
        tries = 0
        while p0 is None and tries < 4:
            tries += 1
            k0 += cheaper * step
            p0, s0 = price(k0)
        if p0 is None:
            return {"skip": "no option near the money"}
        direction = cheaper if p0 > target else -cheaper
        best = (abs(p0 - target), k0, s0)
        k, misses = k0, 0
        for _ in range(40):
            k += direction * step
            p_, s_ = price(k)
            if p_ is None:
                misses += 1
                if misses > 3:
                    break
                continue
            misses = 0
            if abs(p_ - target) < best[0]:
                best = (abs(p_ - target), k, s_)
            if (direction == cheaper and p_ <= target) or (direction != cheaper and p_ >= target):
                break
        if best[0] > 0.5 * target:
            return {"skip": "no option near the target price"}
        _, k, ser = best
        m0 = ser[te]
        entry = m0 + bt.half_spread(u, m0)
        fee_in = bt.fee(spot, entry)
        exit_px, reason, xt = None, "EXPIRY", texp
        for t in range(te + BAR, texp, BAR):
            m = ser.get(t)
            if m is None:
                continue
            if m <= sl_frac * m0:
                exit_px, reason, xt = max(m - bt.half_spread(u, m), 0.0), "STOP_LOSS", t + BAR
                break
            if target_mult and m >= target_mult * m0:
                exit_px, reason, xt = max(m - bt.half_spread(u, m), 0.0), "TAKE_PROFIT", t + BAR
                break
        settle = sp[texp - BAR]
        if exit_px is None:
            exit_px = max(0.0, (settle - k) if typ == "C" else (k - settle))
            fee_out = 0.0
        else:
            fee_out = bt.fee(spot, exit_px)
        pnl = exit_px - entry - fee_in - fee_out
        size_loss = entry - max(sl_frac * m0 - bt.half_spread(u, sl_frac * m0), 0) + fee_in + bt.fee(spot, sl_frac * m0)
        return {"kind": "long", "underlying": u, "day": day.strftime("%Y-%m-%d"), "entry_time": bt._iso(te),
                "exit_time": bt._iso(xt), "entry_hour": hour, "spot": spot, "settle": settle, "opt": typ, "strike": k,
                "entry_price": entry, "exit_price": exit_px, "mark_entry": m0, "target_price": target,
                "credit": 0.0, "fees": fee_in + fee_out, "max_loss": entry + fee_in, "size_loss": size_loss,
                "pnl": pnl, "r": pnl / size_loss, "reason": reason, "sides": "L" + typ}
    finally:
        d.save()


def run(target_mult):
    s = bt.DEFAULTS
    jobs = [(u, dd, h) for dd in DAYS for u in s["underlyings"] for h in s["entry_hours_utc"]]

    def one(j):
        try:
            return simulate(j[0], j[1], j[2], target_mult)
        except Exception as e:
            return {"skip": str(e)}
    with ThreadPoolExecutor(6) as ex:
        out = [r for r in ex.map(one, jobs) if "skip" not in r]
    return bt.one_at_a_time(out)


if __name__ == "__main__":
    import numpy as np
    for name, tm in (("target 2x ($200)", 2.0), ("target 1.5x ($150)", 1.5), ("hold to 17:30", None)):
        tr = run(tm)
        r = np.array([t["r"] for t in tr])
        reasons = {}
        for t in tr:
            reasons[t["reason"]] = reasons.get(t["reason"], 0) + 1
        line = (f"{name:20} n {len(tr)} win {100 * (r > 0).mean():.1f}% pf {r[r > 0].sum() / -r[r < 0].sum():.2f} "
                f"avg r {r.mean():+.3f} worst r {r.min():.2f} best r {r.max():.2f} {reasons}")
        for risk in (2.0, 5.0):
            sm = bt._report(tr, [], {"risk_pct": risk}, ["BTC", "ETH"], 1000.0, "a", "b")["summary"]
            line += f" | alone at {risk:g}%: ${sm['end_capital']:,.0f} ({sm['total_return_pct']:+.0f}%) dd {sm['max_drawdown_pct']:.0f}%"
        print(line, flush=True)
