"""
Which indicator changes make the price-action strategy better?

Tunes on one period and verifies on a later, untouched period:
  1. baseline (no filters) and every single filter on the TUNE period
  2. greedy forward selection: repeatedly add the filter that most improves
     the profit factor without increasing the max drawdown (and keeping at
     least MIN_TRADES trades); stop when nothing improves
  3. baseline vs the selected set on the VERIFY period (never used to choose)

Same engine, sizing and exits as the real backtests (strategy_core).
Run from the repo root:
  python research/smc_filters.py [tune_from tune_to verify_from verify_to]
      [--base rejection] [--candidates ltf,htf,cooldown]
--base filters are always on; only --candidates are tried on top of them.
"""
import json
import os
import sys
from concurrent.futures import ProcessPoolExecutor

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pandas as pd  # noqa: E402

import strategy_core  # noqa: E402
from fetch_data_range import fetch_range_for_backtest, to_unix  # noqa: E402
from strategy_pa import OPTIONS as FILTERS, PriceAction  # noqa: E402

MIN_TRADES = 25


def _sim(job):
    filters, symbol, data_dir = job
    df_1h = pd.read_csv(os.path.join(data_dir, f"{symbol}_1h.csv"), parse_dates=["datetime"])
    df_4h = pd.read_csv(os.path.join(data_dir, f"{symbol}_4h.csv"), parse_dates=["datetime"])
    strategy = PriceAction(options=filters)
    df_15m = strategy_core.load_ltf(data_dir, symbol) if getattr(strategy, "needs_ltf", False) else None
    return strategy_core.simulate_symbol(strategy, symbol, df_1h, df_4h, df_15m)[0]


def evaluate(configs, data_dir, from_date):
    """{config: metrics} for every filter set, symbols x configs in parallel."""
    jobs = [(tuple(sorted(c)), s, data_dir) for c in configs for s in strategy_core.SYMBOLS]
    with ProcessPoolExecutor(max_workers=os.cpu_count() or 2) as pool:
        results = list(pool.map(_sim, jobs))
    from_unix = to_unix(from_date)
    out = {}
    for c in configs:
        key = tuple(sorted(c))
        trades = [t for (cfg, _, _), res in zip(jobs, results) if cfg == key for t in res
                  if pd.Timestamp(t["entry_time"]).timestamp() >= from_unix]
        out[key] = metrics(sorted(trades, key=lambda t: t["entry_time"]))
    return out


def metrics(trades):
    equity = peak = strategy_core.START_CAPITAL
    max_dd = 0.0
    gross_win = gross_loss = 0.0
    for t in trades:
        risk = equity * strategy_core.RISK_PER_TRADE
        dist = abs(t["entry_price"] - t["sl"])
        if dist <= 0:
            continue
        pnl = risk / dist * (t["exit_price"] - t["entry_price"]) * (1 if t["side"] == "BUY" else -1)
        equity += pnl
        gross_win += max(pnl, 0)
        gross_loss += max(-pnl, 0)
        peak = max(peak, equity)
        max_dd = max(max_dd, (peak - equity) / peak * 100 if peak > 0 else 0)
    wins = sum(1 for t in trades if t["exit_reason"] in ("T1", "T2", "T3"))
    losses = sum(1 for t in trades if t["exit_reason"] == "SL")
    return {
        "trades": len(trades),
        "win_rate": round(wins / (wins + losses) * 100, 1) if wins + losses else 0.0,
        "profit_factor": float(round(gross_win / gross_loss, 2)) if gross_loss else (99.0 if gross_win else 0.0),
        "return_pct": float(round((equity / strategy_core.START_CAPITAL - 1) * 100, 1)),
        "max_dd_pct": float(round(max_dd, 1)),
    }


def name(cfg):
    return "+".join(cfg) or "baseline"


def main():
    argv = sys.argv[1:]
    opts = {}
    for flag in ("--base", "--candidates"):
        if flag in argv:
            k = argv.index(flag)
            opts[flag] = tuple(x for x in argv[k + 1].split(",") if x)
            del argv[k:k + 2]
    base = opts.get("--base", ())
    candidates = opts.get("--candidates", tuple(f for f in FILTERS if f not in base))
    tune_from, tune_to, ver_from, ver_to = argv if len(argv) == 4 else ("2026-07-17", "2026-11-13", "2026-11-14", "2026-12-13")
    ltf = any(f == "ltf" for f in base + candidates)
    tag = "_15m" if ltf else ""
    tune_dir = fetch_range_for_backtest(tune_from, tune_to, f"research_pa_tune_{tune_from}_{tune_to}{tag}", with_15m=ltf)
    ver_dir = fetch_range_for_backtest(ver_from, ver_to, f"research_pa_verify_{ver_from}_{ver_to}{tag}", with_15m=ltf)
    base = tuple(sorted(base))

    print(f"\nTUNE {tune_from}..{tune_to}  (base: {name(base)})")
    singles = evaluate([base] + [tuple(sorted(base + (f,))) for f in candidates], tune_dir, tune_from)
    for cfg, m in singles.items():
        print(f"  {name(cfg):<34} {m}")

    chosen, best = base, singles[base]
    while True:
        cands = [tuple(sorted(chosen + (f,))) for f in candidates if f not in chosen]
        if not cands:
            break
        res = evaluate(cands, tune_dir, tune_from)
        ok = {c: m for c, m in res.items()
              if m["trades"] >= MIN_TRADES and m["profit_factor"] > best["profit_factor"]
              and m["max_dd_pct"] <= best["max_dd_pct"]}
        for c, m in res.items():
            print(f"  try {name(c):<30} {m}{'  <- improves' if c in ok else ''}")
        if not ok:
            break
        chosen = max(ok, key=lambda c: ok[c]["profit_factor"])
        best = ok[chosen]
        print(f"  => keep {name(chosen)}")

    print(f"\nSELECTED: {name(chosen)}  (tune: {best})")
    print(f"\nVERIFY {ver_from}..{ver_to} (never used for choosing)")
    cfgs = list(dict.fromkeys([(), base, chosen] + [tuple(sorted(base + (f,))) for f in candidates]))
    verify = evaluate(cfgs, ver_dir, ver_from)
    for cfg, m in verify.items():
        print(f"  {name(cfg):<34} {m}")
    print("\nJSON " + json.dumps({"selected": list(chosen), "tune": best, "tune_base": singles[base],
                                   "verify": {name(c): m for c, m in verify.items()}}, default=float))


if __name__ == "__main__":
    main()
