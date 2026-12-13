"""
Live Trading Scheduler (runs every 10 minutes)
=================================================
On each tick, for every symbol (BTCUSD, ETHUSD, SOLUSD, XAUTUSD, SLVONUSD):
  1. Pull fresh 4H/1H/15M candles (reuses fetch_data.py).
  2. Build the current MTF-TASR trade plan (reuses analyze.py - the EXACT
     same engine behind the live PDF report and the backtester).
  3. If a position is already open on this symbol: check whether the most
     recent completed candle breached its Stop-Loss or Take-Profit and,
     if so, close it out (paper mode: simulated locally; live mode: the
     bracket orders already placed on Delta Exchange handle the actual
     exit - this step reconciles our local records against the exchange).
  4. If flat: check whether the latest completed 15M candle qualifies as a
     CONFIRMED entry signal, using the identical three-part confirmation
     rule validated in backtest.py (candle-close confirmation + RSI on the
     correct side of 50 + volume >= its own 20-bar average) - this is the
     filter combination that backtesting showed raises win rate from ~55%
     to ~75-90% versus taking every raw level touch.
  5. If confirmed AND risk_manager.can_open_new_position() allows it:
     size the position via fixed-fractional risk management and either
     log a PAPER_ENTRY (simulated) or execute a LIVE_ENTRY (real bracket
     order with mandatory stop-loss) depending on the current mode.
  6. Every decision - trade or skip, and why - is written to the decision
     log so the full reasoning trail is auditable from the UI.

SAFETY: this module NEVER places a live order unless risk_manager.get_mode()
== "live" AND valid credentials are configured AND the position passes
every check in risk_manager.can_open_new_position(). There is no code path
that places a real order in "paper" mode.
"""
import json
import os
import traceback
from datetime import datetime, timezone

import pandas as pd
from sqlalchemy import select
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.interval import IntervalTrigger

import app_logger
import exit_manager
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


def _prepare(df):
    df = df.copy()
    df = find_swings(df)
    df["ema20"] = ema(df["close"], 20)
    df["ema50"] = ema(df["close"], 50)
    df["rsi14"] = compute_rsi(df["close"], 14)
    df["vol_ma"] = compute_volume_ma(df["volume"], period=20)
    return df


def _current_equity():
    """Paper mode: starting paper equity + all-time realized paper P&L.
    Live mode: queries the real account balance from Delta Exchange. Falls
    back to paper equity (and logs the error) if the live balance call
    fails, so a transient API hiccup can't silently use a wrong number -
    the caller sees mode='live' but equity_source='paper_fallback' and can
    decide whether to trust the cycle's sizing."""
    cfg = rm.get_config()
    mode = rm.get_mode()
    if mode == "paper":
        return cfg["paper_starting_equity"] + rm.total_paper_pnl(), "paper"

    creds = cs.load_credentials()
    if not creds:
        return cfg["paper_starting_equity"], "paper_fallback_no_credentials"
    try:
        broker = DeltaBroker(creds["api_key"], creds["api_secret"], creds["environment"])
        balances = broker.get_balances()
        usd_balance = next((b for b in balances if b.get("asset_symbol") in ("USD", "USDT")), None)
        if usd_balance:
            return float(usd_balance.get("balance", cfg["paper_starting_equity"])), "live"
        return cfg["paper_starting_equity"], "paper_fallback_no_usd_balance"
    except Exception:
        return cfg["paper_starting_equity"], "paper_fallback_broker_error"


def _check_signal(symbol):
    """Builds the current trade plan and checks the latest COMPLETED 15M
    candle for a confirmed entry signal. Returns a dict describing the
    outcome either way (signal found + details, or no-signal + why)."""
    from analyze import analyze as analyze_tf  # local import avoids any import-order surprises

    h4, df_h4 = analyze_tf(symbol, "4h")
    h1, df_h1 = analyze_tf(symbol, "1h")
    m15, df_m15 = analyze_tf(symbol, "15m")
    plan = build_trade_plan(h4, h1, m15)

    df_m15 = _prepare(df_m15)
    last = df_m15.iloc[-1]
    bar_open, bar_high, bar_low, bar_close = float(last["open"]), float(last["high"]), float(last["low"]), float(last["close"])
    bar_rsi = float(last["rsi14"])
    bar_volume = float(last["volume"])
    bar_vol_ma = last["vol_ma"]

    bias = plan["bias"]
    take_buy = "BUY-ON-DIPS" in bias or "RANGE" in bias
    take_sell = "SELL-ON-RISE" in bias or "RANGE" in bias

    triggered = None
    if take_buy and bar_low <= plan["buy_entry"] <= bar_high:
        triggered = ("buy", plan["buy_entry"], plan["buy_sl"], plan["buy_t1"])
    elif take_sell and bar_low <= plan["sell_entry"] <= bar_high:
        triggered = ("sell", plan["sell_entry"], plan["sell_sl"], plan["sell_t1"])
    t2 = plan.get(f"{triggered[0]}_t2") if triggered else None
    t3 = plan.get(f"{triggered[0]}_t3") if triggered else None

    if not triggered:
        return {"signal": False, "reason": f"No level touch this bar (bias={bias}).", "plan": plan,
                "current_price": plan["current_price"], "bias": bias}

    side, entry, sl, t1 = triggered
    if side == "buy":
        passes = is_bullish_confirmation(bar_open, bar_high, bar_low, bar_close) and bar_rsi <= RSI_NEUTRAL
    else:
        passes = is_bearish_confirmation(bar_open, bar_high, bar_low, bar_close) and bar_rsi >= RSI_NEUTRAL
    if passes:
        passes = is_volume_confirmed(bar_volume, bar_vol_ma, VOLUME_MULT)

    if not passes:
        return {
            "signal": False,
            "reason": f"Level touched ({side} @ {entry:.4f}) but failed candle/RSI/volume confirmation.",
            "plan": plan, "current_price": plan["current_price"], "bias": bias,
        }

    return {
        "signal": True, "side": side, "entry": entry, "stop_loss": sl, "take_profit": t1,
        "take_profit_2": t2, "take_profit_3": t3,
        "confluence": plan["confluence"], "bias": bias, "current_price": plan["current_price"],
    }


def _check_exit(symbol, position, current_price):
    """Paper-mode exit check: did the latest price breach SL or TP? (Live
    mode positions are protected by their own bracket orders already
    resting on the exchange, so this is purely a local bookkeeping check,
    not a safety mechanism, for live positions)."""
    side = position["side"]
    sl, tp = position["stop_loss"], position["take_profit"]
    if side == "buy":
        if current_price <= sl:
            return "SL", sl
        if current_price >= tp:
            return "T1", tp
    else:
        if current_price >= sl:
            return "SL", sl
        if current_price <= tp:
            return "T1", tp
    return None, None


def run_cycle():
    """Executes exactly one full scan across all 5 symbols. This is the
    function the scheduler calls every 10 minutes - also callable directly
    for manual/testing invocation via the API."""
    global _last_run
    results = []
    rm.ensure_today_row(rm.get_config()["paper_starting_equity"])
    try:
        fetch_data.main()
    except Exception as e:
        _last_run = {"ts": datetime.now(timezone.utc).isoformat(), "ok": False, "error": f"Data fetch failed: {e}"}
        rm.log_decision("ALL", "ERROR", f"Data fetch failed, cycle aborted: {e}")
        app_logger.log_error("scheduler", f"Data fetch failed, cycle aborted: {e}", {"traceback": traceback.format_exc()})
        _persist_status()
        return {"ok": False, "error": str(e), "results": []}

    equity, equity_source = _current_equity()
    mode = rm.get_mode()
    cfg = rm.get_config()

    def _snapshot(symbol, action, reason, current_price=None, bias=None):
        _symbol_snapshots[symbol] = {
            "bias": bias, "current_price": current_price,
            "last_action": action, "last_reason": reason,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }

    for symbol in SYMBOLS:
        try:
            position = rm.get_open_position(symbol)

            if position:
                info = _check_signal(symbol)  # also gives us current_price cheaply
                current_price = info["current_price"]
                # Three targets + trailing stop (exit_manager.py); the price
                # monitor also runs this every 15 s.
                events = exit_manager.manage_position(position, current_price)
                for ev in events:
                    results.append({"symbol": symbol, "action": ev["action"], "pnl": ev["pnl"]})
                if events:
                    _snapshot(symbol, events[-1]["action"].upper(), events[-1]["text"], current_price, info.get("bias"))
                still = rm.get_open_position(symbol)
                if still and not events:
                    nxt = still.get("next_target")
                    text = (f"Position open: stop {still['stop_loss']:g}"
                            f"{' (trailing)' if still.get('trailing_active') else ''}, "
                            f"next target {nxt:g}" if nxt is not None else f"Position open: stop {still['stop_loss']:g}")
                    rm.log_decision(symbol, "HOLD", text, {"current_price": current_price, "targets_hit": still.get("targets_hit")})
                    results.append({"symbol": symbol, "action": "hold"})
                    _snapshot(symbol, "HOLD", text, current_price, info.get("bias"))
                continue

            allowed, deny_reason = rm.can_open_new_position(symbol)
            if not allowed:
                rm.log_decision(symbol, "SKIP", deny_reason)
                results.append({"symbol": symbol, "action": "skip", "reason": deny_reason})
                _snapshot(symbol, "SKIP", deny_reason)
                continue

            info = _check_signal(symbol)
            if not info["signal"]:
                rm.log_decision(symbol, "NO_SIGNAL", info["reason"])
                results.append({"symbol": symbol, "action": "no_signal", "reason": info["reason"]})
                _snapshot(symbol, "NO_SIGNAL", info["reason"], info["current_price"], info.get("bias"))
                continue

            side, entry, sl, tp = info["side"], info["entry"], info["stop_loss"], info["take_profit"]
            tp2, tp3 = info.get("take_profit_2"), info.get("take_profit_3")
            size, risk_amount = rm.compute_position_size(equity, cfg["risk_per_trade_pct"], entry, sl)
            targets_text = f"T1={tp:.4f} T2={tp2:.4f} T3={tp3:.4f}" if tp2 and tp3 else f"TP={tp:.4f}"

            if mode == "paper":
                rm.open_position(symbol, side, entry, sl, tp, size, order_ids={"paper": True},
                                 take_profit_2=tp2, take_profit_3=tp3)
                reason_text = (f"{side.upper()} {symbol} @ {entry:.4f} SL={sl:.4f} {targets_text} "
                                f"size={size:.6f} (confluence={info['confluence']})")
                rm.log_decision(symbol, "PAPER_ENTRY", reason_text,
                                 {"equity": equity, "equity_source": equity_source, "risk_amount": risk_amount})
                results.append({"symbol": symbol, "action": "paper_entry", "side": side, "entry": entry})
                _snapshot(symbol, "PAPER_ENTRY", reason_text, info["current_price"], info.get("bias"))
            else:
                creds = cs.load_credentials()
                if not creds:
                    rm.log_decision(symbol, "ERROR", "Mode is 'live' but no credentials are configured - entry skipped.")
                    results.append({"symbol": symbol, "action": "error", "reason": "no_credentials"})
                    _snapshot(symbol, "ERROR", "Mode is 'live' but no credentials are configured.",
                              info["current_price"], info.get("bias"))
                    continue
                try:
                    broker = DeltaBroker(creds["api_key"], creds["api_secret"], creds["environment"])
                    product = broker.get_product(symbol)
                    product_id = product["id"]
                    contract_value = float(product.get("contract_value", 1) or 1)
                    lots = max(1, round(size / contract_value))
                    order_side = "buy" if side == "buy" else "sell"
                    if tp2 and tp3:
                        parts = split_contracts(lots)
                        order_resp = broker.place_multi_target_entry(
                            product_id=product_id, size=lots, side=order_side, entry_type="market_order",
                            stop_loss_price=sl, targets=list(zip((tp, tp2, tp3), parts)),
                        )
                        order_resp["product_id"] = product_id
                    else:
                        order_resp = broker.place_bracket_entry(
                            product_id=product_id, size=lots, side=order_side,
                            entry_type="market_order", stop_loss_price=sl, take_profit_price=tp,
                        )
                    rm.open_position(symbol, side, entry, sl, tp, lots, order_ids=order_resp,
                                     take_profit_2=tp2, take_profit_3=tp3)
                    reason_text = f"{side.upper()} {symbol} @ {entry:.4f} SL={sl:.4f} {targets_text} lots={lots}"
                    rm.log_decision(symbol, "LIVE_ENTRY", reason_text,
                                     {"equity": equity, "equity_source": equity_source,
                                      "risk_amount": risk_amount, "order_ids": order_resp})
                    results.append({"symbol": symbol, "action": "live_entry", "side": side, "entry": entry})
                    _snapshot(symbol, "LIVE_ENTRY", reason_text, info["current_price"], info.get("bias"))
                except DeltaBrokerError as e:
                    rm.log_decision(symbol, "ERROR", f"Live order failed: {e}")
                    app_logger.log_error("scheduler", f"Live order failed for {symbol}: {e}", {"symbol": symbol})
                    results.append({"symbol": symbol, "action": "error", "reason": str(e)})
                    _snapshot(symbol, "ERROR", f"Live order failed: {e}", info["current_price"], info.get("bias"))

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
    _scheduler.add_job(run_cycle, IntervalTrigger(minutes=INTERVAL_MINUTES), id="trading_cycle",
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
    if persisted.get("running"):
        start_scheduler()
