"""
Live-portfolio backtest: both strategies together, with the live scheduler's rules
==================================================================================
The per-strategy backtests (strategy_core.run_backtest) replay ONE strategy on
every symbol with no limits. Live trading (trading_scheduler.run_cycle) runs
Price Action and SMC TOGETHER under portfolio rules, so it takes fewer and
different trades. This replays exactly that, hour by hour across all symbols:

  1. exits first: every open position runs through the same exit rules as
     the engine (65/25/10, trailing stop, 72h time exit); each part is booked
     to equity and to the day's realized P&L when it happens
  2. then entries, symbol by symbol (live order): a symbol with an open
     position is not evaluated; strategies in live order (Price Action, then
     SMC) - the same decide() and market_entry() as live:
       - no signal -> NO_SIGNAL, next strategy
       - signal but a risk gate blocks it (max open positions, daily loss
         circuit breaker) -> SKIP, and the symbol's turn ends (as live)
       - signal but the price is past SL/T1 at the close -> SKIP, next strategy
       - otherwise: open at the bar's close, size = equity x risk% / stop
         distance; the symbol's turn ends
  3. risk settings default to the live Risk Config (risk per trade, max
     concurrent positions, daily loss limit, paper starting equity)
  4. liquidation guard (liq_guard, as live): each entry's leverage is chosen
     from its stop distance (liquidation >= liq_buffer_x x the stop away,
     within the max leverage of its class); the entry is skipped (next
     strategy, as live) when its margin would take the margin locked over
     max_margin_pct of equity or past the free equity. A bar that opens past
     a stop fills it at the open; if that is past the liquidation price the
     trade is LIQUIDATED at the bankruptcy price (strategy_core.step_exits).

The daily loss limit uses UTC days and the start-of-day equity, as
risk_manager.is_daily_breaker_tripped. Decisions are stored per strategy with
the same (symbol, strategy, bar_time) keys as live, so the Live vs Backtest
comparison matches it trade for trade.
"""
import os
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime, timezone

import pandas as pd

import analysis_store
import strategy_core as sc
from trade_rules import bankruptcy_price, exit_fee_rate, liquidation_price, margin_verdict, taker_fee
from fetch_data_range import fetch_range_for_backtest, to_unix
from smc import SMC
from strategy_pa import PriceAction


def live_strategies():
    """The strategies the scheduler trades, in its order (trading_scheduler.STRATEGIES):
    a strategy set to Off on the Strategies page is left out; the Breakout strategy
    only when it is switched on."""
    out = [PriceAction(), SMC()]
    try:
        import risk_manager as rm
        from strategy_bo import Breakout
        cfg = rm.get_config()
        out = [s for s in out if rm.strategy_mode(s.name, cfg) != "off"]
        if cfg.get("breakout_enabled"):
            out.append(Breakout.configured())
    except Exception:
        pass
    return out


class Portfolio:
    """Summary 'strategy' for the combined run."""
    name = "portfolio"
    run_prefix = "portfolio_"

    def __init__(self, strategies, settings):
        self.label = "Live portfolio: " + " + ".join(s.label for s in strategies)
        self.tiers = tuple(t for s in strategies for t in s.tiers)
        self.settings = settings

    def summary_flags(self):
        return {"portfolio_rules": self.settings}


def _build(job):
    """One symbol: closed 1H bars and, per strategy, the plan used to test each
    bar - from strategy_core.bars_and_plans (plan_cache), like every backtest."""
    symbol, data_dir, timeframe = job
    try:
        df_1h, df_4h = sc._load_pair(data_dir, symbol, timeframe)
    except FileNotFoundError:
        return symbol, {}, {}
    if len(df_1h) < 50 or len(df_4h) < 20:
        return symbol, {}, {}
    bars, plans = {}, {}
    for s in live_strategies():
        analysed = sc.bars_and_plans(s, symbol, df_1h, df_4h, timeframe=timeframe)
        plans[s.name] = {i + 1: plan for i, (_, plan) in analysed.items()}
        for i, (bar, _) in analysed.items():
            bars.setdefault(pd.Timestamp(bar["datetime"]), (i, bar))
    return symbol, bars, plans


def simulate(symbol_data, from_date, to_date, risk_pct, max_positions, daily_loss_pct, start_equity, symbols,
             min_stop_pct=0.0, liq_cfg=None):
    """Hour-by-hour replay. Returns (trades, decisions, curve, equity, max_dd).
    liq_cfg: the risk config whose leverage / leverage_stocks / liq_buffer_x /
    max_margin_pct the liquidation guard applies (None: no margin model)."""
    strategies = live_strategies()
    if liq_cfg is not None:
        import liq_guard          # local: it pulls in the broker / database modules
        max_margin_pct = liq_guard.settings(liq_cfg)["max_margin_pct"]
    start = pd.Timestamp(from_date, tz="UTC")
    end = pd.Timestamp(to_unix(to_date, end_of_day=True), unit="s", tz="UTC")
    times = sorted({t for _, bars, _ in symbol_data.values() for t in bars})
    equity = peak = float(start_equity)
    max_dd = 0.0
    open_trades, trades, decisions = {}, [], []
    curve = [{"time": from_date, "equity": equity}]
    days = {}                                    # UTC date -> [start_equity, realized_pnl]

    def book(trade, parts_before, when):
        nonlocal equity, peak, max_dd
        d = 1 if trade["side"] == "BUY" else -1
        for e in trade["exits"][parts_before:]:
            fee = trade["units"] * e["fraction"] * e["price"] * exit_fee_rate(e["reason"], trade["symbol"])
            trade["fees"] += fee
            pnl = trade["units"] * e["fraction"] * (e["price"] - trade["entry_price"]) * d - fee
            trade["pnl"] += pnl
            equity += pnl
            day = days.setdefault(when.date(), [equity - pnl, 0.0])
            day[1] += pnl
            peak = max(peak, equity)
            max_dd = max(max_dd, (peak - equity) / peak * 100 if peak > 0 else 0.0)
            curve.append({"time": str(when), "equity": round(equity, 2)})

    for t in times:
        if t > end:
            break
        live_window = t >= start
        closed_at = t + pd.Timedelta(hours=1)                 # decisions happen at the bar's close
        # 1. exits
        for symbol in symbols:
            trade = open_trades.get(symbol)
            bars = symbol_data[symbol][1]
            if trade is None or t not in bars:
                continue
            i, bar = bars[t]
            before = len(trade["exits"])
            done = sc.step_exits(trade, bar, i, t)
            book(trade, before, closed_at)
            if done:
                trade["pnl"] = round(trade["pnl"], 2)
                trade["equity_after"] = round(equity, 2)
                trade["r_multiple"] = round(trade["pnl"] / trade["risk_amount"], 2) if trade["risk_amount"] else 0
                trades.append(trade)
                del open_trades[symbol]
        if not live_window:
            continue
        # 2. entries (live order)
        day = days.setdefault(closed_at.date(), [equity, 0.0])
        for symbol in symbols:
            bars, plans = symbol_data[symbol][1], symbol_data[symbol][2]
            if symbol in open_trades or t not in bars:
                continue
            i, bar = bars[t]
            for s in strategies:
                plan = plans[s.name].get(i)
                if plan is None:
                    continue
                d = sc.decide(s, plan, bar)
                row = {"bar_time": d["bar_time"], "symbol": symbol, "strategy": s.name, "side": None,
                       "price": float(bar["close"])}
                if not d["setup"]:
                    decisions.append({**row, "action": "NO_SIGNAL", "reason": d["reason"]})
                    continue
                gate = None
                if len(open_trades) >= max_positions:
                    gate = f"Max concurrent positions reached ({max_positions})."
                elif day[0] and -day[1] / day[0] * 100 >= daily_loss_pct:
                    gate = f"Daily loss circuit breaker tripped ({-day[1] / day[0] * 100:.2f}% >= {daily_loss_pct}%)."
                if gate:
                    decisions.append({**row, "action": "SKIP", "reason": f"[{s.label}] {d['bar_time']}: signal, but {gate}"})
                    break
                setup, why_not = sc.market_entry(d["setup"], float(bar["close"]), min_stop_pct=min_stop_pct)
                if setup is None:
                    decisions.append({**row, "action": "SKIP",
                                      "reason": f"[{s.label}] {d['bar_time']}: signal on the closed bar, but {why_not}"})
                    continue
                risk = equity * risk_pct / 100
                dist = abs(setup["entry_price"] - setup["sl"])
                guard = {}
                if liq_cfg is not None:              # leverage from the stop distance, then the margin cap (as live)
                    side = "buy" if setup["side"] == "BUY" else "sell"
                    notional = risk / dist * setup["entry_price"]
                    lev, info = liq_guard.choose_leverage(symbol, setup["entry_price"], setup["sl"], liq_cfg,
                                                          contracts=liq_guard.paper_contracts(symbol, risk / dist))
                    used = sum(o["units"] * o["remaining"] * o["entry_price"] / o["leverage"]
                               for o in open_trades.values() if o.get("leverage"))
                    ok, why = margin_verdict(notional / lev, notional * taker_fee(symbol), equity, used, equity - used,
                                             max_margin_pct, lev)
                    if not ok:
                        decisions.append({**row, "action": "SKIP",
                                          "reason": f"[{s.label}] {d['bar_time']}: signal, but {why}"})
                        continue
                    guard = {"leverage": lev, "leverage_limited_by": info["limited_by"],
                             "margin": round(notional / lev, 2),
                             "liq_price": liquidation_price(side, setup["entry_price"], lev, info["mm_pct"] / 100),
                             "bankruptcy_price": bankruptcy_price(side, setup["entry_price"], lev)}
                entry_fee = risk / dist * setup["entry_price"] * taker_fee(symbol)      # market entry, Delta's rate
                equity -= entry_fee
                days.setdefault(closed_at.date(), [equity + entry_fee, 0.0])[1] -= entry_fee
                open_trades[symbol] = {
                    "symbol": symbol, "strategy": s.name, "entry_time": str(t), "entry_bar": i, **setup,
                    "current_sl": setup["sl"], "remaining": 1.0, "targets_hit": 0, "exits": [],
                    "units": risk / dist, "position_size": risk / dist, "risk_amount": round(risk, 2),
                    "equity_before": round(equity + entry_fee, 2), "pnl": -entry_fee, "fees": entry_fee,
                    **guard,
                }
                decisions.append({**row, "action": "ENTRY", "side": setup["side"], "price": setup["entry_price"],
                                  "reason": d["reason"].replace(f"@ {d['setup']['entry_price']:g}",
                                                                f"@ {setup['entry_price']:g} (market at the close)")})
                break
    for symbol, trade in open_trades.items():                 # still open at the end
        bars = symbol_data[symbol][1]
        last_t = max(bars)
        i, bar = bars[last_t]
        before = len(trade["exits"])
        sc._exit_part(trade, "OPEN", float(bar["close"]), trade["remaining"], last_t)
        book(trade, before, last_t)
        sc._finish(trade, last_t, i - trade["entry_bar"], still_open=True)
        trade["pnl"] = round(trade["pnl"], 2)
        trade["r_multiple"] = round(trade["pnl"] / trade["risk_amount"], 2) if trade["risk_amount"] else 0
        trades.append(trade)
    trades.sort(key=lambda x: x["entry_time"])
    decisions.sort(key=lambda x: (x["bar_time"], x["symbol"]))
    return trades, decisions, curve, equity, max_dd


def guard_summary(trades, decisions):
    """Liquidation-guard counts of a run: entries skipped by the margin cap / free equity, stops filled at a
    gapped open, liquidations, and the leverage used."""
    levs = [t["leverage"] for t in trades if t.get("leverage")]
    return {
        "skipped_by_margin": sum(1 for d in decisions if d["action"] == "SKIP"
                                 and ("margin cap" in d["reason"] or "not enough free balance" in d["reason"])),
        "stops_filled_at_gap": sum(1 for t in trades if t.get("gap_fill")),
        "liquidations": sum(1 for t in trades if any(e["reason"] == "LIQUIDATED" for e in t["exits"])),
        "avg_leverage": round(sum(levs) / len(levs), 1) if levs else None,
        "leverage_lowered_by_stop": sum(1 for t in trades if t.get("leverage_limited_by") == "stop distance"),
    }


def run_portfolio_backtest(from_date, to_date, run_id=None, risk_pct=None, max_positions=None,
                           daily_loss_pct=None, start_equity=None, symbols=None, timeframe="1h"):
    """Fetches history, replays the live portfolio and stores the run like the
    other backtests. Settings default to the live Risk Config.
    Returns (summary, trades, equity_curve, data_dir)."""
    import liq_guard
    import risk_manager as rm
    cfg = rm.get_config()
    guard = liq_guard.settings(cfg)
    settings = {
        "risk_per_trade_pct": float(risk_pct if risk_pct is not None else cfg.get("risk_per_trade_pct", 2.0)),
        "max_concurrent_positions": int(max_positions if max_positions is not None else cfg.get("max_concurrent_positions", 3)),
        "max_daily_loss_pct": float(daily_loss_pct if daily_loss_pct is not None else cfg.get("max_daily_loss_pct", 8.0)),
        "start_equity": float(start_equity if start_equity is not None else cfg.get("paper_starting_equity", 1000.0)),
        "min_stop_pct": float(cfg.get("min_stop_pct") or 0),
        "max_leverage": guard["max_leverage"], "max_leverage_stocks": guard["max_leverage_stocks"],
        "liq_buffer_x": guard["buffer_x"], "max_margin_pct": guard["max_margin_pct"],
        "strategies": [s.name for s in live_strategies()],
        "symbols": list(symbols or sc.SYMBOLS),
    }
    symbols = settings["symbols"]
    portfolio = Portfolio(live_strategies(), settings)
    if run_id is None:
        tag = "" if timeframe == "1h" else f"{timeframe}_"
        run_id = f"{portfolio.run_prefix}{tag}{from_date}_{to_date}_{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}"
    data_dir = fetch_range_for_backtest(from_date, to_date, run_id, timeframe=timeframe)
    sc.warm_cache(live_strategies(), symbols, data_dir, timeframe=timeframe)
    jobs = [(s, data_dir, timeframe) for s in symbols]
    try:
        with ProcessPoolExecutor(max_workers=max(1, min(len(jobs), os.cpu_count() or 1)),
                                 initializer=sc.low_priority) as pool:
            built = list(pool.map(_build, jobs))
    except Exception:
        built = [_build(j) for j in jobs]
    symbol_data = {sym: (sym, bars, plans) for sym, bars, plans in built}
    trades, decisions, curve, equity, max_dd = simulate(
        symbol_data, from_date, to_date, settings["risk_per_trade_pct"], settings["max_concurrent_positions"],
        settings["max_daily_loss_pct"], settings["start_equity"], symbols, settings["min_stop_pct"], liq_cfg=cfg)
    summary = sc.per_hour(sc.summarize(portfolio, trades, equity, max_dd), timeframe)
    start_eq = settings["start_equity"]
    by_strategy = {}
    for name in settings["strategies"]:
        st = [t for t in trades if t["strategy"] == name]
        w, l, wr = sc._stats(st)
        by_strategy[name] = {"trades": len(st), "wins": len(w), "losses": len(l), "win_rate": round(wr, 1),
                             "total_pnl": round(sum(t["pnl"] for t in st), 2)}
    summary.update({
        "run_id": run_id, "from_date": from_date, "to_date": to_date,
        "timeframe": timeframe, "timeframe_label": sc.TIMEFRAMES[timeframe]["label"],
        "start_capital": start_eq, "risk_per_trade_pct": settings["risk_per_trade_pct"],
        "total_return_pct": round((equity - start_eq) / start_eq * 100, 2),
        "signals_rejected_by_filters": sum(1 for d in decisions if d["action"] == "NO_SIGNAL"
                                           and "failed the confirmation filters" in d["reason"]),
        "skipped_by_risk_gates": sum(1 for d in decisions if d["action"] == "SKIP" and "signal, but" in d["reason"]
                                     and ("Max concurrent" in d["reason"] or "circuit breaker" in d["reason"])),
        "skipped_past_levels": sum(1 for d in decisions if d["action"] == "SKIP" and "already past" in d["reason"]),
        **guard_summary(trades, decisions),
        "by_strategy": by_strategy, "decisions_logged": len(decisions),
    })
    analysis_store.save_backtest(summary, trades, curve, decisions=decisions)
    return summary, trades, curve, data_dir
