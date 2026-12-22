"""
Gold (XAUT) iron condor / butterfly study - the defaults of the Gold Condor section
(gold_condor_paper.py). Real Delta 5-minute marks, the engine of iron_condor_bt.py.

Gold's daily option settles at 16:00 UTC (21:30 IST), the time the BTC/ETH iron
condor enters, so the entry time is searched too: the same day's option (00-14
UTC = 05:30-19:30 IST) or the next day's after the 21:30 IST expiry (17-21 UTC
= 22:30-02:30 IST). Options exist from the 24 Jul 2026 expiry (listed on the day
itself until August, about 1.5 days ahead from September).

  python research/gold_condor.py sim  <out.pkl>      # every variant x entry hour x day (fetches + caches marks)
  python research/gold_condor.py eval <out.pkl>      # filters / pause / weekends on top, both halves
  python research/gold_condor.py pick <out.pkl>      # the chosen rule: Saturday exempt from the iv filter

Findings (what `pick` shows): no variant made money every day (best: 17 UTC
butterfly, wings 1.25 x EM, +3.0R, drawdown 5.0R). Saturday's options (entered
Friday, the gold market shut from ~21:00 UTC) were the best days at every hour
and structure, but their iv_rv is ~0.3-0.5 (a small priced move against the
weekdays' moves), so the plain "skip when cheap" filter threw them out. Skipping
weekday options below 1.2 x the recent move and keeping every Saturday: 57 trades,
+12.7R, drawdown 1.2R, both halves +6R (19 and 21 UTC: +7.5R / +10.5R). The
level is a plateau (1.15-1.25) with nothing below 1.1. Wednesdays were weak at
every hour (~20 days, same days each hour) - not used. Sundays: rarely listed.
"""
import os
import pickle
import sys
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import daily_premium_bt as bt
import iron_condor_bt as ib
from iron_condor_paper import DEFAULTS

U = "XAUT"
D0, D1 = datetime(2026, 7, 25, tzinfo=timezone.utc), datetime(2026, 12, 21, tzinfo=timezone.utc)
DAYS = [D0 + timedelta(days=i) for i in range((D1 - D0).days + 1)]
SPLIT = "2026-10-08"                       # first half / second half
HOURS = [17, 19, 21, 0, 2, 5, 8, 10, 12, 13, 14]   # earliest first: one day's marks are fetched once


def variants():
    """Narrow structures only: Gold strikes are listed about 80-120 USD around the price and the
    one-day expected move is 45-70 USD, so wings past ~1.25 x EM (fly) or k + w past ~1.3 are not listed."""
    out = []
    for w in (0.35, 0.5, 0.75, 1.0, 1.25):
        for tp in (None, 0.5):
            out.append({"structure": "fly", "k": 0.0, "w": w, "tp": tp, "adjust": "none"})
    for k in (0.3, 0.5, 0.8):
        for w in (0.35, 0.5, 0.75):
            for tp in (None, 0.5):
                for adj in ("none", "close"):
                    out.append({"structure": "ic", "k": k, "w": w, "tp": tp, "adjust": adj})
    return [{**DEFAULTS, "sl": None, "trigger": 0.25, **v} for v in out]


VARS = variants()


def name(v):
    tp = f"tp{v['tp']:g}" if v["tp"] else "exp"
    if v["structure"] == "fly":
        return f"fly w{v['w']:g} {tp}"
    return f"ic k{v['k']:g} w{v['w']:g} {tp}{' adj' if v['adjust'] == 'close' else ''}"


def sim_day(day):
    out = {}
    for h in HOURS:
        s = {**DEFAULTS, "entry_hour_utc": h, "coins": [U]}
        try:
            r = ib.one_day(U, day, s, VARS)
        except Exception as e:
            r = {"skip": f"error {e}"}
        out[h] = r
    return day, out


def sim(path):
    res = {}
    with ThreadPoolExecutor(6) as ex:
        for i, (day, out) in enumerate(ex.map(sim_day, DAYS)):
            res[day.strftime("%Y-%m-%d")] = out
            if i % 10 == 0:
                print(f"{day:%Y-%m-%d} done", flush=True)
    with open(path, "wb") as f:
        pickle.dump(res, f)


def summary(trades, frm, to, pause=None):
    trades = sorted(trades, key=lambda t: t["entry_time"])
    if pause:
        trades = bt.pause_below_average(trades, pause, [])
    if not trades:
        return None
    rs = {**DEFAULTS, "underlyings": [U], "max_risk_usd": DEFAULTS["max_loss_usd"], "lots_cap": 1000}
    sm = bt._report(trades, [], rs, [U], 1000.0, frm, to)["summary"]
    return sm


IV_FILTERS = (None, (1.2, None), (1.5, None), (None, 2.5), (1.2, 3.0))   # (skip below, skip above) x the recent move


def series(res, h, vi, iv=None, skip_wd=()):
    out = []
    lo, hi = iv or (None, None)
    for day, by_h in res.items():
        r = by_h.get(h)
        if not isinstance(r, list):
            continue
        t = r[vi]
        if "skip" in t:
            continue
        x = t.get("iv_rv")
        if x is not None and ((lo and x < lo) or (hi and x > hi)):
            continue
        if datetime.strptime(t["day"], "%Y-%m-%d").weekday() in skip_wd:
            continue
        out.append(t)
    return out


def line(tag, sm):
    if not sm:
        return f"{tag:44s} -"
    return (f"{tag:44s} n {sm['trades']:3d} win {sm['win_rate']:5.1f} pf {sm['profit_factor'] or 0:5.2f} "
            f"ret {sm['total_return_pct']:+7.1f}% dd {sm['max_drawdown_pct']:5.1f}%")


def evaluate(path):
    with open(path, "rb") as f:
        res = pickle.load(f)
    frm, to = D0.strftime("%Y-%m-%d"), D1.strftime("%Y-%m-%d")
    rows = []
    for h in HOURS:
        for vi, v in enumerate(VARS):
            for iv in IV_FILTERS:
                for pause in (None, 8):
                    for wd in ((), (5, 6)):
                        tr = series(res, h, vi, iv, wd)
                        if len(tr) < 30:
                            continue
                        a = summary([t for t in tr if t["day"] < SPLIT], frm, SPLIT, pause)
                        b = summary([t for t in tr if t["day"] >= SPLIT], SPLIT, to, pause)
                        al = summary(tr, frm, to, pause)
                        if not (a and b and al):
                            continue
                        rows.append(((h, vi, iv, pause, wd), al, a, b))
    # robust: both halves positive, ranked by the weaker half's return / drawdown
    def score(r):
        _, al, a, b = r
        return min(a["total_return_pct"], b["total_return_pct"]) / max(al["max_drawdown_pct"], 5)
    rows.sort(key=score, reverse=True)
    print("== best 30 (both halves; score = weaker half's return / full-period drawdown)")
    for key, al, a, b in rows[:30]:
        h, vi, iv, pause, wd = key
        ivs = "-" if not iv else f"{iv[0] or ''}..{iv[1] or ''}"
        tag = f"{h:02d}UTC {name(VARS[vi])} iv{ivs} p{pause or '-'}{' noWE' if wd else ''}"
        print(line(tag, al), f"| H1 {a['total_return_pct']:+6.1f}% H2 {b['total_return_pct']:+6.1f}%")
    print("\n== per entry hour, the best variant (all filters off, all days)")
    for h in HOURS:
        best = None
        for vi, v in enumerate(VARS):
            tr = series(res, h, vi)
            sm = summary(tr, frm, to) if len(tr) >= 30 else None
            if sm and (best is None or sm["total_return_pct"] > best[1]["total_return_pct"]):
                best = (vi, sm)
        print(line(f"{h:02d}UTC {name(VARS[best[0]]) if best else '-'}", best[1] if best else None))
    print("\n== skips by entry hour (first variant)")
    for h in HOURS:
        why = defaultdict(int)
        for day, by_h in res.items():
            r = by_h.get(h)
            why[r["skip"] if isinstance(r, dict) else (r[0].get("skip") or "traded")] += 1
        print(f"{h:02d}UTC", dict(why))


def pick(path):
    """R per trade (pnl / max loss) of the leading variants under 'Saturday + weekday iv_rv >= level'."""
    with open(path, "rb") as f:
        res = pickle.load(f)
    names = [name(v) for v in VARS]

    def wd(t):
        return datetime.strptime(t["day"], "%Y-%m-%d").weekday()

    def stats(sel):
        eq = pk = dd = 0.0
        for t in sel:
            eq += t["r"]
            pk, dd = max(pk, eq), max(dd, max(pk, eq) - eq)
        a = sum(t["r"] for t in sel if t["day"] < SPLIT)
        return f"n {len(sel):3d} sumR {eq:+6.2f} ddR {dd:4.2f} H1 {a:+5.2f} H2 {eq - a:+5.2f}"

    for h, nm in ((17, "fly w1.25 exp"), (17, "ic k0.3 w0.75 exp"), (19, "fly w1.25 exp"), (21, "fly w1.25 exp")):
        vi = names.index(nm)
        tr = [by[h][vi] for _, by in sorted(res.items()) if isinstance(by.get(h), list) and "skip" not in by[h][vi]]
        print(f"== {h:02d}UTC {nm}")
        print(f"  Saturday only:            {stats([t for t in tr if wd(t) == 5])}")
        for lo in (None, 1.0, 1.1, 1.15, 1.2, 1.25, 1.3, 1.5):
            sel = [t for t in tr if lo is None or wd(t) == 5 or t["iv_rv"] >= lo]
            print(f"  Saturday + iv_rv >= {str(lo):5s}: {stats(sel)}")
        sel = [t for t in tr if wd(t) == 5 or t["iv_rv"] >= 1.2]
        print("  by expiry weekday (1.2):", {w: round(sum(t["r"] for t in sel if wd(t) == w), 2) for w in range(7)})


if __name__ == "__main__":
    cmd, out = sys.argv[1], sys.argv[2]
    {"sim": sim, "eval": evaluate, "pick": pick}[cmd](out)
