"""
Iron condor / iron butterfly WITH ADJUSTMENTS, morning and evening entries
(real Delta 5-minute marks, same spread + fee model as daily_premium_bt).

  python research/dp_condor_fly.py sim 2025-01-01 2025-12-31 3 0 <out_dir>   # every variant on every 3rd day, one pickle per coin-day

Entry hours are hours relative to 00:00 UTC of the EXPIRY day: 2/5 = that
morning (07:30/10:30 IST), -11/-8 = the evening before (18:30/21:30 IST), i.e. evening trades are held overnight to 17:30 IST the next day.

Structures: ic (short strikes k x EM out, wings w x EM), fly (both shorts at
the money), tr (current Daily Premium: one spread on the trend side).
Adjustments (each at most twice, not in the last hour):
  close     close the tested side, keep the other
  rollin    move the untested side closer to the price (more credit)
  tofly     move the untested side's short to the tested short strike
  rollout   close the tested side, sell it again k x remaining EM away
  shift     rollout + rollin (the whole condor follows the price)
  recenter  (fly) close everything, sell a new fly at the money
"""
import math
import os
import pickle
import sys
import time
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import daily_premium_bt as bt

BAR = bt.BAR
HOURS = [2, 5, -11, -8]
GRID = {"BTC": (200, 1000), "ETH": (20, 100)}   # strike spacing near / far from the money
TPS = [0.3, 0.5, 0.7, None]
SLS = [None, 1.0]


def configs():
    out = [("tr", 1.0, 1.0, None, None, tp, sl) for tp in TPS for sl in SLS]
    for k in (0.8, 1.0, 1.3):
        for adj in (None, "close", "rollin", "tofly", "rollout", "shift"):
            for trig in ([None] if adj is None else [0.0, 0.25]):
                out += [("ic", k, 1.0, adj, trig, tp, sl) for tp in TPS for sl in SLS]
    for w in (1.0, 1.5, 2.0):
        for adj, trig in ((None, None), ("close", 0.8), ("recenter", 0.8), ("recenter", 1.2)):
            out += [("fly", 0.0, w, adj, trig, tp, sl) for tp in TPS for sl in SLS]
    return out


CFG = configs()


class Book:
    """Cached option lookups + spread costs of one coin-day."""

    def __init__(self, u, day, frm):
        self.u, self.d, self.frm = u, bt.Day(u, day), frm
        self.sp = self.d.spot(need_from=frm - 4 * 86400)
        self.memo, self.side = {}, {}

    def opt(self, typ, k):
        if (typ, k) not in self.memo:
            self.memo[(typ, k)] = self.d.option(typ, k, need_from=self.frm) or {}
        return self.memo[(typ, k)]

    def listed(self, typ, start, dr, t, tries=6):
        near, far = GRID[self.u]
        up = lambda x, st: (math.ceil(x / st) if dr > 0 else math.floor(x / st)) * st
        k = up(start, near)
        for i in range(tries):
            if t in self.opt(typ, k):
                return k
            k = k + dr * near if i < 2 else up(k + dr, far)   # far strikes are listed on the wide grid only
        return None

    def atm(self, spot, t):
        step = GRID[self.u][0]
        c = round(spot / step) * step
        for i in range(8):
            for k in ([c] if i == 0 else sorted((c - i * step, c + i * step), key=lambda x: abs(x - spot))):
                if t in self.opt("C", k) and t in self.opt("P", k):
                    return k
        return None

    def spread(self, typ, target, width, t):
        """(typ, short, long) with the short at/beyond `target`, or None."""
        dr = 1 if typ == "C" else -1
        ks = self.listed(typ, target, dr, t)
        if ks is None:
            return None
        kl = self.listed(typ, ks + dr * max(bt.STEP[self.u], width), dr, t)
        return None if kl is None else (typ, ks, kl)

    def open(self, s, t):
        """Net cash for selling the spread at t (after spread and fees), gross credit."""
        a, b, S = self.opt(s[0], s[1])[t], self.opt(s[0], s[2])[t], self.sp[t]
        cr = a - bt.half_spread(self.u, a) - b - bt.half_spread(self.u, b)
        return cr - bt.fee(S, a) - bt.fee(S, b), cr

    def close(self, s, t):
        """Cost (incl. fees) of buying the spread back at t, None without a price."""
        m = self.side.setdefault(s, {})
        if t not in m:
            a, b, S = self.opt(s[0], s[1]).get(t), self.opt(s[0], s[2]).get(t), self.sp.get(t)
            m[t] = None if a is None or b is None or S is None else (
                a + bt.half_spread(self.u, a) - max(b - bt.half_spread(self.u, b), 0.0) + bt.fee(S, a) + bt.fee(S, b))
        return m[t]


def settle(s, S):
    typ, ks, kl = s
    return max(0.0, min(abs(kl - ks), (S - ks) if typ == "C" else (ks - S)))


def entry(bk, st, k, w, te, em, atm):
    S = bk.sp[te]
    if st == "fly":
        sides = [bk.spread("C", atm, w * em, te), bk.spread("P", atm, w * em, te)]
        if None in sides or sides[0][1] != atm or sides[1][1] != atm:
            return None
        return sides
    typs = ["C", "P"]
    if st == "tr":
        h = [bk.sp[t] for t in range(te - 86400, te, BAR) if t in bk.sp]
        if len(h) < 144:
            return None
        typs = ["P"] if S > sum(h) / len(h) else ["C"]
    sides = [bk.spread(ty, S + (k if ty == "C" else -k) * em, w * em, te) for ty in typs]
    return None if None in sides else sides


def adjust(bk, cfg, sides, t, em_t, em0):
    """New list of sides, or None when nothing is to be done."""
    st, k, w, adj, trig = cfg[:5]
    S = bk.sp[t]
    if st == "fly":
        K = sides[0][1]
        if abs(S - K) < trig * em0:
            return None
        if adj == "close":
            keep = [s for s in sides if s[0] == ("P" if S > K else "C")]
            return keep if len(sides) == 2 else None
        a = bk.atm(S, t)
        if a is None or a == K:
            return None
        new = [bk.spread("C", a, w * em_t, t), bk.spread("P", a, w * em_t, t)]
        return None if None in new or new[0][1] != a or new[1][1] != a else new
    if len(sides) < 2:
        return None
    c = next(s for s in sides if s[0] == "C")
    p = next(s for s in sides if s[0] == "P")
    if S >= c[1] - trig * em0:
        tested, other, dr = c, p, 1
    elif S <= p[1] + trig * em0:
        tested, other, dr = p, c, -1
    else:
        return None
    if adj == "close":
        return [other]
    new_t, new_o = tested, other
    if adj in ("rollin", "shift"):
        n = bk.spread(other[0], S - dr * k * em_t, w * em0, t)
        if n and (n[1] - other[1]) * dr > 0:
            new_o = n
    if adj == "tofly":
        n = bk.spread(other[0], tested[1], w * em0, t)
        if n and (n[1] - other[1]) * dr > 0:
            new_o = n
    if adj in ("rollout", "shift"):
        n = bk.spread(tested[0], S + dr * k * em_t, w * em0, t)
        if n and (n[1] - tested[1]) * dr > 0:
            new_t = n
    return None if (new_t, new_o) == (tested, other) else [new_t, new_o]


def run_cfg(bk, cfg, te, em, atm):
    st, k, w, adj, trig, tp, sl = cfg
    sides = entry(bk, st, k, w, te, em, atm)
    if sides is None:
        return None
    cash = credit = 0.0
    for s in sides:
        n, c = bk.open(s, te)
        cash, credit = cash + n, credit + c
    width = max(abs(s[2] - s[1]) for s in sides)
    if credit <= 0 or width <= cash:
        return None
    risk, texp, T, nadj = width - cash, bk.d.texp, bk.d.texp - te, 0
    for t in range(te + BAR, texp, BAR):
        cost = 0.0
        for s in sides:
            c = bk.close(s, t)
            if c is None:
                cost = None
                break
            cost += c
        if cost is None:
            continue
        pnl = cash - cost
        if tp and pnl >= tp * credit:
            return pnl / risk, t + BAR, nadj, "TP", credit / width
        if sl and pnl <= -sl * credit:
            return pnl / risk, t + BAR, nadj, "SL", credit / width
        if adj and nadj < 2 and texp - t > 3600:
            em_t = em * math.sqrt((texp - t) / T)
            new = adjust(bk, cfg, sides, t, em_t, em)
            if new is not None:
                for s in sides:
                    if s not in new:
                        cash -= bk.close(s, t)
                for s in new:
                    if s not in sides:
                        cash += bk.open(s, t)[0]
                sides, nadj = new, nadj + 1
    pnl = cash - sum(settle(s, bk.sp[texp - BAR]) for s in sides)
    return pnl / risk, texp, nadj, "EXP", credit / width


def one_day(job):
    u, ds, out = job
    path = os.path.join(out, f"{u}_{ds}.pkl")
    if os.path.exists(path):
        return u, ds, "done", 0
    d = datetime.strptime(ds, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    rows, notes = [], []
    bk = None
    try:
        bk = Book(u, d, int(d.timestamp()) + min(HOURS) * 3600)
        if bk.d.texp - BAR not in bk.sp:
            notes.append((None, "no settlement price"))
        else:
            for h in HOURS:
                te = bk.d.t0 + h * 3600
                atm = bk.atm(bk.sp[te], te) if te in bk.sp else None
                if atm is None:
                    notes.append((h, "no at-the-money straddle"))
                    continue
                em = (bk.opt("C", atm)[te] + bk.opt("P", atm)[te]) / 0.8
                for i, cfg in enumerate(CFG):
                    r = run_cfg(bk, cfg, te, em, atm)
                    if r:
                        rows.append((i, u, ds, h, te) + r)
    except Exception as e:   # not saved: a rerun retries this day
        return u, ds, f"error {type(e).__name__}: {e}", 0
    finally:
        if bk:
            bk.d.save()
    with open(path, "wb") as f:
        pickle.dump({"rows": rows, "notes": notes, "mult": bt.SPREAD_MULT, "cfg": CFG}, f)
    return u, ds, "ok", len(rows)


if __name__ == "__main__":
    a, b, stride, offs, out = sys.argv[2:7]          # offs e.g. "0" or "1,2"
    os.makedirs(out, exist_ok=True)
    d0, d1 = (datetime.strptime(x, "%Y-%m-%d") for x in (a, b))
    days = [(d0 + timedelta(days=i)).strftime("%Y-%m-%d") for i in range((d1 - d0).days + 1)
            if str(i % int(stride)) in offs.split(",")]
    jobs = [(u, ds, out) for ds in days for u in ("BTC", "ETH")]
    print(len(CFG), "variants x", len(HOURS), "entry times;", len(jobs), "coin-days", flush=True)
    t, bad = time.time(), []
    with ProcessPoolExecutor(10) as ex:              # mostly waiting for downloads (about 12 requests/s in total)
        for n, r in enumerate(ex.map(one_day, jobs), 1):
            if r[2].startswith("error"):
                bad.append(r)
            if n % 10 == 0:
                print(n, "of", len(jobs), round(time.time() - t), "s, errors", len(bad), flush=True)
    print("finished", bad)
