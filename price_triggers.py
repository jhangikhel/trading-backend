"""
Price Triggers ("if price goes above/below X, then buy/sell")
================================================================
User-defined conditional market orders, managed from the dashboard's
Price Triggers page:

    When <SYMBOL> price goes <above|below> <trigger_price>
    -> <BUY|SELL> at market, with a mandatory stop-loss and take-profit.

A background monitor (its own APScheduler job, independent of the 10-minute
strategy scheduler) checks the Delta Exchange mark price of every symbol
that has an active trigger every CHECK_SECONDS. When a condition is met the
trigger fires exactly once.

SAFETY - a trigger goes through the SAME gates as the automated strategy:
  - risk_manager.can_open_new_position(): one position per symbol, the max
    concurrent positions cap, and the daily loss circuit breaker (both for
    the trigger's own mode: paper losses never block live triggers).
  - Position size is risk-based (risk_per_trade_pct of current equity over
    the stop distance), exactly like the strategy - never an arbitrary size.
  - Live entries use DeltaBroker.place_multi_target_entry() (stop + three
    take-profit orders, 65/25/10 %, trailing stop - exit_manager.py), so the stop-loss is
    placed on the exchange immediately (and the entry is unwound if that
    fails).
  - Each trigger remembers the mode (paper/live) it was created in. If the
    mode has changed by the time it fires, it does NOT execute - a trigger
    made while paper trading can never place a real-money order.
  - A trigger whose condition is already true at creation is rejected, so a
    typo can't fire an instant market order.
  - A trigger that cannot execute when it fires (blocked by a gate, price
    already past its stop-loss/take-profit, broker error) is marked FAILED,
    never retried later at a different price.
  - The kill switch cancels every active trigger (cancel_all_active()).

Positions opened by a trigger are tagged order_ids.source = "price_trigger".
While the strategy scheduler is stopped nothing else watches paper SL/TP, so
the monitor also closes those positions when their SL/TP is crossed (the
same local bookkeeping run_cycle() does; live positions are additionally
protected by their bracket orders resting on the exchange).
"""
import json
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.interval import IntervalTrigger

from sqlalchemy import case, select

import app_logger
import db
from db import price_triggers as pt_table
import credential_store as cs
import delta_costs
import fetch_data
import risk_manager as rm
import trading_scheduler as ts
import requests
from delta_broker import DeltaBroker, DeltaBrokerError
from trade_rules import MIN_T1_R, default_targets, enforce_min_reward, split_contracts, validate_targets
import exit_manager
import liq_guard
import trail_rules

CHECK_SECONDS = 15
SYMBOLS = list(fetch_data.ASSETS.keys())
CONDITIONS = ("above", "below")
SIDES = ("buy", "sell")
SOURCE_TAG = "price_trigger"

_monitor = None
_last_check = {"ts": None, "ok": None, "error": None}
_exec_lock = threading.Lock()  # serializes firing so two triggers can't race the position gates

# Extra jobs run on every monitor pass, each given mark_prices (e.g. the
# options module registers its trigger/expiry checks here - see api.py).
EXTRA_PASSES = []


class TriggerError(ValueError):
    """Invalid trigger request - the API returns its message as a 400."""


def _now():
    return datetime.now(timezone.utc).isoformat()


def recover_interrupted():
    """A crash mid-execution would leave a row in 'executing' forever;
    surface it instead of silently dropping it (the positions table is the
    truth about what actually opened). Called once at API startup."""
    with db.begin() as conn:
        conn.execute(pt_table.update().where(pt_table.c.status == "executing").values(
            status="failed", result="Interrupted by a server restart while executing - check open positions."))


# ---------------- Prices ----------------
def mark_price(symbol):
    return float(fetch_data.fetch_ticker(symbol)["mark_price"])


def _bulk_mark_prices():
    """Every perpetual's mark price in ONE public call (GET /v2/tickers)."""
    r = requests.get(f"{fetch_data.BASE}/tickers", params={"contract_types": "perpetual_futures"}, timeout=10)
    r.raise_for_status()
    out = {}
    for t in r.json().get("result") or []:
        try:
            out[t["symbol"]] = float(t["mark_price"])
        except (KeyError, TypeError, ValueError):
            pass
    return out


def mark_prices(symbols=None):
    """{symbol: price or None}: one bulk tickers call (14+ symbols in ~1 call
    instead of one each), then per-symbol calls in parallel for any missing."""
    symbols = list(symbols or SYMBOLS)
    try:
        bulk = _bulk_mark_prices()
    except Exception:
        bulk = {}
    found = {s: bulk[s] for s in symbols if s in bulk}
    missing = [s for s in symbols if s not in found]
    if not missing:
        return found

    def one(sym):
        try:
            return sym, mark_price(sym)
        except Exception:
            return sym, None

    with ThreadPoolExecutor(max_workers=max(1, len(missing))) as pool:
        return {**found, **dict(pool.map(one, missing))}


_price_cache = {"at": 0.0, "prices": {}}
_price_cache_lock = threading.Lock()
PRICE_CACHE_SECONDS = 3


def cached_mark_prices():
    """All symbols' prices for the dashboard, reused for a few seconds so
    several open dashboards don't each hit the exchange on every poll. The
    monitor itself always uses fresh prices (mark_prices)."""
    with _price_cache_lock:
        if time.monotonic() - _price_cache["at"] < PRICE_CACHE_SECONDS:
            return dict(_price_cache["prices"])
        prices = mark_prices()
        _price_cache.update(at=time.monotonic(), prices=prices)
        return dict(prices)


# ---------------- CRUD ----------------
def _row(r):
    """DB row -> API dict ("direction" column is exposed as "condition")."""
    if r is None:
        return None
    d = dict(r._mapping)
    d["condition"] = d.pop("direction")
    for k in ("created_at", "triggered_at"):
        d[k] = db.iso(d[k])
    return d


def get_trigger(trigger_id):
    with db.begin() as conn:
        return _row(conn.execute(select(pt_table).where(pt_table.c.id == trigger_id)).first())


def list_triggers(limit=200):
    """Active triggers first, then the most recent finished ones."""
    order = case((pt_table.c.status == "active", 0), (pt_table.c.status == "executing", 1), else_=2)
    with db.begin() as conn:
        rows = conn.execute(select(pt_table).order_by(order, pt_table.c.id.desc()).limit(limit)).all()
    return [_row(r) for r in rows]


def _active_triggers():
    with db.begin() as conn:
        rows = conn.execute(select(pt_table).where(pt_table.c.status == "active").order_by(pt_table.c.id)).all()
    return [_row(r) for r in rows]


def validate_levels(side, entry, stop_loss, take_profit):
    """Returns an error message, or None if SL/TP are on the correct sides."""
    if side == "buy" and not (stop_loss < entry < take_profit):
        return f"For a BUY, stop-loss must be below {entry:g} and take-profit above it."
    if side == "sell" and not (take_profit < entry < stop_loss):
        return f"For a SELL, stop-loss must be above {entry:g} and take-profit below it."
    return None


def create_trigger(symbol, condition, trigger_price, side, stop_loss, take_profit, note=None, created_by=None,
                   take_profit_2=None, take_profit_3=None, source=None):
    """take_profit is T1. T2/T3 default to T1 + (T1 - entry) and T2 + (T2 - T1);
    the position exits 65% / 25% / 10% at T1 / T2 / T3 with a trailing stop."""
    symbol = (symbol or "").upper()
    if symbol not in SYMBOLS:
        raise TriggerError(f"symbol must be one of {SYMBOLS}")
    if condition not in CONDITIONS:
        raise TriggerError("condition must be 'above' or 'below'")
    if side not in SIDES:
        raise TriggerError("side must be 'buy' or 'sell'")
    for name, v in (("trigger_price", trigger_price), ("stop_loss", stop_loss), ("take_profit", take_profit)):
        if v is None or v <= 0:
            raise TriggerError(f"{name} must be a positive number")
    err = validate_levels(side, trigger_price, stop_loss, take_profit)
    if err:
        raise TriggerError(err)
    d2, d3 = default_targets(side, trigger_price, take_profit)
    take_profit_2 = take_profit_2 if take_profit_2 else d2
    take_profit_3 = take_profit_3 if take_profit_3 else (d3 if take_profit_2 == d2 else take_profit_2 + (take_profit_2 - take_profit))
    err = validate_targets(side, trigger_price, take_profit, take_profit_2, take_profit_3)
    if err:
        raise TriggerError(err)
    # Minimum reward (trade_rules.py): T1 >= 1.5x the stop distance - a closer
    # T1 is moved out (the stop stays), T2/T3 pushed beyond it if needed.
    requested_targets = (take_profit, take_profit_2, take_profit_3)
    take_profit, take_profit_2, take_profit_3, targets_adjusted = enforce_min_reward(
        side, trigger_price, stop_loss, take_profit, take_profit_2, take_profit_3)

    try:
        current = mark_price(symbol)
    except Exception as e:
        raise TriggerError(f"Could not read the current {symbol} price to validate the trigger: {e}") from e
    if condition == "above" and current >= trigger_price:
        raise TriggerError(f"{symbol} is already above {trigger_price:g} (now {current:g}) - it would fire immediately.")
    if condition == "below" and current <= trigger_price:
        raise TriggerError(f"{symbol} is already below {trigger_price:g} (now {current:g}) - it would fire immediately.")

    mode = rm.get_mode()
    with db.begin() as conn:
        trigger_id = conn.execute(pt_table.insert().values(
            symbol=symbol, direction=condition, trigger_price=trigger_price, side=side,
            stop_loss=stop_loss, take_profit=take_profit, take_profit_2=take_profit_2,
            take_profit_3=take_profit_3, mode=mode,
            note=(note or "").strip()[:200] or None, status="active", created_at=db.now_utc(),
            created_by=created_by, price_at_creation=current, source=source,
        )).inserted_primary_key[0]

    desc = _describe(get_trigger(trigger_id))
    if targets_adjusted:
        desc += (f" - targets moved from {'/'.join(f'{x:g}' for x in requested_targets)} so T1 is at least "
                 f"{MIN_T1_R:g}x the stop distance")
    rm.log_decision(symbol, "TRIGGER_CREATED", desc, {"trigger_id": trigger_id, "mode": mode})
    app_logger.log_info("price_triggers", f"Trigger #{trigger_id} created: {desc}")
    ensure_monitor_running()
    out = get_trigger(trigger_id)
    if targets_adjusted:
        out["targets_adjusted_from"] = {"t1": requested_targets[0], "t2": requested_targets[1], "t3": requested_targets[2]}
        out["target_adjustment_note"] = (
            f"T1 must be at least {MIN_T1_R:g}x the stop distance ({abs(trigger_price - stop_loss) * MIN_T1_R:g} from the "
            f"entry): targets set to T1 {take_profit:g} / T2 {take_profit_2:g} / T3 {take_profit_3:g} "
            f"(were {'/'.join(f'{x:g}' for x in requested_targets)}).")
    return out


def cancel_trigger(trigger_id):
    """Cancels an active trigger. Returns the row, or None if it doesn't exist.
    Raises TriggerError if it is no longer active."""
    t = get_trigger(trigger_id)
    if not t:
        return None
    with db.begin() as conn:
        done = conn.execute(pt_table.update()
                            .where(pt_table.c.id == trigger_id, pt_table.c.status == "active")
                            .values(status="cancelled", result=f"Cancelled at {_now()}")).rowcount
    if not done:
        raise TriggerError(f"Trigger #{trigger_id} is already {t['status']} and can't be cancelled.")
    rm.log_decision(t["symbol"], "TRIGGER_CANCELLED", f"Trigger #{trigger_id} cancelled", {"trigger_id": trigger_id})
    return get_trigger(trigger_id)


def cancel_all_active(reason="Cancelled by kill switch"):
    with db.begin() as conn:
        return conn.execute(pt_table.update().where(pt_table.c.status == "active")
                            .values(status="cancelled", result=reason)).rowcount


def _describe(t):
    targets = f"T1 {t['take_profit']:g}"
    if t.get("take_profit_2") and t.get("take_profit_3"):
        targets += f" / T2 {t['take_profit_2']:g} / T3 {t['take_profit_3']:g}"
    return (f"#{t['id']} when {t['symbol']} goes {t['condition']} {t['trigger_price']:g} -> "
            f"{t['side'].upper()} (SL {t['stop_loss']:g}, {targets}, {t['mode']} mode)")


def _finish(trigger_id, status, result, fired_price):
    with db.begin() as conn:
        conn.execute(pt_table.update().where(pt_table.c.id == trigger_id).values(
            status=status, result=result, triggered_at=db.now_utc(), fired_price=fired_price))


def _claim(trigger_id):
    """active -> executing, atomically; False if something else got there first."""
    with db.begin() as conn:
        done = conn.execute(pt_table.update()
                            .where(pt_table.c.id == trigger_id, pt_table.c.status == "active")
                            .values(status="executing")).rowcount
    return done == 1


# ---------------- Execution ----------------
def _execute(t, price, size=None, paper=False):
    """Opens the position for a fired trigger. Returns (status, result_text).
    size: the position size in coin units chosen by hand (Ask AI's Take trade); None = sized from the risk
    per trade (equity x risk % / stop distance). paper: a paper trade chosen by hand, whatever the site's mode."""
    symbol, side = t["symbol"], t["side"]
    sl, tp = t["stop_loss"], t["take_profit"]
    tp2, tp3 = t.get("take_profit_2"), t.get("take_profit_3")
    if not (tp2 and tp3):  # rules created before three targets existed
        tp2, tp3 = default_targets(side, t["trigger_price"], tp)
    targets_text = f"T1={tp:g} T2={tp2:g} T3={tp3:g}"

    mode = "paper" if paper else rm.get_mode()
    if mode != t["mode"]:
        return "failed", (f"Not executed: trigger was created in {t['mode']} mode but the system is now in "
                          f"{mode} mode. Create a new trigger if you still want this trade.")

    cfg = rm.get_config()
    rm.ensure_today_row(cfg["paper_starting_equity"])
    # Read first: in live mode it also gives the live daily loss limit its start equity.
    equity, equity_source = ts._current_equity(mode)
    if equity is None:
        return "failed", (f"Not executed: {ts.LIVE_EQUITY_MISSING.get(equity_source, equity_source)} - a live trade "
                          f"is never sized from the paper amount.")
    allowed, deny_reason = rm.can_open_new_position(symbol, mode)
    if not allowed:
        return "failed", f"Not executed: {deny_reason}"

    # The market can move past the trigger between checks; the order fills at
    # market, so the SL/TP must still be on the right side of the actual price.
    level_err = validate_levels(side, price, sl, tp)
    if level_err:
        return "failed", f"Not executed: price {price:g} is already past the stop-loss/take-profit. {level_err}"
    # Re-apply the minimum reward at the real fill price: if the market ran
    # past the trigger, the stop got further away and T1 must move out too.
    tp, tp2, tp3, targets_moved = enforce_min_reward(side, price, sl, tp, tp2, tp3)
    targets_text = f"T1={tp:g} T2={tp2:g} T3={tp3:g}"
    sl_note = f" (targets moved out: T1 >= {MIN_T1_R:g}x the stop distance)" if targets_moved else ""

    if size is None:
        size, risk_amount = rm.compute_position_size(equity, cfg["risk_per_trade_pct"], price, sl)
    else:
        size = float(size)
        risk_amount = size * abs(price - sl)
    source = t.get("source") or SOURCE_TAG
    tags = {"source": source, "trigger_id": t["id"]}

    if mode == "paper":
        # Liquidation guard: leverage from the stop distance, then the margin cap.
        leverage, lev_info = liq_guard.choose_leverage(symbol, price, sl, cfg,
                                                       contracts=liq_guard.paper_contracts(symbol, size))
        ok, why, _ = liq_guard.margin_check("paper", size * price, leverage, cfg, equity=equity, symbol=symbol)
        if not ok:
            return "failed", f"Not executed: {why}"
        # A market order: filled at Delta's best ask (buy) / bid (sell) now (the mark if Delta has no quote).
        fill, src = delta_costs.touch(symbol, side, fallback=price)
        rm.open_position(symbol, side, fill, sl, tp, size, order_ids={"paper": True, **tags},
                         take_profit_2=tp2, take_profit_3=tp3, strategy=source, leverage=leverage,
                         trail=trail_rules.futures_trail(source, cfg))
        guard = liq_guard.after_paper_entry(symbol, cfg)
        text = (f"PAPER {side.upper()} {symbol} @ {fill:g} (Delta's {src}; mark {price:g}) "
                f"(trigger {t['condition']} {t['trigger_price']:g}) "
                f"SL={sl:g}{sl_note} {targets_text} size={size:.6f} risk=${risk_amount:.2f} "
                f"{liq_guard.leverage_note(lev_info)}{guard}")
        rm.log_decision(symbol, "TRIGGER_ENTRY", text,
                        {"trigger_id": t["id"], "equity": equity, "equity_source": equity_source,
                         "risk_amount": risk_amount, "mode": mode, "leverage": lev_info})
        return "triggered", text

    creds = cs.load_credentials()
    if not creds:
        return "failed", "Not executed: mode is 'live' but no credentials are configured."
    try:
        broker = DeltaBroker(creds["api_key"], creds["api_secret"], creds["environment"])
        product = broker.get_product(symbol)
        contract_value = float(product.get("contract_value", 1) or 1)
        lots = max(1, round(size / contract_value))
        leverage, lev_info = liq_guard.choose_leverage(symbol, price, sl, cfg, product=product, contracts=lots)
        ok, why, _ = liq_guard.margin_check("live", lots * contract_value * price, leverage, cfg, broker=broker,
                                            symbol=symbol)
        if not ok:
            return "failed", f"Not executed: {why}"
        ok, why = liq_guard.opposite_check(broker, symbol, side)
        if not ok:
            return "failed", f"Not executed: {why}"
        broker.set_leverage(product["id"], leverage)   # fails -> no entry with an unknown margin
        order_resp = broker.place_multi_target_entry(
            product_id=product["id"], size=lots, side=side, entry_type="market_order",
            stop_loss_price=sl, targets=list(zip((tp, tp2, tp3), split_contracts(lots))),
        )
        order_resp["product_id"] = product["id"]
    except DeltaBrokerError as e:
        app_logger.log_error("price_triggers", f"Live order failed for trigger #{t['id']}: {e}", {"symbol": symbol})
        return "failed", f"Live order failed: {e}"
    # Booked at Delta's average fill price and the commission Delta charged (the mark / Delta's rate if not reported).
    fill, fee = delta_costs.order_fill(broker, order_resp.get("entry"))
    entry = fill or price
    rm.open_position(symbol, side, entry, sl, tp, lots, order_ids={**order_resp, **tags},
                     take_profit_2=tp2, take_profit_3=tp3, strategy=source, leverage=leverage,
                     entry_fee=fee, fee_src="delta" if fee is not None else None,
                     trail=trail_rules.futures_trail(source, cfg))
    guard = liq_guard.verify_after_fill(broker, symbol, cfg)
    at = f"{entry:g} (Delta's fill; mark {price:g})" if fill else f"~{price:g} (mark; Delta reported no fill yet)"
    text = (f"LIVE {side.upper()} {symbol} @ {at} (trigger {t['condition']} {t['trigger_price']:g}) "
            f"SL={sl:g}{sl_note} {targets_text} lots={lots} split={split_contracts(lots)} risk=${risk_amount:.2f} "
            f"{liq_guard.leverage_note(lev_info)}{guard}")
    rm.log_decision(symbol, "TRIGGER_ENTRY", text,
                    {"trigger_id": t["id"], "equity": equity, "equity_source": equity_source,
                     "risk_amount": risk_amount, "order_ids": order_resp, "mode": mode, "leverage": lev_info})
    return "triggered", text


def trade_now(symbol, side, stop_loss, take_profit, note=None, created_by=None,
              take_profit_2=None, take_profit_3=None, source=None, size=None, mode=None):
    """Market order NOW with the given stop and targets (the Zones chart's
    'Trade now'). Same gates, sizing and exchange orders as a fired trigger;
    kept as a trigger row (fired at once) so it shows in the trigger history.
    size: coin units chosen by hand (None: sized from the risk per trade).
    mode: 'paper' opens a paper trade while the site is live (Ask AI); 'live' needs the site in live mode.
    Returns the finished row; its status is 'triggered' or 'failed'."""
    symbol = (symbol or "").upper()
    if symbol not in SYMBOLS:
        raise TriggerError(f"symbol must be one of {SYMBOLS}")
    if side not in SIDES:
        raise TriggerError("side must be 'buy' or 'sell'")
    if size is not None and not (size > 0):
        raise TriggerError("size must be a positive number")
    for name, v in (("stop_loss", stop_loss), ("take_profit", take_profit)):
        if v is None or v <= 0:
            raise TriggerError(f"{name} must be a positive number")
    try:
        price = mark_price(symbol)
    except Exception as e:
        raise TriggerError(f"Could not read the current {symbol} price: {e}") from e
    err = validate_levels(side, price, stop_loss, take_profit)
    if err:
        raise TriggerError(f"{symbol} is at {price:g} now. {err}")
    d2, d3 = default_targets(side, price, take_profit)
    take_profit_2 = take_profit_2 or d2
    take_profit_3 = take_profit_3 or (d3 if take_profit_2 == d2 else take_profit_2 + (take_profit_2 - take_profit))
    err = validate_targets(side, price, take_profit, take_profit_2, take_profit_3)
    if err:
        raise TriggerError(err)

    site = rm.get_mode()
    mode = mode or site
    if mode not in ("paper", "live") or (mode == "live" and site != "live"):
        raise TriggerError("A live trade needs Manual trades set to Live (Strategies page).")
    with _exec_lock:
        with db.begin() as conn:
            trigger_id = conn.execute(pt_table.insert().values(
                symbol=symbol, direction="above" if side == "buy" else "below", trigger_price=price, side=side,
                stop_loss=stop_loss, take_profit=take_profit, take_profit_2=take_profit_2,
                take_profit_3=take_profit_3, mode=mode, note=(note or "").strip()[:200] or None,
                status="executing", created_at=db.now_utc(), created_by=created_by,
                price_at_creation=price, source=source,
            )).inserted_primary_key[0]
        t = get_trigger(trigger_id)
        try:
            status, text = _execute(t, price, size=size, paper=mode == "paper")
        except Exception as e:
            status, text = "failed", f"Error while executing: {e}"
            app_logger.log_error("price_triggers", f"Trade now #{trigger_id} crashed: {e}",
                                 {"traceback": traceback.format_exc()})
        _finish(trigger_id, status, text, price)
    if status == "failed":
        rm.log_decision(symbol, "TRIGGER_FAILED", f"#{trigger_id} (trade now): {text}", {"trigger_id": trigger_id})
    ensure_monitor_running()   # watches the new position's targets and trailing stop
    return get_trigger(trigger_id)


def list_by_source(source, limit=200):
    with db.begin() as conn:
        rows = conn.execute(select(pt_table).where(pt_table.c.source == source)
                            .order_by(pt_table.c.id.desc()).limit(limit)).all()
    return [_row(r) for r in rows]


def _is_trigger_position(pos):
    ids = pos.get("order_ids")
    if isinstance(ids, str):
        try:
            ids = json.loads(ids)
        except ValueError:
            return False
    return isinstance(ids, dict) and ids.get("source") in (SOURCE_TAG, "zones")


def _check_position_exits(prices):
    """Every 15 s: targets / trailing stop for ALL open positions (strategy
    and trigger, paper and live) - see exit_manager.py. The strategy cycle
    does the same every 10 minutes; a compare-and-set prevents double exits."""
    exit_manager.manage_all(prices)


def check_triggers():
    """One monitor pass: fetch prices for symbols with active triggers (and
    open trigger positions), fire any trigger whose condition is met."""
    global _last_check
    for extra in EXTRA_PASSES:
        try:
            extra(mark_prices)
        except Exception as e:
            app_logger.log_error("price_triggers", f"Extra monitor pass failed: {e}",
                                 {"traceback": traceback.format_exc()})
    try:
        active = _active_triggers()
        watched = {t["symbol"] for t in active} | {p["symbol"] for p in rm.get_all_open_positions()}
        if not watched:
            _last_check = {"ts": _now(), "ok": True, "error": None}
            return
        prices = mark_prices(watched)

        for t in active:
            price = prices.get(t["symbol"])
            if price is None:
                continue
            hit = price >= t["trigger_price"] if t["condition"] == "above" else price <= t["trigger_price"]
            if not hit:
                continue
            with _exec_lock:
                if not _claim(t["id"]):
                    continue
                try:
                    status, text = _execute(t, price)
                except Exception as e:
                    status, text = "failed", f"Error while executing: {e}"
                    app_logger.log_error("price_triggers", f"Trigger #{t['id']} crashed: {e}",
                                         {"traceback": traceback.format_exc()})
                _finish(t["id"], status, text, price)
                if status == "failed":
                    rm.log_decision(t["symbol"], "TRIGGER_FAILED", f"#{t['id']}: {text}", {"trigger_id": t["id"]})
                    app_logger.log_warning("price_triggers", f"Trigger #{t['id']} fired but failed: {text}")
                else:
                    app_logger.log_info("price_triggers", f"Trigger #{t['id']} executed: {text}")

        _check_position_exits(prices)
        _last_check = {"ts": _now(), "ok": True, "error": None}
    except Exception as e:
        _last_check = {"ts": _now(), "ok": False, "error": str(e)}
        app_logger.log_error("price_triggers", f"Trigger monitor pass failed: {e}",
                             {"traceback": traceback.format_exc()})


# ---------------- Monitor lifecycle ----------------
def ensure_monitor_running():
    global _monitor
    if _monitor and _monitor.running:
        return
    _monitor = BackgroundScheduler(timezone="UTC")
    _monitor.add_job(check_triggers, IntervalTrigger(seconds=CHECK_SECONDS), id="price_trigger_monitor",
                     max_instances=1, coalesce=True, next_run_time=datetime.now(timezone.utc))
    _monitor.start()


def monitor_status():
    return {
        "running": bool(_monitor and _monitor.running),
        "interval_seconds": CHECK_SECONDS,
        "last_check": _last_check,
    }
