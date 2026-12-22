"""
Market state at every entry time of the dp_condor_fly.py study (known BEFORE the
trade), to test entry filters.

  python research/dp_condor_fly_features.py <study_dir> <out.pkl>

Writes {(coin, expiry_date, hour): dict}:
  em     expected move to expiry priced by the options, % of price
  rich   em / the move expected from the last 24 h of real 5-minute moves
  rich3  the same against the last 72 h
  trend  distance of the price from its 24 h average, in em
  range  high-low range of the last 24 h, in em
"""
import glob
import math
import os
import pickle
import sys
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import dp_condor_fly as cf


def one(path):
    u, ds = os.path.basename(path)[:-4].split("_")
    d = datetime.strptime(ds, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    out = {}
    bk = cf.Book(u, d, int(d.timestamp()) + min(cf.HOURS) * 3600)
    for h in cf.HOURS:
        te = bk.d.t0 + h * 3600
        S = bk.sp.get(te)
        atm = bk.atm(S, te) if S else None
        if atm is None:
            continue
        em = (bk.opt("C", atm)[te] + bk.opt("P", atm)[te]) / 0.8
        px = [bk.sp[t] for t in range(te - 3 * 86400, te + 1, cf.BAR) if t in bk.sp]
        if len(px) < 700 or em <= 0:
            continue
        T = bk.d.texp - te
        rv = lambda p: S * math.sqrt(sum(math.log(b / a) ** 2 for a, b in zip(p, p[1:])) / ((len(p) - 1) * cf.BAR) * T)
        day = px[-289:]
        out[(u, ds, h)] = {"em": 100 * em / S, "rich": em / rv(day), "rich3": em / rv(px),
                           "trend": abs(S - sum(day) / len(day)) / em, "range": (max(day) - min(day)) / em}
    return out


if __name__ == "__main__":
    files = sorted(glob.glob(os.path.join(sys.argv[1], "*.pkl")))
    res = {}
    with ProcessPoolExecutor(5) as ex:
        for r in ex.map(one, files, chunksize=4):
            res.update(r)
    with open(sys.argv[2], "wb") as f:
        pickle.dump(res, f)
    print(len(files), "coin-days", len(res), "entries")
