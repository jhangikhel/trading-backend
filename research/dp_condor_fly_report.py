"""
Ranks the variants simulated by dp_condor_fly.py as a real account would trade them.

  python research/dp_condor_fly_report.py <out_dir> <from> <to> [stride offsets]

Account rules (same as the live Daily Premium): $1000 start, one trade per coin
at a time, at most 3 trades per day, each trade risks 10% of the balance and
never more than $400, compounding. R = profit / max loss at entry, after fees
and spread; an adjusted trade can lose more than 1 R.
"""
import collections
import glob
import os
import pickle
import statistics as st
import sys
from datetime import datetime, timezone

HSETS = {"07:30": (2,), "10:30": (5,), "18:30": (-11,), "21:30": (-8,),
         "morning": (2, 5), "evening": (-11, -8), "all": (2, 5, -11, -8)}


def load(out, a, b, stride=1, offs="0"):
    """{cfg index: [rows]}, the variants, number of coin-days."""
    by, cfg, n = collections.defaultdict(list), None, 0
    d0 = datetime.strptime(a, "%Y-%m-%d")
    for p in glob.glob(os.path.join(out, "*.pkl")):
        ds = os.path.basename(p)[4:14]
        i = (datetime.strptime(ds, "%Y-%m-%d") - d0).days
        if not a <= ds <= b or str(i % stride) not in offs.split(","):
            continue
        with open(p, "rb") as f:
            x = pickle.load(f)
        assert cfg in (None, x["cfg"]), "files from different variant lists"
        cfg, n = x["cfg"], n + 1
        for r in x["rows"]:
            by[r[0]].append(r)
    return by, cfg, n


def day_of(t):
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%d")


def account(rows, hours, risk=0.10, cap=400.0, start=1000.0, max_day=3):
    """Trades actually taken and the balance they produce."""
    busy, per_day, taken = {}, collections.Counter(), []
    for r in sorted((r for r in rows if r[3] in hours), key=lambda r: (r[4], r[1])):
        d = day_of(r[4])
        if busy.get(r[1], 0) > r[4] or per_day[d] >= max_day:
            continue
        busy[r[1]] = r[6]
        per_day[d] += 1
        taken.append(r)
    eq = peak = start
    dd, months, open_ = 0.0, {}, []

    def settle(until):
        nonlocal eq, peak, dd
        for x in sorted(o for o in open_ if o[0] <= until):
            open_.remove(x)
            m = months.setdefault(day_of(x[0])[:7], [eq, eq])
            eq = max(eq + x[1], 0.0)
            m[1] = eq
            peak = max(peak, eq)
            dd = max(dd, 1 - eq / peak)
    for r in taken:
        settle(r[4])
        open_.append((r[6], min(eq * risk, cap) * r[5]))
    settle(float("inf"))
    return taken, {"ret": 100 * (eq / start - 1), "dd": 100 * dd,
                   "months": {k: 100 * (v[1] / v[0] - 1) if v[0] else -100.0 for k, v in sorted(months.items())}}


def stats(taken):
    R = [r[5] for r in taken]
    g, l = sum(x for x in R if x > 0), -sum(x for x in R if x < 0)
    mid = sorted(r[4] for r in taken)[len(taken) // 2]
    h = [[r[5] for r in taken if (r[4] < mid) == s] for s in (True, False)]
    return {"n": len(R), "win": 100 * sum(x > 0 for x in R) / len(R), "meanR": st.mean(R), "pf": g / l if l else 99,
            "t": st.mean(R) / (st.stdev(R) / len(R) ** 0.5) if len(R) > 2 and st.stdev(R) else 0,
            "worstR": min(R), "h1": st.mean(h[0] or [0]), "h2": st.mean(h[1] or [0]),
            "adj": sum(r[7] > 0 for r in taken) / len(R)}


def name(c):
    s = {"tr": "trend spread", "ic": "condor", "fly": "butterfly"}[c[0]]
    adj = f" adj {c[3]}@{c[4]}" if c[3] else " no adj"
    return f"{s} k{c[1]} w{c[2]}{adj} tp{c[5]} sl{c[6]}"


def line(c, hs, taken, acc):
    s = stats(taken)
    return (f"{name(c):52s} {hs:8s} n{s['n']:4d} win{s['win']:5.1f} meanR{s['meanR']:+.3f} t{s['t']:+.1f} PF{s['pf']:5.2f} "
            f"H1{s['h1']:+.3f} H2{s['h2']:+.3f} worst{s['worstR']:+.2f} ret{acc['ret']:+7.1f}% dd{acc['dd']:5.1f}%")


if __name__ == "__main__":
    out, a, b = sys.argv[1:4]
    stride, offs = (int(sys.argv[4]), sys.argv[5]) if len(sys.argv) > 5 else (1, "0")
    by, cfg, n = load(out, a, b, stride, offs)
    print(n, "coin-days")
    res = []
    for i, rows in by.items():
        for hs, hours in HSETS.items():
            taken, acc = account(rows, hours)
            if len(taken) >= 20:
                res.append((stats(taken)["meanR"], i, hs, taken, acc))
    for s in ("tr", "ic", "fly"):
        x = [r for r in res if cfg[r[1]][0] == s]
        print(f"\n{s}: {len(x)} variants, {sum(r[0] > 0 for r in x)} with a positive average, median meanR "
              f"{st.median(r[0] for r in x):+.3f}")
        for r in sorted(x, key=lambda r: -r[4]["ret"])[:8]:
            print(" ", line(cfg[r[1]], r[2], r[3], r[4]))
    print("\naverage meanR by adjustment and entry time (all TP/SL/k/w pooled)")
    for s in ("ic", "fly"):
        for adj in dict.fromkeys(c[3] for c in cfg if c[0] == s):
            row = [st.mean([r[0] for r in res if cfg[r[1]][0] == s and cfg[r[1]][3] == adj and r[2] == hs] or [0])
                   for hs in list(HSETS)[:4]]
            print(f"  {s:4s}{str(adj):9s}", "  ".join(f"{h} {v:+.3f}" for h, v in zip(HSETS, row)))
