"""Evaluate research/dp_grid.py results: tune (< SPLIT) vs verify, per coin,
plus filters applied afterwards (credit ratio, pre-move)."""
import os, sys, pickle
import numpy as np, pandas as pd
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import daily_premium_bt as bt
SPLIT = "2026-08-01"
res = pickle.load(open(os.path.join(bt.CACHE, os.environ.get("FILE", "grid") + ".pkl"), "rb"))


def st(r):
    r = np.asarray(r)
    if not len(r): return dict(n=0, win=np.nan, pf=np.nan, exp=np.nan)
    l = -r[r < 0].sum()
    return dict(n=len(r), win=round(100 * (r > 0).mean(), 1), pf=round(r[r > 0].sum() / l, 2) if l else 99, exp=round(r.mean(), 4))


rows = []
filters = [("none", lambda t: True)] + [(f"cr<{c}", (lambda c: lambda t: t["credit_ratio"] < c)(c)) for c in (0.05, 0.08, 0.12)] \
          + [(f"pm<{p}", (lambda p: lambda t: t["pre_move"] < p)(p)) for p in (0.5, 1.0)]
for key, days in res.items():
    g = dict(key)
    tr = [dict(v, U=u) for (u, d), v in days.items() if "skip" not in v]
    for fn, f in filters:
        sel = [t for t in tr if f(t)]
        row = dict(cfg=(g["em_source"][:4], g["entry_hour_utc"], g["k"], g["w"], g["tp"]), filt=fn)
        for U in ("BTC", "ETH"):
            for per, cond in (("t", lambda t: t["day"] < SPLIT), ("v", lambda t: t["day"] >= SPLIT)):
                s = st([t["r"] for t in sel if t["U"] == U and cond(t)])
                row.update({f"{U}_{per}_{k}": v for k, v in s.items()})
        rows.append(row)
df = pd.DataFrame(rows)
pfc = [c for c in df.columns if c.endswith("_pf")]
df["minpf"] = df[pfc].min(axis=1)
df["minn"] = df[[c for c in df.columns if c.endswith("_n")]].min(axis=1)
pd.set_option("display.width", 300); pd.set_option("display.max_rows", 100)
cols = ["cfg", "filt", "minpf", "minn"] + [f"{u}_{p}_{k}" for u in ("BTC", "ETH") for p in ("t", "v") for k in ("pf", "win")]
print(df[df.minn >= 25].sort_values("minpf", ascending=False)[cols].head(30).to_string())
print("\nconfigs:", df.cfg.nunique(), " share with minpf>1:", round((df[df.minn >= 25].minpf > 1).mean(), 3))
