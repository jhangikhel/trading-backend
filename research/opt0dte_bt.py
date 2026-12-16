"""Same-day (0DTE) iron condor / credit spread backtest on Delta MARK prices.

Each UTC day: at ENTRY hour sell short call/put at +-K x expected move (EM),
buy wings W x EM further out (defined risk). EM = spot * sigma * sqrt(hours/8760),
sigma = realized vol of the previous 3 days (5m futures closes, annualized).
Fills: sell at mark - half spread, buy at mark + half spread,
half spread = max(HS_REL * mark, HS_ABS). Fee: FEE_RATE * spot per leg per fill
(capped at FEE_CAP * premium). Checked every 5m: take profit when the cost to
close <= (1-TP) * credit, stop when cost to close >= SLX * credit (or max loss).
Else settled at 12:00 UTC on intrinsic value (BTC 5m close of the 11:55 bar).
P&L in USD per 1-unit condor; R = P&L / max loss (wing width - credit).
"""
import os, sys, glob, pickle, itertools
import numpy as np, pandas as pd
D = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "data_backtest", "intraday")
HS_REL, FEE_RATE, FEE_CAP = 0.02, 0.0001, 0.035
U = os.environ.get("U", "BTC"); STEP = {"BTC": 200, "ETH": 10}[U]; HS_ABS = {"BTC": 1.5, "ETH": 0.1}[U]


def load_days():
    days = {}
    for p in sorted(glob.glob(os.path.join(D, f"opt0dte_{U}", "*.pkl"))):
        days[os.path.basename(p)[:10]] = pickle.load(open(p, "rb"))
    return days


def spot_5m():
    d = pd.read_csv(os.path.join(D, f"{U}USD_5m.csv"))
    s = d.set_index("time")["close"].astype(float)
    return s


def realized_sigma(sp, t, days=3):
    w = sp.loc[t - days * 86400: t - 1]
    r = np.log(w).diff().dropna()
    return r.std() * np.sqrt(365 * 288) if len(r) > 100 else np.nan


def fee(spot, prem):
    return min(FEE_RATE * spot, FEE_CAP * max(prem, 0) if FEE_CAP else 9e9)


def pick(series_map, typ, strike, tag):
    return series_map.get(f"{typ}-{U}-{int(strike)}-{tag}")


def run(days, sp, entry_h=4, K=1.0, W=1.0, TP=0.5, SLX=2.0, sides="both", trend=None, spot_stop=None, max_em=None, skip_dow=()):
    out = []
    for dstr, m in days.items():
        d = pd.Timestamp(dstr, tz="UTC"); t0 = int(d.timestamp())
        te = t0 + entry_h * 3600; texp = t0 + 12 * 3600
        if te not in sp.index or (texp - 300) not in sp.index:
            continue
        s = sp.loc[te]
        sig = realized_sigma(sp, te)
        if not np.isfinite(sig):
            continue
        em = s * sig * np.sqrt((texp - te) / 3600 / 8760)
        if max_em and em / s > max_em: continue
        if d.dayofweek in skip_dow: continue
        tag = d.strftime("%d%m%y")
        side_set = {"both": ("C", "P"), "call": ("C",), "put": ("P",)}[sides]
        if trend is not None:  # sell only against... the side away from the trend
            tr = trend(te)
            if tr is None: continue
            side_set = ("P",) if tr > 0 else ("C",)
        legs = []
        ok = True
        for typ in side_set:
            avail = sorted(int(k.split("-")[2]) for k, v in m.items() if k != "spot0" and k.startswith(typ + "-") and te in v.index)
            if typ == "C":
                c1 = [k for k in avail if k >= s + K * em]
                if not c1: ok = False; break
                ks = c1[0]; c2 = [k for k in avail if k >= ks + max(STEP, W * em)]
            else:
                c1 = [k for k in avail if k <= s - K * em]
                if not c1: ok = False; break
                ks = c1[-1]; c2 = [k for k in avail if k <= ks - max(STEP, W * em)]
                c2 = c2[::-1]
            if not c2: ok = False; break
            kl = c2[0]
            legs.append((typ, ks, kl, pick(m, typ, ks, tag), pick(m, typ, kl, tag)))
        if not ok or not legs:
            continue
        hs = lambda px: max(HS_REL * px, HS_ABS)
        credit = 0.0; fees = 0.0; width = 0.0
        for typ, ks, kl, a, b in legs:
            ps, pl = a.loc[te], b.loc[te]
            credit += (ps - hs(ps)) - (pl + hs(pl))
            fees += fee(s, ps) + fee(s, pl)
            width = max(width, abs(kl - ks))
        if credit <= 0:
            continue
        maxloss = width - credit + fees
        # walk 5m marks
        times = [t for t in range(te + 300, texp, 300)]
        exit_cost, reason, xt = None, "EXP", texp
        for t in times:
            cost = 0.0; cfees = 0.0; miss = False
            for typ, ks, kl, a, b in legs:
                if t not in a.index or t not in b.index: miss = True; break
                ps, pl = a.loc[t], b.loc[t]
                cost += (ps + hs(ps)) - max(pl - hs(pl), 0)
                cfees += fee(s, ps) + fee(s, pl)
            if miss: continue
            if spot_stop is not None and t in sp.index:
                px = sp.loc[t]
                if any((px >= ks + spot_stop * em) if typ == "C" else (px <= ks - spot_stop * em) for typ, ks, kl, a, b in legs):
                    exit_cost, reason, xt = cost + cfees, "SPOT", t; break
            if TP and cost <= (1 - TP) * credit:
                exit_cost, reason, xt = cost + cfees, "TP", t; break
            if SLX and cost >= SLX * credit:
                exit_cost, reason, xt = cost + cfees, "SL", t; break
        if exit_cost is None:
            se = sp.loc[texp - 300]
            exit_cost = sum(max(0, min(abs(kl - ks), (se - ks) if typ == "C" else (ks - se))) for typ, ks, kl, a, b in legs)
        pnl = credit - fees - exit_cost
        out.append(dict(day=dstr, spot=s, em_pct=em / s, credit=credit, width=width, maxloss=maxloss,
                        pnl=pnl, r=pnl / maxloss, reason=reason, exit_t=xt, legs=[(l[0], l[1], l[2]) for l in legs]))
    return pd.DataFrame(out)


def stats(df):
    if df.empty: return dict(n=0)
    r = df.r.to_numpy(); eq = np.cumsum(r); dd = (np.maximum.accumulate(np.concatenate([[0], eq]))[1:] - eq).max()
    g, l = r[r > 0].sum(), -r[r < 0].sum()
    return dict(n=len(r), win=round(100 * (r > 0).mean(), 1), pf=round(g / l, 2) if l else 99, R=round(r.sum(), 2),
                dd=round(dd, 2), exp=round(r.mean(), 4))


def trend_fn(sp, hours=24 * 3):
    """+1 when the 5m close is above its `hours` moving average, else -1 (known at t)."""
    ma = sp.rolling(hours * 12).mean()
    return lambda t: (1 if sp.loc[t] > ma.loc[t] else -1) if t in ma.index and np.isfinite(ma.loc[t]) else None
