import os, sys, itertools, pickle
from concurrent.futures import ProcessPoolExecutor
import pandas as pd, numpy as np
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import opt0dte_bt as ob

GRID = list(itertools.product([0, 2, 4, 6, 8], [0.5, 0.75, 1.0, 1.25], [0.5, 1.0, 2.0], [0.5, 0.7, None], [1.5, 2.0, 3.0, None]))
_d = {}


def work(chunk):
    if not _d:
        _d["days"], _d["sp"] = ob.load_days(), ob.spot_5m()
    out = []
    for g in chunk:
        df = ob.run(_d["days"], _d["sp"], *g)
        out.append((g, df))
    return out


if __name__ == "__main__":
    chunks = [GRID[i::16] for i in range(16)]
    res = {}
    with ProcessPoolExecutor(8) as ex:
        for part in ex.map(work, chunks):
            for g, df in part: res[g] = df
    pickle.dump(res, open(os.path.join(ob.D, f"opt0dte_grid_{ob.U}.pkl"), "wb"))
    split = os.environ.get("SPLIT", "2026-08-01")
    rows = []
    for g, df in res.items():
        a = ob.stats(df[df.day < split]) if not df.empty else {"n": 0}
        b = ob.stats(df[df.day >= split]) if not df.empty else {"n": 0}
        rows.append(dict(cfg=g, **{"t_" + k: v for k, v in a.items()}, **{"v_" + k: v for k, v in b.items()}))
    t = pd.DataFrame(rows); pd.set_option("display.width", 250); pd.set_option("display.max_rows", 100)
    t.to_pickle(os.path.join(ob.D, f"opt0dte_table_{ob.U}.pkl"))
    print(t.sort_values("t_exp", ascending=False).head(40).to_string())
