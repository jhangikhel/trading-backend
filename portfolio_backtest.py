"""
Live-portfolio backtest: the live strategies together, with the live scheduler's rules
=====================================================================================
The per-strategy backtests (strategy_core.run_backtest) replay ONE strategy on
every symbol with no limits. Live trading (trading_scheduler.run_cycle) runs
Price Action, SMC and, when they are switched on, Breakout and Build-up break
TOGETHER under portfolio rules, so it takes fewer and different trades. This
replays exactly that, hour by hour across all symbols:

  1. exits first: every open position runs through the same exit rules as
     the engine (65/25/10, trailing stop, 72h time exit; Build-up break 12
     days, as exit_manager.max_hold); each part is booked to equity and to
     the day's realized P&L when it happens
  2. then entries, symbol by symbol (live order): a symbol with an open
     position is not evaluated; strategies in live order (Price Action, SMC,
     Breakout, Build-up break) - the same decide() and market_entry() as live.
     A 4H strategy (Build-up break) is decided on its own candles, 4H with the
     daily trend, as the scheduler runs it: only on the bar whose close is a
     4H candle's close, with that 4H candle; its trade's exits then run on the
     portfolio's bars like every other trade:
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
from fetch_data_range import PAIRS
from smc import SMC
from strategy_bu import BuildUp
from strategy_pa import PriceAction


def live_strategies():
    """The strategies the scheduler trades, in its order (trading_scheduler.refresh_strategies):
    a strategy set to Off on the Strategies page is left out; Breakout and Build-up break
    only when they are switched on."""
    out = [PriceAction(), SMC()]
    try:
        import risk_manager as rm
        cfg = rm.get_config()
    except Exception:
        return out
    try:
        out = [s for s in out if rm.strategy_mode(s.name, cfg) != "off"]
        if cfg.get("breakout_enabled"):
            from strategy_bo import Breakout
            out.append(Breakout.configured())
    except Exception:
        pass
    if cfg.get("buildup_enabled"):
        out.append(BuildUp())
    return out


def own_timeframe(strategy, timeframe):
    """'4h' for a 4H strategy (Build-up break: 4H entries, daily trend) in a 15m / 1h portfolio: it is
    decided on its own candles, as the scheduler runs it. None: it uses the portfolio's candles."""
    return "4h" if getattr(strategy, "timeframe", None) == "4h" and timeframe != "4h" else None


def hold_bars(strategy, timeframe):
    """The time exit in candles of the portfolio's timeframe: the strategy's own hold_hours (Build-up
    break: 288h, exit_manager.max_hold) or strategy_core.MAX_HOLD_BARS."""
    hours = getattr(strategy, "hold_hours", None)
    if not hours:
        return sc.MAX_HOLD_BARS
    return max(1, round(pd.Timedelta(hours=hours) / sc.LTF_LEN[sc.TIMEFRAMES[timeframe]["ltf"]]))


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
    bar - from strategy_core.bars_and_plans (plan_cache), like every backtest.
    A strategy on its own candles (own_timeframe) goes in `own` instead:
    {index of the portfolio bar that closes with its candle: (that candle, the
    plan to test it)}.
    trails: the optional trailing stop-loss's (close, ATR(14)) at each candle close, by portfolio bar index:
    "_" = the portfolio's candles, a strategy on its own candles under its name (only the bars its candle
    closes with)."""
    import trail_rules
    symbol, data_dir, timeframe, strategies = job
    try:
        df_1h, df_4h = sc._load_pair(data_dir, symbol, timeframe)
    except FileNotFoundError:
        return symbol, {}, {}, {}, {}
    if len(df_1h) < 50 or len(df_4h) < 20:
        return symbol, {}, {}, {}, {}
    bars, plans, own = {}, {}, {}
    for s in strategies:
        if own_timeframe(s, timeframe):
            continue
        analysed = sc.bars_and_plans(s, symbol, df_1h, df_4h, timeframe=timeframe)
        plans[s.name] = {i + 1: plan for i, (_, plan) in analysed.items()}
        for i, (bar, _) in analysed.items():
            bars.setdefault(pd.Timestamp(bar["datetime"]), (i, bar))
    if not bars:                                 # only strategies on their own candles: plain bars for the exits
        rows = df_1h.reset_index(drop=True).to_dict("records")
        for i in range(min(sc.TRAIL_WINDOW_1H, len(rows) - 1), len(rows)):
            bars[pd.Timestamp(rows[i]["datetime"])] = (i, rows[i])
    index_at = {t: i for t, (i, _) in bars.items()}
    atr = trail_rules.atr_of(df_1h.reset_index(drop=True))
    trails = {"_": {i: (float(bar["close"]), atr[i]) for i, bar in bars.values()}}
    step = sc.LTF_LEN[sc.TIMEFRAMES[timeframe]["ltf"]]
    for s in strategies:
        tf = own_timeframe(s, timeframe)
        if not tf:
            continue
        own[s.name] = {}
        trails[s.name] = {}
        try:
            df_e, df_t = sc._load_pair(data_dir, symbol, tf)
        except FileNotFoundError:
            continue
        if len(df_e) < 50 or len(df_t) < 20:
            continue
        span = sc.LTF_LEN[sc.TIMEFRAMES[tf]["ltf"]]
        analysed = sc.bars_and_plans(s, symbol, df_e, df_t, timeframe=tf)
        atr_e = trail_rules.atr_of(df_e.reset_index(drop=True))
        for j, (cbar, _) in analysed.items():    # every own candle's close, for the trail of an open trade
            i = index_at.get(pd.Timestamp(cbar["datetime"]) + span - step)
            if i is not None:
                trails[s.name][i] = (float(cbar["close"]), atr_e[j])
        for j, (_, plan) in analysed.items():
            tested = analysed.get(j + 1)         # the candle this plan tests
            if tested is None:
                continue
            i = index_at.get(pd.Timestamp(tested[0]["datetime"]) + span - step)
            if i is not None:
                own[s.name][i] = (tested[0], plan)
    return symbol, bars, plans, own, trails


def simulate(symbol_data, from_date, to_date, risk_pct, max_positions, daily_loss_pct, start_equity, symbols,
             min_stop_pct=0.0, liq_cfg=None, strategies=None, timeframe="1h", trail_by=None):
    """Hour-by-hour replay. Returns (trades, decisions, curve, equity, max_dd).
    trail_by: {strategy name: ATR multiple} of the strategies with the optional trailing stop-loss on.
    liq_cfg: the risk config whose leverage / leverage_stocks / liq_buffer_x /
    max_margin_pct the liquidation guard applies (None: no margin model).
    strategies: the ones _build analysed (default: live_strategies())."""
    strategies = live_strategies() if strategies is None else strategies
    holds = {s.name: hold_bars(s, timeframe) for s in strategies}
    if liq_cfg is not None:
        import liq_guard          # local: it pulls in the broker / database modules
        max_margin_pct = liq_guard.settings(liq_cfg)["max_margin_pct"]
    start = pd.Timestamp(from_date, tz="UTC")
    end = pd.Timestamp(to_unix(to_date, end_of_day=True), unit="s", tz="UTC")
    trail_by = trail_by or {}
    times = sorted({t for _, bars, *_ in symbol_data.values() for t in bars})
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
            trails = symbol_data[symbol][4]
            trail = (trails.get(trade["strategy"]) if trade["strategy"] in trails else trails.get("_", {})).get(i) \
                if trade.get("trail_atr") else None
            done = sc.step_exits(trade, bar, i, t, hold_bars=holds.get(trade["strategy"], sc.MAX_HOLD_BARS),
                                 trail=trail)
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
            _, bars, plans, own, _ = symbol_data[symbol]
            if symbol in open_trades or t not in bars:
                continue
            i, bar = bars[t]
            for s in strategies:
                if s.name in own:                    # a 4H strategy: only when its candle closes, on that candle
                    sbar, plan = own[s.name].get(i, (None, None))
                else:
                    sbar, plan = bar, plans.get(s.name, {}).get(i)
                if plan is None:
                    continue
                d = sc.decide(s, plan, sbar)
                row = {"bar_time": d["bar_time"], "symbol": symbol, "strategy": s.name, "side": None,
                       "price": float(sbar["close"])}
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
                setup, why_not = sc.market_entry(d["setup"], float(sbar["close"]), min_stop_pct=min_stop_pct)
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
                if trail_by.get(s.name):
                    open_trades[symbol]["trail_atr"] = float(trail_by[s.name])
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
                           daily_loss_pct=None, start_equity=None, symbols=None, timeframe="1h", trail="saved"):
    """Fetches history, replays the live portfolio and stores the run like the
    other backtests. Settings default to the live Risk Config.
    trail: the optional trailing stop-loss - "saved" = each strategy's setting (as live), True / False = on / off
    for every strategy. Returns (summary, trades, equity_curve, data_dir)."""
    import trail_rules
    import liq_guard
    import risk_manager as rm
    cfg = rm.get_config()
    guard = liq_guard.settings(cfg)
    strategies = live_strategies()
    hours = sc.LTF_LEN[sc.TIMEFRAMES[timeframe]["ltf"]] / pd.Timedelta(hours=1)
    settings = {
        "risk_per_trade_pct": float(risk_pct if risk_pct is not None else cfg.get("risk_per_trade_pct", 2.0)),
        "max_concurrent_positions": int(max_positions if max_positions is not None else cfg.get("max_concurrent_positions", 3)),
        "max_daily_loss_pct": float(daily_loss_pct if daily_loss_pct is not None else cfg.get("max_daily_loss_pct", 8.0)),
        "start_equity": float(start_equity if start_equity is not None else cfg.get("paper_starting_equity", 1000.0)),
        "min_stop_pct": float(cfg.get("min_stop_pct") or 0),
        "max_leverage": guard["max_leverage"], "max_leverage_stocks": guard["max_leverage_stocks"],
        "liq_buffer_x": guard["buffer_x"], "max_margin_pct": guard["max_margin_pct"],
        "strategies": [s.name for s in strategies],
        # each strategy's candles (a 4H strategy keeps its own) and time exit in hours
        "strategy_timeframes": {s.name: own_timeframe(s, timeframe) or timeframe for s in strategies},
        "time_exit_hours": {s.name: round(hold_bars(s, timeframe) * hours, 2) for s in strategies},
        "symbols": list(symbols or sc.SYMBOLS),
    }
    if trail == "saved":
        trail_by = {s.name: trail_rules.futures_trail(s.name, cfg)[0] for s in strategies}
    else:
        trail_by = {s.name: trail_rules.ATR_X if trail else None for s in strategies}
    trail_by = {k: v for k, v in trail_by.items() if v}
    settings["trailing_sl"] = trail_by        # {strategy: ATR multiple} with the trailing stop-loss on
    symbols = settings["symbols"]
    portfolio = Portfolio(strategies, settings)
    if run_id is None:
        tag = "" if timeframe == "1h" else f"{timeframe}_"
        run_id = f"{portfolio.run_prefix}{tag}{from_date}_{to_date}_{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}"
    own_tfs = sorted({own_timeframe(s, timeframe) for s in strategies} - {None})
    data_dir = fetch_range_for_backtest(from_date, to_date, run_id, timeframe=timeframe,
                                        extra=tuple(r for tf in own_tfs for r in PAIRS[tf]))
    sc.warm_cache([s for s in strategies if not own_timeframe(s, timeframe)], symbols, data_dir, timeframe=timeframe)
    for tf in own_tfs:
        sc.warm_cache([s for s in strategies if own_timeframe(s, timeframe) == tf], symbols, data_dir, timeframe=tf)
    jobs = [(s, data_dir, timeframe, strategies) for s in symbols]
    try:
        with ProcessPoolExecutor(max_workers=max(1, min(len(jobs), os.cpu_count() or 1)),
                                 initializer=sc.low_priority) as pool:
            built = list(pool.map(_build, jobs))
    except Exception:
        built = [_build(j) for j in jobs]
    symbol_data = {sym: (sym, bars, plans, own, trails) for sym, bars, plans, own, trails in built}
    trades, decisions, curve, equity, max_dd = simulate(
        symbol_data, from_date, to_date, settings["risk_per_trade_pct"], settings["max_concurrent_positions"],
        settings["max_daily_loss_pct"], settings["start_equity"], symbols, settings["min_stop_pct"], liq_cfg=cfg,
        strategies=strategies, timeframe=timeframe, trail_by=trail_by)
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
