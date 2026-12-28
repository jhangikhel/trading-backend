"""
Live Trading Scheduler (runs every 10 minutes)
=================================================
Runs the SAME strategies, with the SAME code, as the backtests
(strategy_core.py): the price-action strategy (strategy_pa.py), the SMC
order-block/FVG strategy (smc.py), Breakouts (strategy_bo.py) and the 4H
Build-up break (strategy_bu.py). On each tick, for every symbol:
  1. Pull fresh 4H/1H candles (fetch_data.py; daily ones once a UTC day).
  2. Open position: targets / trailing stop / time exit (exit_manager.py:
     72h, Build-up break 12 days).
  3. Flat: for each strategy, evaluate the newest CLOSED 1H bar (Build-up
     break: 4H bar, with the daily trend) exactly like the backtest evaluates
     bar i (plan from the 300 closed bars before it, signal on the bar
     itself) - once per bar. The first strategy with a
     signal opens the position at market (one position per symbol), sized
     by the Risk Management risk %, with T1 at least 1.5x the stop distance.
     As in the portfolio backtest, a bar is decided only at its close: not
     if a position was open on the symbol when it closed, not once an
     earlier strategy's entry or risk-gate skip took the symbol's turn, and
     not when first seen long after its close (FRESH_FOR).
  4. Every decision - trade or skip, and why - goes to the decision log.

SAFETY: this module NEVER places a live order unless the strategy's own mode
(risk_manager.strategy_mode, set on the Strategies page) is "live" AND valid
credentials are configured AND the position passes every check in
risk_manager.can_open_new_position(). There is no code path that places a
real order for a strategy in "paper" mode; a strategy set to "off" is not
run at all, and Breakout and Build-up break are paper only.
"""
import json
import os
import traceback
from datetime import datetime, timedelta, timezone

import pandas as pd
from sqlalchemy import select
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

import app_logger
import delta_costs
import exit_manager
import liq_guard
import strategy_core
import trail_rules
from smc import SMC
from strategy_pa import PriceAction
from strategy_bo import Breakout
from strategy_bu import BuildUp
from trade_rules import split_contracts
import db
from db import scheduler_state
import fetch_data
from analyze import (
    find_swings, ema, compute_rsi, compute_volume_ma, analyze_df, build_trade_plan,
    is_bullish_confirmation, is_bearish_confirmation, is_volume_confirmed,
)
import risk_manager as rm
import credential_store as cs
from delta_broker import DeltaBroker, DeltaBrokerError

SYMBOLS = list(fetch_data.ASSETS.keys())  # kept in sync with fetch_data.py's asset list
DATA_DIR = os.path.join(os.path.dirname(__file__), "data")
INTERVAL_MINUTES = 10
# A 1H candle is only used once it has settled: Delta's candle right after the
# close can still differ slightly from the final one the backtest downloads
# (seen flipping a close-sensitive confirmation). Checks run at minute 3, 13,
# 23, ... of every hour, and a bar counts as closed only SETTLE after its close.
SETTLE = timedelta(minutes=3)
CYCLE_MINUTES = "3,13,23,33,43,53"
# A closed candle is decided only while it is fresh: by the cycle 3 minutes
# after its close, or one of the next two if those failed. A candle first seen
# later (the scheduler stopped or the backend down for a while, a strategy just
# switched on) is left undecided: the backtest decides a candle at its close
# and fills at that price, not hours later.
FRESH_FOR = timedelta(minutes=25)
RSI_NEUTRAL = 50.0
VOLUME_MULT = 1.0

# All scheduler status (running flag, timing, and per-symbol snapshots) is
# mirrored to the scheduler_state table (single row) after every cycle and
# every start/stop, so the dashboard can inspect it and a backend restart can
# tell whether the scheduler was supposed to be running.
_scheduler = None
_last_run = {"ts": None, "ok": None, "error": None}
_symbol_snapshots = {}  # symbol -> {bias, current_price, last_action, last_reason, updated_at}


def _load_status_file():
    """Last persisted scheduler status ({} if never saved / DB unreachable)."""
    try:
        with db.begin() as conn:
            row = conn.execute(select(scheduler_state).where(scheduler_state.c.id == 1)).first()
    except Exception:
        traceback.print_exc()
        return {}
    if not row:
        return {}
    return {
        "running": bool(row.running),
        "interval_minutes": row.interval_minutes,
        "next_run": row.next_run,
        "last_run": row.last_run,
        "symbols": row.symbols or {},
        "updated_at": db.iso(row.updated_at),
    }


def _save_status_file(data):
    """Upsert of the single scheduler_state row (one transaction)."""
    values = {
        "running": bool(data.get("running")),
        "interval_minutes": data.get("interval_minutes"),
        "next_run": str(data["next_run"]) if data.get("next_run") is not None else None,
        "last_run": data.get("last_run"),
        "symbols": data.get("symbols"),
        "updated_at": db.now_utc(),
    }
    with db.begin() as conn:
        done = conn.execute(scheduler_state.update().where(scheduler_state.c.id == 1).values(**values)).rowcount
        if not done:
            conn.execute(scheduler_state.insert().values(id=1, **values))


def _persist_status():
    _save_status_file({
        "running": is_running(),
        "interval_minutes": INTERVAL_MINUTES,
        "next_run": _next_run_time(),
        "last_run": _last_run,
        "symbols": _symbol_snapshots,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    })


LIVE_EQUITY_MISSING = {
    "no_credentials": "no Delta Exchange credentials are saved",
    "no_usd_balance": "Delta Exchange reports no USD balance",
    "broker_error": "the Delta Exchange balance couldn't be read",
}


def _current_equity(mode):
    """(equity, source). Paper: starting paper equity + all-time realized paper P&L.
    Live: the account balance on Delta Exchange; (None, reason) when it can't be
    read - the live entry is then skipped (never sized from the paper amount).
    reason: a LIVE_EQUITY_MISSING key."""
    cfg = rm.get_config()
    if mode == "paper":
        return cfg["paper_starting_equity"] + rm.total_paper_pnl(), "paper"

    creds = cs.load_credentials()
    if not creds:
        return None, "no_credentials"
    try:
        broker = DeltaBroker(creds["api_key"], creds["api_secret"], creds["environment"])
        balances = broker.get_balances()
        usd_balance = next((b for b in balances if b.get("asset_symbol") in ("USD", "USDT")), None)
        balance = float(usd_balance["balance"]) if usd_balance and usd_balance.get("balance") is not None else None
        if balance is not None:
            rm.note_live_balance(balance)   # the first read of the day: the live daily loss limit's start equity
            return balance, "live"
        return None, "no_usd_balance"
    except Exception as e:
        app_logger.log_warning("scheduler", f"Delta balance read failed - live entries are skipped: {e}")
        return None, "broker_error"


STRATEGIES = [PriceAction(), SMC()]   # checked in this order; the first signal on a symbol trades


def refresh_strategies():
    """Rebuild the strategies in place (same list object, so importers see it):
    PriceAction() re-reads the configured entry window; a strategy set to Off
    on the Strategies page is left out (Breakout, Build-up break: when switched
    off). If the settings can't be read, the list stays as it was."""
    try:
        cfg = rm.get_config()
        strategies = [s for s in (PriceAction(), SMC()) if rm.strategy_mode(s.name, cfg) != "off"]
    except Exception as e:
        app_logger.log_error("scheduler", f"Could not read the strategy settings, strategies unchanged: {e}")
        return
    try:
        if cfg.get("breakout_enabled"):
            strategies.append(Breakout.configured())
    except Exception:
        pass
    if cfg.get("buildup_enabled"):
        strategies.append(BuildUp())
    STRATEGIES[:] = strategies


def _load_candles(symbol):
    """The candles fetch_data.main() just saved (1H + 4H, UTC)."""
    df_1h = pd.read_csv(os.path.join(DATA_DIR, f"{symbol}_1h.csv"), parse_dates=["datetime"])
    df_4h = pd.read_csv(os.path.join(DATA_DIR, f"{symbol}_4h.csv"), parse_dates=["datetime"])
    return df_1h, df_4h


_daily = {}   # symbol -> (UTC date, daily candles): the 4H strategy's daily trend, fetched once a day
DAILY_LOOKBACK = 400 * 86400   # > the 300 confirmed daily candles of its window (TRAIL_WINDOW_4H)


def _daily_candles(symbol, now):
    """Delta's daily candles (UTC days, the ones the 4h backtest uses), re-fetched
    when the UTC date changes; the last good copy if a fetch fails."""
    day = now.date()
    cached = _daily.get(symbol)
    if cached and cached[0] == day:
        return cached[1]
    try:
        df = fetch_data.fetch_candles(symbol, "1d", DAILY_LOOKBACK)
    except Exception:
        if cached:
            return cached[1]
        raise
    _daily[symbol] = (day, df)
    return df


def _signal(strategy, symbol, df_1h, df_4h, now):
    """live_signal on the strategy's own candles: 1H + 4H, or 4H + daily for a 4H strategy
    (None if its daily candles can't be read: that strategy waits, the others still run)."""
    if getattr(strategy, "timeframe", "1h") == "4h":
        try:
            df_1d = _daily_candles(symbol, now)
        except Exception as e:
            app_logger.log_warning("scheduler", f"{symbol}: daily candles failed, {strategy.label} skipped: {e}")
            return None
        return strategy_core.live_signal(strategy, symbol, df_4h, df_1d, now=now, timeframe="4h")
    return strategy_core.live_signal(strategy, symbol, df_1h, df_4h, now=now)


def _utc(t):
    """pd.Timestamp in UTC (a naive time is UTC)."""
    t = pd.Timestamp(t)
    return t.tz_localize("UTC") if t.tzinfo is None else t.tz_convert("UTC")


def _bar_close(strategy, bar_time):
    """When the strategy's candle that opened at bar_time closed (1H; Build-up break 4H)."""
    tf = strategy_core.TIMEFRAMES[getattr(strategy, "timeframe", "1h")]
    return _utc(bar_time) + strategy_core.LTF_LEN[tf["ltf"]]


def _ago(delta):
    minutes = int(delta.total_seconds() // 60)
    return f"{minutes // 60}h {minutes % 60:02d}m" if minutes >= 60 else f"{minutes} min"


def _not_to_decide(strategy, symbol, bar_time, last_close):
    """Why the strategy must not decide this newly seen closed candle; None: decide
    it, "" : it was decided already (the decision log has it, e.g. from before a
    restart). The portfolio backtest decides a symbol's candle once, at its close,
    and only if no position was open on the symbol then. last_close: when a
    position on the symbol was last closed (rm.last_close_time)."""
    if rm.bar_decided(symbol, strategy.name, bar_time):
        return ""
    close = _bar_close(strategy, bar_time)
    late = pd.Timestamp(datetime.now(timezone.utc)) - close
    if late > FRESH_FOR:
        return (f"not checked: first seen {_ago(late)} after its close, too late to trade "
                f"(the backtest decides a candle at its close)")
    if last_close is not None and _utc(last_close) >= close:
        return (f"not checked: a position was open on {symbol} when it closed (closed "
                f"{_utc(last_close):%Y-%m-%d %H:%M} UTC); the backtest doesn't decide such a candle either")
    return None


def _mark_price(symbol):
    return float(fetch_data.fetch_ticker(symbol)["mark_price"])


def _open_from_setup(symbol, strategy, setup, mode, equity, equity_source, cfg, bar_time=None):
    """Opens a position for a backtest-identical signal at the CURRENT price
    (the signal is confirmed on the closed 1H bar, so live/paper fills at
    market). Returns (action, text) or raises to be logged by the caller."""
    side = "buy" if setup["side"] == "BUY" else "sell"
    if equity is None:
        return "skip", (f"{strategy.label}: signal, but {LIVE_EQUITY_MISSING.get(equity_source, equity_source)} - "
                        f"live entry skipped (it is never sized from the paper amount)")
    price = _mark_price(symbol)
    # Same fill rule as the backtest (strategy_core.market_entry): market at the
    # confirmation bar's close, skip if past SL/T1, T1 >= 1.5x the stop distance.
    filled, why_not = strategy_core.market_entry(setup, price, min_stop_pct=float(cfg.get("min_stop_pct") or 0))
    if filled is None:
        return "skip", f"{strategy.label}: signal on the closed bar, but {why_not}"
    sl, t1, t2, t3, moved = filled["sl"], filled["t1"], filled["t2"], filled["t3"], filled["targets_moved"]
    size, risk_amount = rm.compute_position_size(equity, cfg["risk_per_trade_pct"], price, sl)
    levels = f"SL={sl:.4f} T1={t1:.4f} T2={t2:.4f} T3={t3:.4f}{' (targets moved out to 1.5R)' if moved else ''}"
    tags = {"strategy": strategy.name, "setup": setup.get("setup"), "confluence": setup.get("confluence")}
    if mode == "paper":
        # Liquidation guard: leverage from the stop distance, then the margin cap.
        leverage, lev_info = liq_guard.choose_leverage(symbol, price, sl, cfg,
                                                       contracts=liq_guard.paper_contracts(symbol, size))
        ok, why, _ = liq_guard.margin_check("paper", size * price, leverage, cfg, equity=equity, symbol=symbol)
        if not ok:
            return "skip", f"{strategy.label}: signal, but {why}"
        # A market order: filled at Delta's best ask (buy) / bid (sell) now (the mark if Delta has no quote).
        fill, src = delta_costs.touch(symbol, side, fallback=price)
        rm.open_position(symbol, side, fill, sl, t1, size, order_ids={"paper": True, **tags},
                         take_profit_2=t2, take_profit_3=t3, strategy=strategy.name, leverage=leverage,
                         profit_lock=filled.get("profit_lock"), trail=trail_rules.futures_trail(strategy.name, cfg))
        guard = liq_guard.after_paper_entry(symbol, cfg)
        text = (f"[{strategy.label}] PAPER {side.upper()} {symbol} @ {fill:.4f} (Delta's {src}; mark {price:.4f}) "
                f"{levels} size={size:.6f} "
                f"{liq_guard.leverage_note(lev_info)}{guard} (signal level {setup['entry_price']:.4f}; "
                f"{setup.get('confluence')})")
        rm.log_decision(symbol, "PAPER_ENTRY", text, {"bar_time": bar_time, "equity": equity, "equity_source": equity_source,
                                                      "risk_amount": risk_amount, "strategy": strategy.name,
                                                      "leverage": lev_info})
        return "paper_entry", text
    creds = cs.load_credentials()
    if not creds:
        return "error", "Mode is 'live' but no credentials are configured - entry skipped."
    broker = DeltaBroker(creds["api_key"], creds["api_secret"], creds["environment"])
    product = broker.get_product(symbol)
    contract_value = float(product.get("contract_value", 1) or 1)
    lots = max(1, round(size / contract_value))
    leverage, lev_info = liq_guard.choose_leverage(symbol, price, sl, cfg, product=product, contracts=lots)
    ok, why, _ = liq_guard.margin_check("live", lots * contract_value * price, leverage, cfg, broker=broker,
                                        symbol=symbol)
    if not ok:
        return "skip", f"{strategy.label}: signal, but {why}"
    ok, why = liq_guard.opposite_check(broker, symbol, side)
    if not ok:
        return "skip", f"{strategy.label}: signal, but {why}"
    broker.set_leverage(product["id"], leverage)   # raises -> no entry with an unknown margin
    order_resp = broker.place_multi_target_entry(
        product_id=product["id"], size=lots, side=side, entry_type="market_order", stop_loss_price=sl,
        targets=list(zip((t1, t2, t3), split_contracts(lots))))
    order_resp.update(product_id=product["id"], **tags)
    # Booked at Delta's average fill price and the commission Delta charged (the mark / Delta's rate if not reported).
    fill, fee = delta_costs.order_fill(broker, order_resp.get("entry"))
    entry = fill or price
    rm.open_position(symbol, side, entry, sl, t1, lots, order_ids=order_resp, take_profit_2=t2, take_profit_3=t3,
                     strategy=strategy.name, leverage=leverage, profit_lock=filled.get("profit_lock"),
                     entry_fee=fee, fee_src="delta" if fee is not None else None,
                     trail=trail_rules.futures_trail(strategy.name, cfg))
    guard = liq_guard.verify_after_fill(broker, symbol, cfg)
    at = f"{entry:.4f} (Delta's fill; mark {price:.4f})" if fill else f"~{price:.4f} (mark; Delta reported no fill yet)"
    text = (f"[{strategy.label}] LIVE {side.upper()} {symbol} @ {at} {levels} lots={lots} "
            f"split={split_contracts(lots)} {liq_guard.leverage_note(lev_info)}{guard}")
    rm.log_decision(symbol, "LIVE_ENTRY", text, {"bar_time": bar_time, "equity": equity, "equity_source": equity_source,
                                                 "risk_amount": risk_amount, "order_ids": order_resp,
                                                 "strategy": strategy.name, "leverage": lev_info})
    return "live_entry", text


def run_cycle():
    """One scan of all symbols (every 10 minutes, or via run-once).

    Exits: every open position goes through exit_manager (targets, trailing
    stop, time exit) - the price monitor also does this every 15 s.
    Entries: each strategy is evaluated ONCE per newly closed 1H bar (4H for
    Build-up break), with exactly the backtest's rules (strategy_core.live_signal),
    and only when the portfolio backtest would decide that bar (_not_to_decide;
    an entry or risk-gate skip ends the symbol's turn on the bar for the
    strategies after it)."""
    global _last_run
    results = []
    refresh_strategies()  # picks up the entry-window setting (header button)
    rm.ensure_today_row(rm.get_config()["paper_starting_equity"])
    try:
        fetch_data.main()
    except Exception as e:
        _last_run = {"ts": datetime.now(timezone.utc).isoformat(), "ok": False, "error": f"Data fetch failed: {e}"}
        rm.log_decision("ALL", "ERROR", f"Data fetch failed, cycle aborted: {e}")
        app_logger.log_error("scheduler", f"Data fetch failed, cycle aborted: {e}", {"traceback": traceback.format_exc()})
        _persist_status()
        return {"ok": False, "error": str(e), "results": []}

    cfg = rm.get_config()
    equities = {}   # mode -> (equity, source): each strategy sizes from its own mode's equity, read once a cycle

    def equity_for(m):
        if m not in equities:
            equities[m] = _current_equity(m)
        return equities[m]

    def _snapshot(symbol, action, reason, current_price=None, bias=None):
        prev = _symbol_snapshots.get(symbol) or {}
        _symbol_snapshots[symbol] = {
            "bias": bias if bias is not None else prev.get("bias"),
            "current_price": current_price if current_price is not None else prev.get("current_price"),
            "last_action": action, "last_reason": reason,
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "last_bars": prev.get("last_bars", {}),
        }

    for symbol in SYMBOLS:
        try:
            position = rm.get_open_position(symbol)
            if position:
                price = _mark_price(symbol)
                events = exit_manager.manage_position(position, price)
                for ev in events:
                    results.append({"symbol": symbol, "action": ev["action"], "pnl": ev["pnl"]})
                if events:
                    _snapshot(symbol, events[-1]["action"].upper(), events[-1]["text"], price)
                still = rm.get_open_position(symbol)
                if still and not events:
                    nxt = still.get("next_target")
                    text = (f"Position open ({still.get('strategy') or 'manual'}): stop {still['stop_loss']:g}"
                            f"{' (trailing)' if still.get('trailing_active') else ''}"
                            + (f", next target {nxt:g}" if nxt is not None else ""))
                    rm.log_decision(symbol, "HOLD", text, {"current_price": price, "targets_hit": still.get("targets_hit")},
                                    strategy=still.get("strategy"))
                    results.append({"symbol": symbol, "action": "hold"})
                    _snapshot(symbol, "HOLD", text, price)
                continue

            df_1h, df_4h = _load_candles(symbol)
            snap = _symbol_snapshots.get(symbol) or {}
            last_bars = dict(snap.get("last_bars") or {})
            decided = False
            noted = False        # this cycle put a decision on the symbol's snapshot
            not_checked = []     # candles left undecided this cycle, and why
            last_close = []      # when a position on the symbol was last closed (read once, when needed)

            def mark(name, bar_time):
                last_bars[name] = bar_time
                _symbol_snapshots[symbol] = {**(_symbol_snapshots.get(symbol) or {}), "last_bars": last_bars}

            def end_turn(k, bar_time, how):
                """An entry or risk-gate skip took the symbol's turn: the strategies after
                it don't decide their candle that closed at the same time later either
                (the backtest doesn't decide it). Build-up break's 4H candle closes with
                every 4th 1H one."""
                close = _bar_close(STRATEGIES[k], bar_time)
                for later in STRATEGIES[k + 1:]:
                    try:
                        s2 = _signal(later, symbol, df_1h, df_4h, datetime.now(timezone.utc) - SETTLE)
                        t2 = s2 and s2["bar_time"]
                        if t2 and last_bars.get(later.name) != t2 and _bar_close(later, t2) >= close:
                            mark(later.name, t2)
                            why = f"not checked: {how} took {symbol}'s turn on it"
                            not_checked.append(f"[{later.label}] {t2}: {why}")
                            results.append({"symbol": symbol, "action": "not_checked", "strategy": later.name,
                                            "reason": why})
                    except Exception as e:   # never undoes the decision just made
                        app_logger.log_warning("scheduler", f"{symbol}: {later.label}'s candle not marked: {e}")

            for k, strategy in enumerate(STRATEGIES):
                sig = _signal(strategy, symbol, df_1h, df_4h, datetime.now(timezone.utc) - SETTLE)
                if sig is None:
                    continue
                bar_time = sig["bar_time"]
                plan = sig["plan"] or {}
                bias = plan.get("bias")
                if bar_time is None or last_bars.get(strategy.name) == bar_time:
                    continue  # this closed bar was already evaluated for this strategy
                mark(strategy.name, bar_time)
                try:
                    if not last_close:
                        last_close.append(rm.last_close_time(symbol))
                    why_not = _not_to_decide(strategy, symbol, bar_time, last_close[0])
                except Exception as e:   # the log / trades can't be read: decide it, as before
                    why_not = None
                    app_logger.log_warning("scheduler", f"{symbol}: could not check whether {strategy.label} may decide "
                                                        f"{bar_time}, deciding it: {e}")
                if why_not is not None:
                    if why_not:
                        not_checked.append(f"[{strategy.label}] {bar_time}: {why_not}")
                        results.append({"symbol": symbol, "action": "not_checked", "strategy": strategy.name,
                                        "reason": why_not})
                    continue
                if not sig["setup"]:
                    why = ("touched the level but failed the confirmation filters" if sig["rejected"]
                           else "no level touch on the closed bar")
                    rm.log_decision(symbol, "NO_SIGNAL", sig["decision"]["reason"], {"strategy": strategy.name},
                                    strategy=strategy.name, bar_time=bar_time)
                    results.append({"symbol": symbol, "action": "no_signal", "strategy": strategy.name})
                    _snapshot(symbol, "NO_SIGNAL", f"[{strategy.label}] {why}", float(sig["bar"]["close"]), bias)
                    noted = True
                    continue
                # The strategy's own mode (Strategies page); Breakout and Build-up break are paper only.
                mode = "paper" if strategy.name in rm.PAPER_ONLY else rm.strategy_mode(strategy.name, cfg)
                if mode == "off":
                    continue
                if mode == "live":
                    equity_for(mode)   # the balance first: it gives the live daily loss limit its start equity
                allowed, deny_reason = rm.can_open_new_position(symbol, mode)
                if not allowed:
                    rm.log_decision(symbol, "SKIP", f"[{strategy.label}] {bar_time}: signal, but {deny_reason}",
                                    strategy=strategy.name, bar_time=bar_time)
                    results.append({"symbol": symbol, "action": "skip", "reason": deny_reason})
                    _snapshot(symbol, "SKIP", deny_reason, None, bias)
                    noted = decided = True
                    end_turn(k, bar_time, f"{strategy.label}'s risk-gate skip")
                    break
                try:
                    equity, equity_source = equity_for(mode)
                    action, text = _open_from_setup(symbol, strategy, sig["setup"], mode, equity, equity_source, cfg,
                                                    bar_time=bar_time)
                except DeltaBrokerError as e:
                    action, text = "error", f"Live order failed: {e}"
                    app_logger.log_error("scheduler", f"Live order failed for {symbol}: {e}", {"symbol": symbol})
                if action in ("skip", "error"):
                    rm.log_decision(symbol, action.upper(), text, {"strategy": strategy.name}, bar_time=bar_time)
                results.append({"symbol": symbol, "action": action, "strategy": strategy.name})
                _snapshot(symbol, action.upper(), text, None, bias)
                noted = True
                if action in ("paper_entry", "live_entry"):
                    decided = True
                    end_turn(k, bar_time, f"{strategy.label}'s entry")
                    break
            if not_checked:
                app_logger.log_info("scheduler", f"{symbol}: " + "; ".join(not_checked))
                if not noted:
                    _snapshot(symbol, "WAIT", "; ".join(not_checked))
            elif not decided and not (_symbol_snapshots.get(symbol) or {}).get("last_action"):
                _snapshot(symbol, "WAIT", "Waiting for the next closed 1H bar.")

        except Exception as e:
            traceback.print_exc()
            rm.log_decision(symbol, "ERROR", f"Unhandled exception during cycle: {e}")
            app_logger.log_error("scheduler", f"Unhandled exception during cycle for {symbol}: {e}",
                                 {"symbol": symbol, "traceback": traceback.format_exc()})
            results.append({"symbol": symbol, "action": "error", "reason": str(e)})
            _snapshot(symbol, "ERROR", f"Unhandled exception during cycle: {e}")

    _last_run = {"ts": datetime.now(timezone.utc).isoformat(), "ok": True, "error": None}
    _persist_status()
    return {"ok": True, "error": None, "results": results}


def start_scheduler():
    global _scheduler
    if _scheduler and _scheduler.running:
        return False
    rm.ensure_today_row(rm.get_config()["paper_starting_equity"])
    _scheduler = BackgroundScheduler(timezone="UTC")
    _scheduler.add_job(run_cycle, CronTrigger(minute=CYCLE_MINUTES, timezone="UTC"), id="trading_cycle",
                        next_run_time=datetime.now(timezone.utc))
    _scheduler.start()
    _persist_status()
    return True


def stop_scheduler():
    global _scheduler
    if _scheduler and _scheduler.running:
        _scheduler.shutdown(wait=False)
        _scheduler = None
        _persist_status()
        return True
    return False


def is_running():
    return bool(_scheduler and _scheduler.running)


def _next_run_time():
    if _scheduler and _scheduler.running:
        job = _scheduler.get_job("trading_cycle")
        if job and job.next_run_time:
            return job.next_run_time.isoformat()
    return None


def get_schedule_status():
    """Full scheduler status for the dashboard: running flag, timing, and
    a per-symbol snapshot (bias/current price/last action/last reason).
    Falls back to the on-disk JSON snapshot for `symbols` if the in-memory
    cache is empty (e.g. right after a process restart, before the first
    cycle has run again)."""
    symbols = _symbol_snapshots or _load_status_file().get("symbols", {})
    return {
        "running": is_running(),
        "interval_minutes": INTERVAL_MINUTES,
        "next_run": _next_run_time(),
        "last_run": _last_run,
        "symbols": symbols,
    }


def restore_scheduler_if_needed():
    """Called once at API startup: if the persisted JSON status says the
    scheduler was running before the last shutdown/restart, start it again
    automatically so an unattended backend restart doesn't silently stop
    trading. No-op if the status file doesn't exist or says not-running."""
    persisted = _load_status_file()
    # Remember which closed bars were already evaluated, so a restart can't
    # act twice on the same signal.
    for symbol, snap in (persisted.get("symbols") or {}).items():
        if isinstance(snap, dict):
            _symbol_snapshots.setdefault(symbol, snap)
    if persisted.get("running"):
        start_scheduler()
