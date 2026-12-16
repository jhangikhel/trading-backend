import os, sys, itertools, pickle
from concurrent.futures import ProcessPoolExecutor
import pandas as pd, numpy as np
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

BASE = [(h, K, W, TP) for h in (5, 6, 7) for K in (1.0, 1.25) for W in (1.5, 2.0) for TP in (0.5, 0.7)]
VARS = {"base": {}, "spot0": {"spot_stop": 0.0}, "spot25": {"spot_stop": 0.25}, "em2": {"max_em": 0.02},
        "noWE": {"skip_dow": (5, 6)}, "onlyWE": {"skip_dow": (0, 1, 2, 3, 4)}}


def work(args):
    U, stress = args
    os.environ["U"] = U
    import importlib, opt0dte_bt as ob
    importlib.reload(ob)
    if stress:
        ob.HS_REL *= 1.5; ob.HS_ABS *= 1.5
    days, sp = ob.load_days(), ob.spot_5m()
    out = {}
    for b in BASE:
        for vn, kw in VARS.items():
            if stress and vn != "base": continue
            out[(U, stress, vn) + b] = ob.run(days, sp, b[0], b[1], b[2], b[3], None, **kw)
    return out


if __name__ == "__main__":
    res = {}
    with ProcessPoolExecutor(4) as ex:
        for r in ex.map(work, [("BTC", False), ("ETH", False), ("BTC", True), ("ETH", True)]):
            res.update(r)
    pickle.dump(res, open(os.path.join(os.path.dirname(__file__), "..", "data_backtest", "intraday", "opt0dte_robust.pkl"), "wb"))
    import opt0dte_bt as ob
    rows = []
    for k, df in res.items():
        for per, sub in (("t", df[df.day < "2026-08-01"] if len(df) else df), ("v", df[df.day >= "2026-08-01"] if len(df) else df)):
            s = ob.stats(sub) if len(sub) else {"n": 0}
            rows.append(dict(U=k[0], stress=k[1], var=k[2], cfg=k[3:], per=per, **s))
    t = pd.DataFrame(rows)
    t.to_pickle(os.path.join(os.path.dirname(__file__), "..", "data_backtest", "intraday", "opt0dte_robust_table.pkl"))
    p = t.pivot_table(index=["var", "stress", "cfg"], columns=["U", "per"], values="pf")
    p["minpf"] = p.min(axis=1)
    pd.set_option("display.width", 250); pd.set_option("display.max_rows", 200)
    print(p.sort_values("minpf", ascending=False).head(40).round(2).to_string())
    print(p.groupby(level=[0, 1])["minpf"].median().round(2))
