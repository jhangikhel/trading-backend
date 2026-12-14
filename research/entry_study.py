"""
Which ENTRY method keeps the strategies' edge with realistic fills?

The backtest fills a signal at the level inside the touching 1H bar; live
trading waits for that bar to close (confirmation) and buys at market. With
live-style fills both strategies lose most of their edge (research/fill_check.py).
This compares entry methods that can really be traded, with the SAME plans,
exits (65/25/10, trailing stop, 72h time exit) and sizing as the engine:

  level          current backtest: fill at the level in the touching bar
                 (not achievable live together with a close confirmation)
  close          what live does now: market order at the confirmation bar's close
  retest_N       after the confirmation bar closes, a LIMIT order rests at the
                 level for the next N bars; fills only if price comes back
                 (cancelled if T1 or the stop is reached first)
  touch_confirm  a LIMIT order rests at the level BEFORE the bar; if the bar
                 touches it, it fills; at the bar's close, if the confirmation
                 failed, exit at the close (small loss/gain)

Fees (Delta Exchange, assumption): taker 0.05% (market orders, stops),
maker 0.02% (limit orders: limit entries and targets). Conservative intrabar
rules: on a fill bar only the stop is checked (assumed hit after the fill if
the bar reaches it); targets count from the next bar.

Plans are built once per symbol (the slow part) and replayed per method.
Run from the repo root:
  python research/entry_study.py DATA_DIR SELECT_FROM SELECT_TO VERIFY_FROM VERIFY_TO
"""
import os
import sys
from concurrent.futures import ProcessPoolExecutor

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pandas as pd  # noqa: E402

import strategy_core as sc  # noqa: E402
from smc import SMC  # noqa: E402
from strategy_pa import PriceAction  # noqa: E402
from trade_rules import enforce_min_reward  # noqa: E402

SYMBOLS = ["BTCUSD", "ETHUSD", "SOLUSD", "XAUTUSD", "SLVONUSD"]
TAKER, MAKER = 0.0005, 0.0002
METHODS = ["level", "close", "retest_2", "retest_4", "retest_8", "touch_confirm"]


def strategies(kind):
    """(confirmed strategy, raw strategy without the close confirmation)."""
    if kind == "pa":
        return PriceAction(), PriceAction(use_filters=False, use_volume_filter=False)
    conf = SMC()
    return conf, SMC(tuple(f for f in conf.filters if f != "rejection"))


def build(job):
    """Bars and plans of one symbol (plans[i] is the plan used to test bar i)."""
    kind, symbol, data_dir = job
    df_1h = pd.read_csv(os.path.join(data_dir, f"{symbol}_1h.csv"), parse_dates=["datetime"])
    df_4h = pd.read_csv(os.path.join(data_dir, f"{symbol}_4h.csv"), parse_dates=["datetime"])
    conf, _ = strategies(kind)
    win = sc._Windows(df_1h, df_4h)
    n = len(win.df_1h)
    bars, plans = {}, {}
    for i in range(min(sc.TRAIL_WINDOW_1H, n - 1), n):
        prepared = win.h1(i)
        bars[i] = prepared.iloc[-1]
        plans[i + 1] = sc.plan_at(conf, symbol, win, i, prepared_h1=prepared)
    return kind, symbol, bars, plans


def _open(setup, entry, i, now, fill):
    buy = setup["side"] == "BUY"
    t1, t2, t3, _ = enforce_min_reward("buy" if buy else "sell", entry, setup["sl"], setup["t1"], setup["t2"], setup["t3"])
    return {"symbol": None, "side": setup["side"], "entry_time": str(now), "entry_bar": i, "entry_price": entry,
            "sl": setup["sl"], "t1": t1, "t2": t2, "t3": t3, "current_sl": setup["sl"], "remaining": 1.0,
            "targets_hit": 0, "exits": [], "entry_fee": TAKER if fill == "market" else MAKER}


def _stopped_on_fill_bar(t, bar):
    return (bar["low"] <= t["sl"]) if t["side"] == "BUY" else (bar["high"] >= t["sl"])


def simulate(kind, symbol, bars, plans, method):
    conf, raw = strategies(kind)
    idx = sorted(bars)
    trades, open_t, pending = [], None, None
    for i in idx:
        bar, now = bars[i], bars[i]["datetime"]
        if open_t is not None:
            if sc.step_exits(open_t, bar, i, now):
                trades.append(open_t)
                open_t = None
            continue
        if pending is not None:                                   # resting retest limit order
            s, expires = pending
            buy = s["side"] == "BUY"
            if (bar["high"] >= s["t1"]) if buy else (bar["low"] <= s["t1"]):
                pending = None                                    # ran to T1 without us
            elif (bar["low"] <= s["entry_price"]) if buy else (bar["high"] >= s["entry_price"]):
                px = min(float(bar["open"]), s["entry_price"]) if buy else max(float(bar["open"]), s["entry_price"])
                t = _open(s, px, i, now, "limit")
                pending = None
                if _stopped_on_fill_bar(t, bar):
                    sc._exit_part(t, "SL", t["sl"], 1.0, now)
                    sc._finish(t, now, 0)
                    trades.append(t)
                else:
                    open_t = t
                continue
            elif i >= expires:
                pending = None
            if pending is not None:
                continue
        plan = plans.get(i)
        if plan is None:
            continue
        if method == "touch_confirm":
            touch, _ = raw.signal(plan, bar)
            if not touch:
                continue
            t = _open(touch, touch["entry_price"], i, now, "limit")
            if _stopped_on_fill_bar(t, bar):
                sc._exit_part(t, "SL", t["sl"], 1.0, now)
                sc._finish(t, now, 0)
                trades.append(t)
                continue
            ok, _ = conf.signal(plan, bar)
            if not ok:
                sc._exit_part(t, "UNCONFIRMED", float(bar["close"]), 1.0, now)
                sc._finish(t, now, 0)
                t["exit_fee"] = TAKER
                trades.append(t)
                continue
            open_t = t
            continue
        setup, _ = conf.signal(plan, bar)
        if not setup:
            continue
        if method == "level":
            open_t = _open(setup, setup["entry_price"], i, now, "limit")
        elif method == "close":
            px = float(bar["close"])
            buy = setup["side"] == "BUY"
            if (setup["sl"] < px < setup["t1"]) if buy else (setup["t1"] < px < setup["sl"]):
                open_t = _open(setup, px, i, now, "market")
        else:                                                     # retest_N
            pending = (setup, i + int(method.split("_")[1]))
    for t in trades:
        t["symbol"] = symbol
    return trades


def metrics(trades, start):
    """Compounding, 5% risk per trade, fees included."""
    trades = sorted((t for t in trades if pd.Timestamp(t["entry_time"]) >= pd.Timestamp(start, tz="UTC")),
                    key=lambda t: t["entry_time"])
    equity = peak = sc.START_CAPITAL
    max_dd = gw = gl = 0.0
    wins = losses = 0
    for t in trades:
        dist = abs(t["entry_price"] - t["sl"])
        if dist <= 0:
            continue
        risk = equity * sc.RISK_PER_TRADE
        units = risk / dist
        d = 1 if t["side"] == "BUY" else -1
        gross = sum(units * e["fraction"] * (e["price"] - t["entry_price"]) * d for e in t["exits"])
        fees = units * t["entry_price"] * t["entry_fee"] + sum(
            units * e["fraction"] * e["price"] * (MAKER if e["reason"] in ("T1", "T2", "T3") else TAKER) for e in t["exits"])
        pnl = gross - fees
        equity += pnl
        gw += max(pnl, 0)
        gl += max(-pnl, 0)
        peak = max(peak, equity)
        max_dd = max(max_dd, (peak - equity) / peak * 100 if peak > 0 else 0)
        wins += pnl > 0
        losses += pnl <= 0
    n = wins + losses
    return {"trades": n, "win_rate": round(wins / n * 100, 1) if n else 0.0,
            "profit_factor": round(gw / gl, 2) if gl else (99.0 if gw else 0.0),
            "return_pct": round((equity / sc.START_CAPITAL - 1) * 100, 1), "max_dd_pct": round(max_dd, 1)}


def main():
    data_dir, sel_from, sel_to, ver_from, ver_to = sys.argv[1:6]
    jobs = [(k, s, data_dir) for k in ("pa", "smc") for s in SYMBOLS]
    with ProcessPoolExecutor(max_workers=os.cpu_count() or 2) as pool:
        built = list(pool.map(build, jobs))
    print("plans built", flush=True)
    for kind in ("pa", "smc"):
        print(f"\n=== {'Price Action (adx)' if kind == 'pa' else 'SMC (rejection + htf)'} ===")
        for m in METHODS:
            all_trades = []
            for k, symbol, bars, plans in built:
                if k == kind:
                    all_trades += simulate(k, symbol, bars, plans, m)
            sel = [t for t in all_trades if t["entry_time"] <= f"{sel_to} 23:59"]
            ver = [t for t in all_trades if t["entry_time"] >= ver_from]
            print(f"  {m:14s} SELECT {sel_from}..{sel_to} {metrics(sel, sel_from)}")
            print(f"  {'':14s} VERIFY {ver_from}..{ver_to} {metrics(ver, ver_from)}", flush=True)


if __name__ == "__main__":
    main()
