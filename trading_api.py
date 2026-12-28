"""
Trading Automation API router.
================================
Exposes credential management, paper/live mode control (with an explicit
confirmation phrase required to ever arm live trading), risk configuration,
scheduler start/stop, and read-only visibility into decisions/trades/
positions. Mounted into api.py as `app.include_router(trading_router)`.

SAFETY NOTES:
- Switching to "live" mode REQUIRES the request body to include the exact
  confirmation phrase below, AND valid credentials must already be saved
  AND must pass a live test_connection() call. There is no way to end up
  in live mode by accident.
- The kill-switch immediately stops the scheduler and, best-effort, flattens
  every open position (paper: closed locally at last known price; live:
  cancels all open orders and market-closes any open exchange position).
"""
import time
from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

import contracts
import credential_store as cs
import delta_costs
import fetch_data
import liq_guard
import risk_manager as rm
import trading_scheduler as ts
import price_triggers as pt
import options_trading
import app_logger
from delta_broker import DeltaBroker, DeltaBrokerError

router = APIRouter(prefix="/trading", tags=["trading automation"])

LIVE_CONFIRMATION_PHRASE = "I UNDERSTAND THE RISK AND WANT TO TRADE LIVE"


# ---------------- Request models ----------------
class CredentialsIn(BaseModel):
    api_key: str = Field(..., min_length=1)
    api_secret: str = Field(..., min_length=1)
    environment: str = Field("testnet", description="'testnet' (paper funds) or 'production' (real money)")


class ModeIn(BaseModel):
    mode: str = Field(..., description="'paper' or 'live'")
    confirmation_phrase: str = Field("", description=f"Required exact phrase to switch to live: \"{LIVE_CONFIRMATION_PHRASE}\"")


class TriggerIn(BaseModel):
    symbol: str = Field(..., description="One of the traded symbols, e.g. BTCUSD")
    condition: str = Field(..., description="'above' or 'below'")
    trigger_price: float = Field(..., gt=0)
    side: str = Field(..., description="'buy' or 'sell' - executed as a market order when the condition is met")
    stop_loss: float = Field(..., gt=0)
    take_profit: float = Field(..., gt=0, description="T1: 65% of the position exits here")
    take_profit_2: float | None = Field(None, gt=0, description="T2: 25% exits here (default T1 + (T1 - entry))")
    take_profit_3: float | None = Field(None, gt=0, description="T3: the rest exits here (default T2 + (T2 - T1))")
    note: str | None = Field(None, max_length=200)


class ConfigIn(BaseModel):
    risk_per_trade_pct: float | None = Field(None, gt=0, le=10, description="Max 10% per trade, hard-capped")
    max_concurrent_positions: int | None = Field(None, ge=1, le=10)
    max_daily_loss_pct: float | None = Field(None, gt=0, le=50)
    min_stop_pct: float | None = Field(None, ge=0, le=3,
                                       description="Skip entries whose stop is closer than this % of the price (0 = off)")
    paper_starting_equity: float | None = Field(None, gt=0)
    leverage: float | None = Field(None, ge=1, le=rm.MAX_LEVERAGE,
                                   description="Max futures leverage for crypto and metals (margin = position value / "
                                               "leverage); the bot picks less when the stop is wide")
    leverage_stocks: float | None = Field(None, ge=1, le=rm.MAX_LEVERAGE,
                                          description="Max futures leverage for the bStocks perps")
    liq_buffer_x: float | None = Field(None, ge=1.2, le=10,
                                       description="Liquidation price at least this x the stop distance from the entry")
    max_margin_pct: float | None = Field(None, ge=0, le=100,
                                         description="All live positions' margin at most this % of the wallet (0 = off)")
    liq_paper_options: bool | None = Field(None, description="Paper option trades: close at 75% of the way to the "
                                                         "estimated liquidation (the option backtests apply it too)")
    max_option_contracts: int | None = Field(None, ge=1, le=1000,
                                             description="Max open contracts in any one option position")
    pa_entry_window_enabled: bool | None = Field(None, description="Price Action: no entries inside the window")
    pa_entry_window_start_ist: str | None = Field(None, pattern=r"^([01]\d|2[0-3]):30$",
                                                  description="Window start, IST 1H bar open (HH:30)")
    pa_entry_window_end_ist: str | None = Field(None, pattern=r"^([01]\d|2[0-3]):30$",
                                                description="Window end, IST 1H bar open (HH:30), exclusive")
    vol_regime_enabled: bool | None = Field(None, description="Volatility check for both strategies")
    pa_vol_max_pct: float | None = Field(None, ge=0.05, le=0.95,
                                         description="Price Action: max 1H ATR percentile (calm markets)")
    smc_vol_min_pct: float | None = Field(None, ge=0.05, le=0.95,
                                          description="SMC: min 1H ATR percentile (lively markets)")
    breakout_enabled: bool | None = Field(None, description="Breakout strategy on/off (paper only)")
    breakout_signals: list[str] | None = Field(None, min_length=1, max_length=5,
                                               description="Line kinds that trade: trendline, level, range, ma200, pattern")
    breakout_trend: bool | None = Field(None, description="Breakouts only with the 4H trend")
    breakout_break_min: float | None = Field(None, ge=0.05, le=2.0,
                                             description="How far (ATR) a close must be through the line")
    breakout_t1_r: float | None = Field(None, ge=0.25, le=4.0, description="Breakout first target, x the risk")
    breakout_stop_atr: float | None = Field(None, ge=0.1, le=3.0, description="Breakout stop, x ATR across the line")
    breakout_vol_mult: float | None = Field(None, ge=0.0, le=5.0,
                                            description="Breakout candle volume >= this x average (0 = off)")
    buildup_enabled: bool | None = Field(None, description="Build-up break strategy (4H) on/off (paper only)")
    trailing_sl: dict[str, bool] | None = Field(None, description="Trailing stop-loss per strategy, {key: on} "
                                                "(trail_rules.KEYS; keys left out keep their setting). New trades only")


# ---------------- Credentials ----------------
class EnvironmentIn(BaseModel):
    environment: str = Field(..., description="'testnet' or 'production'")


def _live_exposure():
    """Why the active exchange environment can't change right now, or None.
    A live position/order belongs to the exchange it was placed on; managing
    it with the other environment's key would fail (or hit the wrong account)."""
    if rm.any_live():
        return "Live mode is on (site-wide or a strategy on the Strategies page) - switch to Paper first, then change the environment."
    live = [p["symbol"] for p in rm.get_all_open_positions()
            if contracts.is_paper_position(p.get("order_ids"), default=False) is False]
    import db
    from sqlalchemy import select
    with db.begin() as conn:
        live += [r[0] for r in conn.execute(select(db.option_positions.c.product_symbol).where(
            db.option_positions.c.mode == "live", db.option_positions.c.status == "open"))]
    if live:
        return f"Live positions are still open ({', '.join(live)}) - close them before changing the environment."
    return None


@router.post("/credentials", summary="Save (encrypted) Delta Exchange API credentials for one environment")
def save_credentials(body: CredentialsIn):
    """Testnet and Production each keep their own key: saving one never
    replaces the other. The saved key becomes active only if no environment
    is active yet; otherwise use POST /trading/credentials/environment."""
    if body.environment not in cs.ENVIRONMENTS:
        raise HTTPException(400, "environment must be 'testnet' or 'production'")
    active = cs.save_credentials(body.api_key, body.api_secret, body.environment)
    app_logger.log_info("credentials", f"Credentials saved ({body.environment}); active environment: {active}")
    return cs.credentials_status()


@router.get("/credentials/status", summary="Check whether credentials are configured (never returns the secret)")
def credentials_status():
    return cs.credentials_status()


@router.post("/credentials/environment", summary="Switch the active Delta environment (uses the key saved for it)")
def set_environment(body: EnvironmentIn):
    if body.environment not in cs.ENVIRONMENTS:
        raise HTTPException(400, "environment must be 'testnet' or 'production'")
    current = cs.credentials_status()
    if current["environment"] == body.environment:
        return current
    if not current["environments"][body.environment]["configured"]:
        raise HTTPException(400, f"No {body.environment} key is saved - save one for {body.environment} first.")
    blocked = _live_exposure()
    if blocked:
        raise HTTPException(409, blocked)
    cs.set_active_environment(body.environment)
    rm.log_decision("SYSTEM", "ENVIRONMENT_CHANGE",
                    f"Delta environment switched {current['environment'] or 'none'} -> {body.environment}")
    app_logger.log_info("credentials", f"Active environment switched to {body.environment}",
                        {"from": current["environment"], "to": body.environment})
    return cs.credentials_status()


@router.delete("/credentials", summary="Erase stored credentials (one environment, or all)")
def clear_credentials(environment: str | None = None):
    if environment is not None and environment not in cs.ENVIRONMENTS:
        raise HTTPException(400, "environment must be 'testnet' or 'production'")
    active = cs.credentials_status()["environment"]
    if (environment is None or environment == active) and rm.any_live():
        raise HTTPException(409, "Live mode is on (site-wide or a strategy on the Strategies page) and uses this key - switch to Paper first.")
    cs.clear_credentials(environment)
    app_logger.log_info("credentials", f"Credentials cleared ({environment or 'all environments'})")
    return {"cleared": True, **cs.credentials_status()}


@router.post("/credentials/test", summary="Test the stored credentials against Delta Exchange (read-only balance call)")
def test_credentials():
    creds = cs.load_credentials()
    if not creds:
        raise HTTPException(400, "No credentials configured.")
    try:
        broker = DeltaBroker(creds["api_key"], creds["api_secret"], creds["environment"])
        result = broker.test_connection()
        app_logger.log_info("credentials", "Credential test succeeded", {"environment": creds["environment"]})
        return result
    except DeltaBrokerError as e:
        app_logger.log_error("credentials", f"Credential test failed: {e}")
        raise HTTPException(502, f"Connection test failed: {e}") from e


# ---------------- Mode ----------------
@router.get("/mode", summary="Get current trading mode")
def get_mode():
    return {"mode": rm.get_mode()}


@router.post("/mode", summary="Switch between 'paper' and 'live' mode")
def set_mode(body: ModeIn):
    if body.mode not in ("paper", "live"):
        raise HTTPException(400, "mode must be 'paper' or 'live'")

    if body.mode == "live":
        if body.confirmation_phrase != LIVE_CONFIRMATION_PHRASE:
            raise HTTPException(
                400,
                f"To arm LIVE trading (real money), you must resend this request with "
                f'confirmation_phrase exactly equal to: "{LIVE_CONFIRMATION_PHRASE}"',
            )
        creds = cs.load_credentials()
        if not creds:
            raise HTTPException(400, "Cannot switch to live mode: no credentials are configured.")
        try:
            broker = DeltaBroker(creds["api_key"], creds["api_secret"], creds["environment"])
            broker.test_connection()
        except DeltaBrokerError as e:
            raise HTTPException(502, f"Cannot switch to live mode: credential test failed: {e}") from e

    rm.set_mode(body.mode)
    rm.log_decision("SYSTEM", "MODE_CHANGE", f"Mode switched to {body.mode}")
    app_logger.log_info("mode", f"Mode switched to {body.mode}")
    return {"mode": rm.get_mode()}


# ---------------- Strategy modes (Strategies page) ----------------
STRATEGY_LABELS = {"price_action": "Price Action", "smc": "SMC", "breakout": "Breakouts",
                   "buildup": "Build-up break"}


class StrategyModeIn(BaseModel):
    mode: str = Field(..., description="'off', 'paper' or 'live' (Breakouts, Build-up break: off / paper)")
    confirmation_phrase: str | None = Field(None, description="Required to switch to live")


def _strategy_modes():
    cfg = rm.get_config()
    return {"strategies": {n: rm.strategy_mode(n, cfg) for n in STRATEGY_LABELS},
            "manual": rm.get_mode(), "live_phrase": LIVE_CONFIRMATION_PHRASE}


@router.get("/strategy-modes", summary="Each scheduler strategy's Off / Paper / Live, and the site-wide (manual trades) mode")
def get_strategy_modes():
    return _strategy_modes()


@router.put("/strategy-modes/{name}", summary="Set one scheduler strategy to off, paper or live (new entries only)")
def set_strategy_mode(name: str, body: StrategyModeIn):
    if name not in STRATEGY_LABELS:
        raise HTTPException(404, f"Unknown strategy: {name}")
    mode = (body.mode or "").lower()
    if mode not in rm.STRATEGY_MODES:
        raise HTTPException(400, "mode must be 'off', 'paper' or 'live'")
    if name in rm.PAPER_ONLY and mode == "live":
        raise HTTPException(400, rm.PAPER_ONLY[name][1])
    before = rm.strategy_mode(name)
    if mode == "live" and before != "live":
        if body.confirmation_phrase != LIVE_CONFIRMATION_PHRASE:
            raise HTTPException(400, f"To trade {STRATEGY_LABELS[name]} LIVE (real money), type exactly: "
                                     f'"{LIVE_CONFIRMATION_PHRASE}"')
        creds = cs.load_credentials()
        if not creds:
            raise HTTPException(400, "Cannot trade live: no Delta credentials are saved (Exchange settings).")
        try:
            DeltaBroker(creds["api_key"], creds["api_secret"], creds["environment"]).test_connection()
        except DeltaBrokerError as e:
            raise HTTPException(502, f"Cannot trade live: the credential test failed: {e}") from e
    try:
        rm.set_strategy_mode(name, mode)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    ts.refresh_strategies()
    if before != mode:
        text = f"{STRATEGY_LABELS[name]}: {before} -> {mode} (new entries; open trades keep their mode)"
        rm.log_decision("SYSTEM", "STRATEGY_MODE", text, strategy=name)
        app_logger.log_info("mode", text)
    return _strategy_modes()


# ---------------- Config ----------------
@router.get("/config", summary="Get current risk-management configuration")
def get_config():
    return rm.get_config()


@router.get("/trailing-sl", summary="Trailing stop-loss: each strategy's setting, labels and the rules")
def get_trailing_sl():
    import trail_rules as tr
    on = tr.settings()
    return {"futures": [{"key": k, "label": v, "on": on[k], "timeframe": tr.STRATEGY_TF.get(k, "1h")}
                        for k, v in tr.FUTURES_KEYS.items()],
            "options": [{"key": k, "label": v, "on": on[k]} for k, v in tr.OPTION_KEYS.items()],
            "rules": {"atr_x": tr.ATR_X, "atr_n": tr.ATR_N, "lock_at": tr.LOCK_AT, "lock_giveback": tr.LOCK_GIVEBACK,
                      "check_minutes": tr.BAR_SEC // 60}}


@router.post("/config", summary="Update risk-management configuration")
def set_config(body: ConfigIn):
    updates = {k: v for k, v in body.model_dump().items() if v is not None}
    if not updates:
        raise HTTPException(400, "No fields provided to update.")
    cur = rm.get_config()
    start = updates.get("pa_entry_window_start_ist", cur.get("pa_entry_window_start_ist"))
    end = updates.get("pa_entry_window_end_ist", cur.get("pa_entry_window_end_ist"))
    if start and start == end:
        raise HTTPException(400, "The entry window's start and end must differ.")
    if "trailing_sl" in updates:
        import trail_rules
        unknown = set(updates["trailing_sl"]) - set(trail_rules.KEYS)
        if unknown:
            raise HTTPException(400, f"Unknown trailing stop-loss keys: {sorted(unknown)} "
                                     f"(known: {', '.join(trail_rules.KEYS)})")
        updates["trailing_sl"] = {**trail_rules.clean(cur.get("trailing_sl")), **updates["trailing_sl"]}
    rm.set_config(updates)
    bad = set(updates.get("breakout_signals") or []) - {"trendline", "level", "range", "ma200", "pattern"}
    if bad:
        raise HTTPException(400, f"Unknown breakout signals: {sorted(bad)}")
    if any(k.startswith(("pa_entry_window", "vol_regime", "pa_vol", "smc_vol", "breakout", "buildup")) for k in updates):
        ts.refresh_strategies()  # Next signal / run-once use the new window at once
    rm.log_decision("SYSTEM", "CONFIG_CHANGE", f"Config updated: {updates}")
    app_logger.log_info("config", f"Config updated: {updates}")
    return rm.get_config()


# ---------------- Scheduler ----------------
@router.post("/scheduler/start", summary="Start the 10-minute automated trading scheduler")
def start_scheduler():
    started = ts.start_scheduler()
    if not started:
        return {"started": False, "message": "Scheduler was already running.", **ts.get_schedule_status()}
    rm.log_decision("SYSTEM", "SCHEDULER_START", f"Scheduler started in {rm.get_mode()} mode")
    app_logger.log_info("scheduler", f"Scheduler started in {rm.get_mode()} mode")
    return {"started": True, **ts.get_schedule_status()}


@router.post("/scheduler/stop", summary="Stop the automated trading scheduler")
def stop_scheduler():
    stopped = ts.stop_scheduler()
    rm.log_decision("SYSTEM", "SCHEDULER_STOP", "Scheduler stopped")
    app_logger.log_info("scheduler", "Scheduler stopped")
    return {"stopped": stopped, **ts.get_schedule_status()}


@router.post("/scheduler/run-once", summary="Manually trigger exactly one scan cycle right now (does not affect the schedule)")
def run_once():
    return ts.run_cycle()


# ---------------- Status / visibility ----------------
@router.get("/status", summary="Combined dashboard snapshot: mode, scheduler, credentials, config, breaker, positions")
def status():
    # Each mode has its own daily loss limit; "tripped" is true when either one is.
    breaker = {m: dict(zip(("tripped", "info"), rm.is_daily_breaker_tripped(m))) for m in ("paper", "live")}
    breaker = {m: {"tripped": b["tripped"], **b["info"]} for m, b in breaker.items()}
    return {
        "mode": rm.get_mode(),
        "scheduler": ts.get_schedule_status(),
        "credentials": cs.credentials_status(),
        "config": rm.get_config(),
        "daily_breaker": {"tripped": breaker["paper"]["tripped"] or breaker["live"]["tripped"],
                          "limit_pct": breaker["paper"]["limit_pct"], **breaker},
        "open_position_count": rm.count_open_positions(),
        "server_time_utc": datetime.now(timezone.utc).isoformat(),
    }


@router.get("/positions", summary="List all currently open positions")
def positions():
    return rm.get_all_open_positions()


@router.get("/trades", summary="Recent closed trade history")
def trades(limit: int = 50):
    return rm.get_recent_trades(limit)


@router.get("/decisions", summary="Recent decision log (every scan decision, trade or skip, with reasoning)")
def decisions(limit: int = 50):
    return rm.get_recent_decisions(limit)


# ---------------- Kill switch ----------------
class CloseIn(BaseModel):
    confirm: bool = Field(False, description="Required (true) to close a LIVE position - sends a real market order")
    size: Optional[float] = Field(None, gt=0, description="Close only this much (paper: coin units, live: whole "
                                                          "contracts); leave out to close the whole position")
    fraction: Optional[float] = Field(None, gt=0, lt=1, description="Close this share of the position (0.25 = a "
                                                                    "quarter; live: rounded to whole contracts)")


@router.post("/positions/{symbol}/close", summary="Close one open futures position now (market), or a part of it")
def close_position(symbol: str, body: CloseIn):
    import exit_manager
    symbol = symbol.upper()
    pos = rm.get_open_position(symbol)
    if pos is None:
        raise HTTPException(404, f"No open position in {symbol}.")
    live = contracts.is_paper_position(pos.get("order_ids"), default=False) is False
    if live and not body.confirm:
        raise HTTPException(400, f"{symbol} is a LIVE position - resend with confirm=true to send a real market order.")
    try:
        price = float(fetch_data.fetch_ticker(symbol)["mark_price"])
    except Exception as e:
        if not live:
            raise HTTPException(502, f"Couldn't get the {symbol} price to close at: {e}") from e
        price = pos["entry_price"]   # live books Delta's fill price when it reports one
    part = body.size is not None or body.fraction is not None
    try:
        if part:
            event = exit_manager.close_part(symbol, price, size=body.size, fraction=body.fraction)
        else:
            event = exit_manager.close_manual(symbol, price)
    except exit_manager.ManualError as e:
        raise HTTPException(400, str(e)) from e
    except DeltaBrokerError as e:
        app_logger.log_error("exits", f"Manual {'part ' if part else ''}close of {symbol} failed: {e}")
        raise HTTPException(502, f"Close failed - the position is still open: {e}") from e
    if event is None:
        raise HTTPException(409, f"{symbol} was already closed.")
    out = {"closed": True, "symbol": symbol, "pnl": event["pnl"], "message": event["text"]}
    if part:
        left = rm.get_open_position(symbol)
        out.update(partial=True, size_left=left["size"] if left else 0)
    return out


class StopIn(BaseModel):
    stop_loss: Optional[float] = Field(None, gt=0, description="The new stop price")
    breakeven: bool = Field(False, description="Move the stop to the entry price (instead of stop_loss)")
    confirm: bool = Field(False, description="Required (true) for a LIVE position - replaces the stop order on Delta")


@router.post("/positions/{symbol}/stop", summary="Move the stop-loss of an open futures position (or to breakeven)")
def move_stop(symbol: str, body: StopIn):
    import exit_manager
    symbol = symbol.upper()
    pos = rm.get_open_position(symbol)
    if pos is None:
        raise HTTPException(404, f"No open position in {symbol}.")
    live = contracts.is_paper_position(pos.get("order_ids"), default=False) is False
    if live and not body.confirm:
        raise HTTPException(400, f"{symbol} is a LIVE position - resend with confirm=true to move its stop order.")
    new = float(pos["entry_price"]) if body.breakeven else body.stop_loss
    if new is None:
        raise HTTPException(400, "Give the new stop (stop_loss) or breakeven=true.")
    try:
        price = float(fetch_data.fetch_ticker(symbol)["mark_price"])
    except Exception as e:
        raise HTTPException(502, f"Couldn't get the {symbol} price to check the stop against: {e}") from e
    try:
        event = exit_manager.move_stop(symbol, new, price)
    except exit_manager.ManualError as e:
        raise HTTPException(400, str(e)) from e
    except DeltaBrokerError as e:
        app_logger.log_error("exits", f"Moving the stop of {symbol} failed: {e}")
        raise HTTPException(502, f"Moving the stop failed - the old stop is kept: {e}") from e
    if event is None:
        raise HTTPException(409, f"{symbol} was already closed.")
    left = rm.get_open_position(symbol)
    return {"ok": True, "symbol": symbol, "closed": left is None, "stop_loss": left["stop_loss"] if left else None,
            "message": event["text"]}


class TargetsIn(BaseModel):
    take_profit: Optional[float] = Field(None, gt=0, description="New T1 (left out = kept)")
    take_profit_2: Optional[float] = Field(None, gt=0, description="New T2 (left out = kept)")
    take_profit_3: Optional[float] = Field(None, gt=0, description="New T3 (left out = kept)")
    confirm: bool = Field(False, description="Required (true) for a LIVE position - replaces the target orders on Delta")


@router.post("/positions/{symbol}/targets", summary="Change the targets (T1 / T2 / T3) of an open futures position")
def move_targets(symbol: str, body: TargetsIn):
    import exit_manager
    symbol = symbol.upper()
    pos = rm.get_open_position(symbol)
    if pos is None:
        raise HTTPException(404, f"No open position in {symbol}.")
    live = contracts.is_paper_position(pos.get("order_ids"), default=False) is False
    if live and not body.confirm:
        raise HTTPException(400, f"{symbol} is a LIVE position - resend with confirm=true to move its target orders.")
    targets = {k: v for k, v in ((1, body.take_profit), (2, body.take_profit_2), (3, body.take_profit_3))
               if v is not None}
    if not targets:
        raise HTTPException(400, "Give at least one new target (take_profit, take_profit_2, take_profit_3).")
    try:
        price = float(fetch_data.fetch_ticker(symbol)["mark_price"])
    except Exception as e:
        raise HTTPException(502, f"Couldn't get the {symbol} price to check the targets against: {e}") from e
    try:
        event = exit_manager.move_targets(symbol, targets, price)
    except exit_manager.ManualError as e:
        raise HTTPException(400, str(e)) from e
    except DeltaBrokerError as e:
        app_logger.log_error("exits", f"Moving the targets of {symbol} failed: {e}")
        raise HTTPException(502, f"Moving the targets failed: {e}") from e
    if event is None:
        raise HTTPException(409, f"{symbol} was already closed.")
    left = rm.get_open_position(symbol) or {}
    return {"ok": True, "symbol": symbol, "take_profit": left.get("take_profit"),
            "take_profit_2": left.get("take_profit_2"), "take_profit_3": left.get("take_profit_3"),
            "failed": event.get("failed") or [], "message": event["text"]}


@router.post("/kill-switch", summary="EMERGENCY STOP: halts the scheduler and flattens every open position immediately")
def kill_switch():
    ts.stop_scheduler()
    cancelled_triggers = pt.cancel_all_active()
    try:
        options_result = options_trading.kill_all()
    except Exception as e:
        options_result = {"option_errors": [{"error": str(e)}]}
    site_paper = rm.get_mode() == "paper"
    closed = []
    errors = []
    broker, cancelled_orders = None, False

    for pos in rm.get_all_open_positions():
        symbol = pos["symbol"]
        # Each position's own mode: a strategy can trade live while the site-wide mode is paper.
        mode = "paper" if contracts.is_paper_position(pos.get("order_ids"), default=site_paper) else "live"
        try:
            # Booked at the market: paper at Delta's best bid (long) / ask (short) now, live at the
            # close order's fill and commission on Delta; the mark when Delta doesn't report them.
            try:
                exit_price = float(fetch_data.fetch_ticker(symbol)["mark_price"])
            except Exception:
                exit_price = pos["entry_price"]
            exit_fee = None
            closing = "sell" if pos["side"] == "buy" else "buy"
            if mode == "paper":
                exit_price, _ = delta_costs.touch(symbol, closing, fallback=exit_price)

            if mode == "live":
                if broker is None:
                    creds = cs.load_credentials()
                    if creds:
                        broker = DeltaBroker(creds["api_key"], creds["api_secret"], creds["environment"])
                if broker is not None:
                    if not cancelled_orders:
                        for order in broker.get_open_orders():
                            try:
                                broker.cancel_order(order["product_id"], order["id"])
                            except Exception:
                                pass
                        cancelled_orders = True
                    product = broker.get_product(symbol)
                    resp = broker.place_order(product_id=product["id"], size=pos["size"], side=closing,
                                              order_type="market_order", reduce_only=True)
                    fill, exit_fee = delta_costs.order_fill(broker, resp)
                    exit_price = fill or exit_price
            pnl = rm.close_position(symbol, exit_price, "KILL_SWITCH", is_paper=(mode == "paper"), exit_fee=exit_fee)
            closed.append({"symbol": symbol, "pnl": pnl})
        except Exception as e:
            errors.append({"symbol": symbol, "error": str(e)})

    rm.log_decision("SYSTEM", "KILL_SWITCH", f"Emergency stop triggered. Closed: {closed}. Errors: {errors}. "
                    f"Price triggers cancelled: {cancelled_triggers}")
    app_logger.log_warning("kill_switch", "Emergency stop triggered", {"closed": closed, "errors": errors})
    if options_result.get("closed_options") or options_result.get("option_errors"):
        rm.log_decision("SYSTEM", "KILL_SWITCH_OPTIONS", f"Options: {options_result}")
    return {"scheduler_stopped": True, "closed_positions": closed, "errors": errors,
            "cancelled_triggers": cancelled_triggers, **options_result}


# ---------------- Price triggers ----------------
@router.get("/prices", summary="Current mark price of every traded symbol")
def prices():
    return {"prices": pt.cached_mark_prices(), "ts": datetime.now(timezone.utc).isoformat()}


@router.get("/triggers", summary="Price triggers (active first) plus the trigger monitor's status")
def list_triggers(limit: int = 200):
    return {"items": pt.list_triggers(limit), "monitor": pt.monitor_status(), "mode": rm.get_mode()}


@router.post("/triggers", summary="Create a price trigger: when SYMBOL goes above/below PRICE, buy/sell at market")
def create_trigger(body: TriggerIn, request: Request):
    try:
        return pt.create_trigger(body.symbol, body.condition, body.trigger_price, body.side,
                                 body.stop_loss, body.take_profit, body.note,
                                 created_by=(getattr(request.state, "user", None) or {}).get("username"),
                                 take_profit_2=body.take_profit_2, take_profit_3=body.take_profit_3)
    except pt.TriggerError as e:
        raise HTTPException(400, str(e)) from e


@router.delete("/triggers/{trigger_id}", summary="Cancel an active price trigger")
def cancel_trigger(trigger_id: int):
    try:
        t = pt.cancel_trigger(trigger_id)
    except pt.TriggerError as e:
        raise HTTPException(409, str(e)) from e
    if t is None:
        raise HTTPException(404, f"Trigger #{trigger_id} not found")
    return t


# ---------------- Zones: one-click trades ----------------
ZONES = "zones"


class ZoneTradeIn(BaseModel):
    symbol: str
    side: str = Field(..., description="'buy' (demand zone) or 'sell' (supply zone)")
    entry: str = Field(..., description="'now' = market order now; 'zone' = market order when price reaches trigger_price")
    trigger_price: float | None = Field(None, gt=0, description="The zone edge (entry='zone')")
    stop_loss: float = Field(..., gt=0)
    take_profit: float = Field(..., gt=0, description="T1")
    take_profit_2: float | None = Field(None, gt=0)
    take_profit_3: float | None = Field(None, gt=0)
    note: str | None = Field(None, max_length=200)
    confirm: bool = Field(False, description="Required (true) in live mode - places a real order")


@router.post("/zones/trade", summary="One-click zone trade: market now, or at the zone edge, with the ATR stop and three targets")
def zone_trade(body: ZoneTradeIn, request: Request):
    if rm.get_mode() == "live" and not body.confirm:
        raise HTTPException(400, "Live mode - resend with confirm=true to place a real order.")
    user = (getattr(request.state, "user", None) or {}).get("username")
    try:
        if body.entry == "now":
            return pt.trade_now(body.symbol, body.side, body.stop_loss, body.take_profit, body.note,
                                created_by=user, take_profit_2=body.take_profit_2,
                                take_profit_3=body.take_profit_3, source=ZONES)
        if body.entry != "zone" or not body.trigger_price:
            raise HTTPException(400, "entry must be 'now', or 'zone' with trigger_price")
        # demand (buy): fires when price comes DOWN to the zone; supply (sell): when it comes UP
        condition = "below" if body.side == "buy" else "above"
        return pt.create_trigger(body.symbol, condition, body.trigger_price, body.side, body.stop_loss,
                                 body.take_profit, body.note, created_by=user,
                                 take_profit_2=body.take_profit_2, take_profit_3=body.take_profit_3, source=ZONES)
    except pt.TriggerError as e:
        raise HTTPException(400, str(e)) from e


@router.get("/zones/trades", summary="Zone trades: open positions (with P&L now), closed exits and zone triggers")
def zone_trades(limit: int = 1000):
    import db
    from sqlalchemy import select
    pnl_now = {p["symbol"]: p for p in positions_pnl()["positions"]}
    open_rows = []
    for p in rm.get_all_open_positions():
        if p.get("strategy") != ZONES:
            continue
        live = pnl_now.get(p["symbol"], {})
        open_rows.append({**p, "order_ids": None, "is_paper": live.get("is_paper"),
                          "mark_price": live.get("mark_price"), "pnl": live.get("pnl"), "pnl_pct": live.get("pnl_pct")})
    with db.begin() as conn:
        rows = conn.execute(select(db.trades).where(db.trades.c.strategy == ZONES)
                            .order_by(db.trades.c.id.desc()).limit(limit)).all()
    return {"open": open_rows, "closed": [rm._trade_dict(r) for r in rows],
            "triggers": pt.list_by_source(ZONES), "mode": rm.get_mode(),
            "risk_per_trade_pct": rm.get_config().get("risk_per_trade_pct")}


# ---------------- Account balance ----------------
_BALANCE_CACHE_SECONDS = 15
_balance_cache = {"at": 0.0, "key": None, "data": None}


def _num(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


@router.get("/balance", summary="Delta Exchange wallet balances for the saved credentials (read-only)")
def balance():
    """Read-only wallet snapshot from Delta Exchange (GET /v2/wallet/balances).
    Cached for a few seconds so dashboard polling can't hammer the exchange.
    Never returns credentials; returns configured=False if none are saved."""
    now = datetime.now(timezone.utc)
    creds = cs.load_credentials()
    if not creds:
        return {"configured": False, "environment": None, "assets": [], "fetched_at": now.isoformat()}

    key = (creds["api_key"], creds["environment"])
    if _balance_cache["key"] == key and time.monotonic() - _balance_cache["at"] < _BALANCE_CACHE_SECONDS:
        return _balance_cache["data"]

    try:
        broker = DeltaBroker(creds["api_key"], creds["api_secret"], creds["environment"])
        raw = broker.get_balances() or []
    except DeltaBrokerError as e:
        raise HTTPException(502, f"Could not read the Delta Exchange balance: {e}") from e

    assets = []
    for b in raw:
        row = {
            "asset": b.get("asset_symbol"),
            "balance": _num(b.get("balance")),
            "available": _num(b.get("available_balance")),
            "order_margin": _num(b.get("order_margin")),
            "position_margin": _num(b.get("position_margin")),
            "commission": _num(b.get("commission")),
        }
        if any(row[k] for k in ("balance", "available", "order_margin", "position_margin")):
            assets.append(row)
    assets.sort(key=lambda a: (a["asset"] not in ("USD", "USDT"), -a["balance"]))

    data = {"configured": True, "environment": creds["environment"], "assets": assets, "fetched_at": now.isoformat()}
    _balance_cache.update(at=time.monotonic(), key=key, data=data)
    return data


@router.get("/liquidation-guard", summary="Liquidation guard: settings, margin in use against the cap, and each "
            "live position's distance to its liquidation price")
def liquidation_guard():
    return liq_guard.status()


@router.get("/balance/paper", summary="Paper balance: starting equity + realized paper P&L + Iron condor, Gold condor, DP Overnight, DP Trend 21:30 and Twin spreads results")
def paper_balance():
    """equity = paper_starting_equity + every realized paper trade (futures, and options after fees)
    + the settled P&L of Iron condor, Gold condor, Daily Premium Overnight, DP Trend 21:30, Twin spreads and the
    paper Ask AI option trades (simulated on their own, listed under included).
    account_equity = without them: the number Daily Premium / Iron condor / Gold condor size their paper trades from.
    Only trades placed in paper mode: a strategy's live trades are real Delta positions (the live account).
    separate is kept (empty) for older clients."""
    import db
    from sqlalchemy import func, select
    cfg = rm.get_config()
    start = float(cfg.get("paper_starting_equity") or 0)
    realized = rm.total_paper_pnl()
    done = ("expired", "take_profit", "stop_loss", "closed")
    ic, gc, dp, ai, tw = db.ic_trades, db.gc_trades, db.dp_trades, db.ai_trades, db.ts_trades
    included, separate = [], []
    with db.begin() as conn:
        for label, table, where, into in (
                ("Iron condor", ic, ic.c.status.in_(done) & (ic.c.mode == "paper"), included),
                ("Gold condor", gc, gc.c.status.in_(done) & (gc.c.mode == "paper"), included),
                ("DP Overnight", dp, dp.c.status.in_(done) & (dp.c.strategy == "overnight") & (dp.c.mode == "paper"),
                 included),
                ("DP Trend 21:30", dp, dp.c.status.in_(done) & (dp.c.strategy == "trend2130") & (dp.c.mode == "paper"),
                 included),
                ("Twin spreads", tw, tw.c.status.in_(done) & (tw.c.mode == "paper"), included),
                ("Ask AI options", ai, ai.c.status.in_(done) & (ai.c.mode == "paper"), included)):
            n, pnl = conn.execute(select(func.count(), func.coalesce(func.sum(table.c.pnl_usd), 0.0)).where(where)).one()
            if n:
                into.append({"name": label, "trades": n, "pnl": round(float(pnl or 0), 2)})
    extra = sum(x["pnl"] for x in included)
    return {"starting": round(start, 2), "realized_pnl": round(realized, 2),
            "account_equity": round(start + realized, 2), "equity": round(start + realized + extra, 2),
            "included": included, "separate": separate, "account_mode": rm.get_mode(),
            "fetched_at": datetime.now(timezone.utc).isoformat()}

# ---------------- Open-position P&L ----------------
@router.get("/positions/pnl", summary="Unrealized P&L of every open position at the current mark price")
def positions_pnl():
    positions = rm.get_all_open_positions()
    prices = pt.cached_mark_prices() if positions else {}
    items, total = [], 0.0
    for p in positions:
        symbol = p["symbol"]
        mark = prices.get(symbol)
        paper = bool(contracts.is_paper_position(p.get("order_ids"), default=False))
        try:
            units = contracts.units(symbol, p["size"], paper)
        except Exception:
            units = None
        direction = 1 if p["side"] == "buy" else -1
        pnl = pnl_pct = None
        if mark is not None and units is not None:
            pnl = units * (mark - p["entry_price"]) * direction
            total += pnl
        if mark is not None and p["entry_price"]:
            pnl_pct = (mark - p["entry_price"]) / p["entry_price"] * 100 * direction
        items.append({
            "symbol": symbol,
            "side": p["side"],
            "is_paper": paper,
            "entry_price": p["entry_price"],
            "mark_price": mark,
            "units": units,
            "notional": units * mark if units is not None and mark is not None else None,
            "pnl": pnl,
            "pnl_pct": pnl_pct,
        })
    return {"positions": items, "total_pnl": total, "ts": datetime.now(timezone.utc).isoformat()}


# ---------------- Trade-plan levels ----------------
@router.get("/levels", summary="Latest buy/sell entry, stop-loss and target levels per symbol (as drawn on the charts)")
def levels():
    import analysis_store  # local import: keeps the trading router light at startup
    generated_at, items = analysis_store.load_plan_levels()
    return {"generated_at": generated_at, "items": items}


# ---------------- Option trades from the live report ----------------
def _option_role(bias, option_type):
    """Same labels as the live PDF's options table (build_pdf.build_options_table)."""
    bias = bias or ""
    if "RANGE" in bias:
        return "at support bounce" if option_type == "call" else "at resistance rejection"
    if "SELL-ON-RISE" in bias or "Downtrend" in bias:
        return "counter-trend / range-fade" if option_type == "call" else "primary - bias-aligned"
    return "primary - bias-aligned" if option_type == "call" else "counter-trend / range-fade"


@router.get("/report/options", summary="The option trades printed in the live PDF, with the underlying's entry, SL and T1-T3")
def report_options():
    """One row per symbol x expiry horizon (fast / swing) x CALL / PUT, exactly
    the ATM options the live PDF lists, joined with that report's trade plan:
    a CALL uses the BUY setup's levels, a PUT the SELL setup's (prices of the
    underlying). `condition` is how an option trigger at the entry would fire
    given the price now (entry below the price -> 'below')."""
    import analysis_store
    rows = analysis_store.load_options_summary()
    generated_at, levels = analysis_store.load_plan_levels()
    by_symbol = {lv["symbol"]: lv for lv in levels}
    try:
        prices = pt.cached_mark_prices()
    except Exception:
        prices = {}
    now = datetime.now(timezone.utc)
    items = []
    for r in rows:
        sym = r["symbol"]
        lv = by_symbol.get(sym) or {}
        price = prices.get(sym) or r.get("spot")
        expiry = r.get("expiry")
        try:
            expired = datetime.fromisoformat(str(expiry).replace("Z", "+00:00")) <= now
        except ValueError:
            expired = False
        for opt, side in (("call", "buy"), ("put", "sell")):
            plan = lv.get(side) or {}
            entry = plan.get("entry")
            items.append({
                "id": f"{sym}:{r['horizon']}:{opt}", "symbol": sym, "underlying": sym.replace("USD", ""),
                "horizon": r["horizon"], "expiry": expiry, "days_left": r.get("days_left"), "expired": expired,
                "bias": r.get("bias"), "option_type": opt, "role": _option_role(r.get("bias"), opt),
                "option_symbol": r.get(f"{opt}_symbol"), "strike": r.get(f"{opt}_strike"),
                "premium": r.get(f"{opt}_premium"), "delta": r.get(f"{opt}_delta"),
                "breakeven": r.get(f"{opt}_be"), "spot_at_report": r.get("spot"), "price_now": price,
                "setup": side, "entry": entry, "stop_loss": plan.get("stop_loss"), "t1": plan.get("target1"),
                "t2": plan.get("target2"), "t3": plan.get("target3"),
                "condition": (None if entry is None or price is None else ("below" if price > entry else "above")),
            })
    return {"generated_at": generated_at, "items": items}


@router.get("/report/condors", summary="The iron condors printed in the live PDF (legs, credit, max loss, breakevens)")
def report_condors():
    """One item per underlying with a condor in the latest live report - the
    same numbers as the PDF's Iron Condor section, plus the payoff chart's URL
    (served by /static/charts/) and where the underlying is now."""
    import os
    import analysis_store
    import chart_gen
    condors = analysis_store.load_iron_condors()
    try:
        prices = pt.cached_mark_prices()
    except Exception:
        prices = {}
    now = datetime.now(timezone.utc)
    legs_order = (("long_put", "Long Put (protection)", "buy", "best_ask"),
                  ("short_put", "Short Put (income)", "sell", "best_bid"),
                  ("short_call", "Short Call (income)", "sell", "best_bid"),
                  ("long_call", "Long Call (protection)", "buy", "best_ask"))
    items = []
    for symbol in ("BTCUSD", "ETHUSD", "XAUTUSD"):
        c = condors.get(symbol)
        if not c:
            continue
        try:
            exp = datetime.fromisoformat(str(c["expiry"]).replace("Z", "+00:00"))
        except ValueError:
            exp = None
        legs = []
        for key, label, action, px in legs_order:
            leg = (c.get("legs") or {}).get(key) or {}
            legs.append({"leg": key, "label": label, "action": action, "symbol": leg.get("symbol"),
                         "strike": leg.get("strike"), "price": leg.get(px) or leg.get("mark_price"),
                         "delta": float(leg["delta"]) if leg.get("delta") not in (None, "") else None})
        mp, ml = c.get("max_profit"), c.get("max_loss")
        rr = (mp / ml) if ml else None
        chart = os.path.join(chart_gen.CHART_DIR, f"{symbol}_iron_condor.png")
        price = prices.get(symbol)
        zone = c.get("profit_zone") or [None, None]
        items.append({
            "symbol": symbol, "underlying": c.get("underlying"), "expiry": c.get("expiry"),
            "expired": bool(exp and exp <= now),
            "days_out": (exp.date() - now.date()).days if exp else None,
            "legs": legs, "net_credit": c.get("net_credit"), "call_credit": c.get("call_credit"),
            "put_credit": c.get("put_credit"), "max_profit": mp, "max_loss": ml, "reward_risk": rr,
            "low_quality": rr is not None and rr < 1.0,
            "profit_zone": zone, "upper_breakeven": c.get("upper_breakeven"),
            "lower_breakeven": c.get("lower_breakeven"), "call_width": c.get("call_width"),
            "put_width": c.get("put_width"), "price_now": price,
            "in_profit_zone": (None if price is None or None in zone else zone[0] <= price <= zone[1]),
            "payoff_chart": (f"/static/charts/{symbol}_iron_condor.png" if os.path.isfile(chart) else None),
            "payoff_chart_updated_at": (datetime.fromtimestamp(os.path.getmtime(chart), tz=timezone.utc).isoformat()
                                        if os.path.isfile(chart) else None),
        })
    return {"items": items}
