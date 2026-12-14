"""
Meta-labeling: can a model pick the profitable subset of the strategies' signals?

1. Trades come from the real engine (strategy_core.simulate_symbol), which now
   enters exactly like live (market at the confirmation bar's close). Fees are
   deducted in R: 0.05% taker on the entry and on stop/time exits, 0.02% maker
   on target exits.
2. Every trade carries features known AT THE SIGNAL (window ends at the
   signal bar's close; nothing later): 4H/1H ADX, ATR %, ATR ratio, RSI,
   EMA50/EMA200 distance, 24h move, range position, volume ratio, hour,
   weekday, candle shape, stop width, reward:risk, distance run past the level,
   tier, symbol, strategy. Directional features are signed by the trade side.
3. Walk-forward by month: for each test month, train on all EARLIER trades,
   pick the probability threshold on the last 25% of that training data, then
   score the month's trades blind. Report baseline vs model-filtered.

Run from the repo root:
  python research/meta_label.py DATA_DIR FIRST_TEST_MONTH(YYYY-MM) LAST_DAY
"""
import os
import sys
from concurrent.futures import ProcessPoolExecutor

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

import strategy_core as sc  # noqa: E402
from analyze import compute_adx  # noqa: E402
from smc import SMC  # noqa: E402
from strategy_pa import PriceAction  # noqa: E402

SYMBOLS = ["BTCUSD", "ETHUSD", "SOLUSD", "XAUTUSD", "SLVONUSD"]
TAKER, MAKER = 0.0005, 0.0002
CONFIGS = {
    "pa_live": lambda: PriceAction(),
    "pa_loose": lambda: PriceAction(use_filters=False, use_volume_filter=False),
    "smc_live": lambda: SMC(),
    "smc_loose": lambda: SMC(("htf",)),
}
LIVE = ("pa_live", "smc_live")


def _atr(df, n):
    h, l, c = (df[k].to_numpy(float) for k in ("high", "low", "close"))
    prev = np.concatenate([[c[0]], c[:-1]])
    tr = np.maximum(h - l, np.maximum(np.abs(h - prev), np.abs(l - prev)))
    return float(np.mean(tr[-n:])) if len(tr) >= n else float("nan")


class Recorder:
    """Wraps a strategy: stores window features in the plan, adds the
    signal-bar features to the setup (so each engine trade carries them)."""

    def __init__(self, inner):
        self._inner = inner

    def __getattr__(self, name):
        if name.startswith("__") or name == "_inner":
            raise AttributeError(name)
        return getattr(self._inner, name)

    def plan(self, symbol, w1h, w4h):
        p = self._inner.plan(symbol, w1h, w4h)
        if p is None:
            return p
        c = w1h["close"].to_numpy(float)
        atr14, atr100 = _atr(w1h, 14), _atr(w1h, 100)
        ema200 = float(w1h["close"].ewm(span=200, adjust=False).mean().iloc[-1])
        hi48, lo48 = float(w1h["high"].tail(48).max()), float(w1h["low"].tail(48).min())
        vol = w1h["volume"].to_numpy(float) if "volume" in w1h else None
        vma = w1h["vol_ma"].to_numpy(float) if "vol_ma" in w1h else None
        p["_f"] = {
            "adx4h": compute_adx(w4h), "adx1h": compute_adx(w1h.tail(120)),
            "atr_pct": atr14 / c[-1] * 100, "atr_ratio": atr14 / atr100 if atr100 else np.nan,
            "rsi1h": float(w1h["rsi14"].iloc[-1]) if "rsi14" in w1h else np.nan,
            "_ema50": float(w1h["ema50"].iloc[-1]) if "ema50" in w1h else np.nan, "_ema200": ema200,
            "_ret24": c[-1] - c[-25] if len(c) > 25 else np.nan, "_atr": atr14,
            "_rangepos": (c[-1] - lo48) / (hi48 - lo48) if hi48 > lo48 else 0.5,
            "vol_ratio": vol[-1] / vma[-1] if vol is not None and vma is not None and vma[-1] else np.nan,
        }
        return p

    def signal(self, plan, bar):
        setup, rejected = self._inner.signal(plan, bar)
        if setup and plan.get("_f"):
            f = dict(plan["_f"])
            d = 1 if setup["side"] == "BUY" else -1
            o, h, l, c = (float(bar[k]) for k in ("open", "high", "low", "close"))
            atr = f.pop("_atr") or np.nan
            rp = f.pop("_rangepos")
            rng = h - l
            f.update({
                "side": d,
                "ema50_dist": d * (c - f.pop("_ema50")) / atr, "ema200_dist": d * (c - f.pop("_ema200")) / atr,
                "ret24": d * f.pop("_ret24") / atr,
                "range_pos": rp if d > 0 else 1 - rp,
                "body": d * (c - o) / rng if rng else 0.0,
                "close_loc": ((c - l) / rng if d > 0 else (h - c) / rng) if rng else 0.5,
                "stop_atr": abs(setup["entry_price"] - setup["sl"]) / atr,
                "t1_r": abs(setup["t1"] - setup["entry_price"]) / abs(setup["entry_price"] - setup["sl"]),
                "run_past_atr": d * (c - setup["entry_price"]) / atr,
            })
            setup = {**setup, "_f": f}
        return setup, rejected


def _sim(job):
    cfg, symbol, data_dir = job
    df_1h = pd.read_csv(os.path.join(data_dir, f"{symbol}_1h.csv"), parse_dates=["datetime"])
    df_4h = pd.read_csv(os.path.join(data_dir, f"{symbol}_4h.csv"), parse_dates=["datetime"])
    trades = sc.simulate_symbol(Recorder(CONFIGS[cfg]()), symbol, df_1h, df_4h)[0]
    rows = []
    for t in trades:
        f = t.get("_f")
        if not f or t["exit_reason"] == "OPEN":
            continue
        entry, risk = t["entry_price"], abs(t["entry_price"] - t["sl"])
        d = 1 if t["side"] == "BUY" else -1
        gross = sum(e["fraction"] * (e["price"] - entry) * d for e in t["exits"]) / risk
        fees = (entry * TAKER + sum(e["fraction"] * e["price"] * (MAKER if e["reason"] in ("T1", "T2", "T3") else TAKER)
                                    for e in t["exits"])) / risk
        ts = pd.Timestamp(t["entry_time"])
        rows.append({**f, "config": cfg, "symbol": symbol, "entry_time": ts, "hour": ts.hour, "dow": ts.dayofweek,
                     "tier": str(t.get("confluence_tier")), "r": gross - fees})
    return rows


def features(df):
    X = df[["adx4h", "adx1h", "atr_pct", "atr_ratio", "rsi1h", "vol_ratio", "side", "ema50_dist", "ema200_dist",
            "ret24", "range_pos", "body", "close_loc", "stop_atr", "t1_r", "run_past_atr", "hour", "dow"]].copy()
    X["rsi_signed"] = (X["rsi1h"] - 50) * X["side"]
    for s in SYMBOLS:
        X[f"sym_{s}"] = (df["symbol"] == s).astype(float)
    for c in CONFIGS:
        X[f"cfg_{c}"] = (df["config"] == c).astype(float)
    for tier in sorted(df["tier"].unique()):
        X[f"tier_{tier}"] = (df["tier"] == tier).astype(float)
    return X.astype(float)


def stats(r):
    r = np.asarray(r, float)
    if len(r) == 0:
        return {"trades": 0, "win": 0.0, "avgR": 0.0, "totalR": 0.0, "PF": 0.0, "maxDD_R": 0.0}
    eq = np.cumsum(r)
    dd = float(np.max(np.maximum.accumulate(np.concatenate([[0], eq]))[1:] - eq)) if len(eq) else 0.0
    gw, gl = r[r > 0].sum(), -r[r < 0].sum()
    return {"trades": int(len(r)), "win": round(float((r > 0).mean() * 100), 1), "avgR": round(float(r.mean()), 3),
            "totalR": round(float(r.sum()), 1), "PF": round(float(gw / gl), 2) if gl else 99.0, "maxDD_R": round(dd, 1)}


def main():
    from sklearn.ensemble import HistGradientBoostingClassifier
    from sklearn.inspection import permutation_importance
    data_dir, first_month, last_day = sys.argv[1:4]
    jobs = [(c, s, data_dir) for c in CONFIGS for s in SYMBOLS]
    with ProcessPoolExecutor(max_workers=os.cpu_count() or 2) as pool:
        rows = [r for part in pool.map(_sim, jobs) for r in part]
    df = pd.DataFrame(rows).sort_values("entry_time").reset_index(drop=True)
    df = df[df["entry_time"] <= pd.Timestamp(last_day + " 23:59", tz="UTC")]
    print(f"{len(df)} trades with features; by config: {df['config'].value_counts().to_dict()}", flush=True)
    for c in CONFIGS:
        print(f"  all-time baseline {c:10s} {stats(df.loc[df.config == c, 'r'])}")
    X, y = features(df), (df["r"] > 0).astype(int)
    months = pd.period_range(first_month, last_day[:7], freq="M")
    oos = []
    for m in months:
        start = m.start_time.tz_localize("UTC")
        end = m.end_time.tz_localize("UTC")
        train = df["entry_time"] < start
        test = (df["entry_time"] >= start) & (df["entry_time"] <= end)
        if train.sum() < 200 or test.sum() == 0:
            continue
        tr_idx = np.where(train)[0]
        cut = tr_idx[int(len(tr_idx) * 0.75)]
        fit, val = tr_idx[tr_idx < cut], tr_idx[tr_idx >= cut]
        params = dict(max_depth=3, learning_rate=0.05, max_iter=200, min_samples_leaf=25, l2_regularization=1.0,
                      random_state=0)
        m1 = HistGradientBoostingClassifier(**params).fit(X.iloc[fit], y.iloc[fit])
        pv = m1.predict_proba(X.iloc[val])[:, 1]
        best_t, best_r = 0.0, df["r"].iloc[val].sum()          # threshold 0 = take everything
        for t in np.arange(0.40, 0.71, 0.02):
            keep = pv >= t
            if keep.sum() >= max(15, 0.15 * len(val)) and df["r"].iloc[val][keep].sum() > best_r:
                best_t, best_r = float(t), float(df["r"].iloc[val][keep].sum())
        model = HistGradientBoostingClassifier(**params).fit(X.iloc[tr_idx], y.iloc[tr_idx])
        p = model.predict_proba(X[test])[:, 1]
        part = df[test].assign(p=p, keep=p >= best_t, threshold=best_t, month=str(m))
        oos.append(part)
        live = part[part.config.isin(LIVE)]
        print(f"  {m}: train {len(tr_idx)} (threshold {best_t:.2f}) | live signals {len(live)}: "
              f"baseline {stats(live['r'])['totalR']}R -> filtered {stats(live.loc[live.keep, 'r'])['totalR']}R "
              f"({int(live.keep.sum())} taken)", flush=True)
        last_model, last_test = model, test
    o = pd.concat(oos)
    print(f"\nWALK-FORWARD OUT-OF-SAMPLE {o.month.min()}..{o.month.max()} (model never saw these trades)")
    for c in list(LIVE) + [k for k in CONFIGS if k not in LIVE]:
        oc = o[o.config == c]
        print(f"  {c:10s} baseline  {stats(oc['r'])}")
        print(f"  {'':10s} filtered  {stats(oc.loc[oc.keep, 'r'])}")
    both = o[o.config.isin(LIVE)]
    print(f"  {'live both':10s} baseline  {stats(both['r'])}")
    print(f"  {'':10s} filtered  {stats(both.loc[both.keep, 'r'])}")
    print("\nby symbol (live configs, filtered):")
    for s in SYMBOLS:
        x = both[both.symbol == s]
        print(f"  {s:9s} baseline {stats(x['r'])['totalR']:>7}R  filtered {stats(x.loc[x.keep, 'r'])['totalR']:>7}R "
              f"({int(x.keep.sum())}/{len(x)})")
    imp = permutation_importance(last_model, X[last_test], y[last_test], n_repeats=10, random_state=0)
    order = np.argsort(-imp.importances_mean)[:10]
    print("\ntop features (last month, permutation importance):")
    for i in order:
        print(f"  {X.columns[i]:16s} {imp.importances_mean[i]:+.4f}")


if __name__ == "__main__":
    main()
