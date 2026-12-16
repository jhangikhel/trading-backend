import os, sys, pickle, numpy as np, pandas as pd
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import daily_premium_bt as bt
res = pickle.load(open(os.path.join(bt.CACHE, "grid2.pkl"), "rb"))
SPLIT = "2026-08-01"
rows = []
for key, days in res.items():
    g = dict(key)
    if g["entry_hour_utc"] < 0: continue
    tr = [dict(v, U=u) for (u, d), v in days.items() if "skip" not in v]
    row = dict(h=g["entry_hour_utc"], sides=g["sides"], k=g["k"], w=g["w"], tp=g["tp"])
    for U in ("BTC", "ETH"):
        for per, f in (("t", lambda t: t["day"] < SPLIT), ("v", lambda t: t["day"] >= SPLIT)):
            r = np.array([t["r"] for t in tr if t["U"] == U and f(t)])
            l = -r[r < 0].sum() if len(r) else 0
            row[f"{U}{per}"] = round(r[r > 0].sum() / l, 2) if l else np.nan
            row[f"{U}{per}w"] = round(100 * (r > 0).mean(), 1) if len(r) else np.nan
    rows.append(row)
df = pd.DataFrame(rows)
df["minpf"] = df[["BTCt", "BTCv", "ETHt", "ETHv"]].min(axis=1)
pd.set_option("display.width", 250); pd.set_option("display.max_rows", 200)
print(df.sort_values(["h", "minpf"], ascending=[True, False]).groupby("h").head(6).to_string())
