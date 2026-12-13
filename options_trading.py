"""
Options trading: buy/sell calls and puts now, or when a price trigger fires
===========================================================================
Positions: one open row per option (symbol) per mode in option_positions.
Buying/selling the same option nets into it - same direction adds (average
entry), the other direction reduces/closes it and realizes P&L. Flipping
long<->short in one order is refused (close first). Every fill is recorded
in option_fills.

Prices are per 1 coin of the underlying (Delta's quote); one contract is
`contract_value` coins, so cash amounts = price * contracts * contract_value.

Fills
  paper  at the live best ask (buy) / best bid (sell). A limit order only
         fills if it is marketable right now (paper has no resting orders).
  live   always an immediate-or-cancel LIMIT order on Delta Exchange (market
         orders on thin option books can fill at absurd prices): "market"
         = limit at ask*(1+slippage) / bid*(1-slippage). Only what actually
         filled is recorded, at the exchange's average fill price and fee.

Safety
  - max_option_contracts (risk config) caps any one position's open contracts.
  - The daily loss circuit breaker blocks new/added exposure (reducing is
    always allowed). Realized option P&L (after fees) counts toward it.
  - Live orders need confirm=true; opening or adding to a SHORT (selling an
    option you don't own - loss can far exceed the premium) also needs the
    phrase "SELL OPTIONS". Triggers are confirmed the same way at creation.
  - Option triggers remember their mode and never fire in another mode.
  - The kill switch cancels option triggers and closes open option positions.
  - Expired positions are settled at intrinsic value (approximate
    settlement price: the perp's 1-minute close at expiry; on live
    accounts Delta settles the real cash itself).
"""
import math
import threading
import traceback
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

import app_logger
import credential_store as cs
import db
import options_market as om
import risk_manager as rm
from db import option_fills, option_positions, option_triggers
from delta_broker import DeltaBroker, DeltaBrokerError

SELL_PHRASE = "SELL OPTIONS"
DEFAULT_SLIPPAGE_PCT = 5.0
MIN_MINUTES_TO_EXPIRY = 10
_lock = threading.Lock()  # one order at a time: netting reads then writes the position


class OptionsError(ValueError):
    """Refused request - the API returns its message as a 400."""


# ---------------------------------------------------------------- helpers
def _expiry_dt(p):
    return datetime.fromisoformat(p["expiry"].replace("Z", "+00:00"))


def _round_tick(price, tick, up):
    if not tick:
        return round(price, 4)
    n = price / tick
    return round((math.ceil(n - 1e-9) if up else math.floor(n + 1e-9)) * tick, 8)


def estimate_fee(p, price, contracts, spot):
    """Delta option fee: min(taker rate x underlying notional, cap x premium)."""
    cv = p["contract_value"]
    notional_fee = (p.get("taker_commission_rate") or 0) * (spot or 0) * cv * contracts
    premium_cap = (p.get("premium_commission_rate") or 1) * price * cv * contracts
    return round(max(0.0, min(notional_fee, premium_cap)), 6)


def _pos_view(r):
    d = dict(r._mapping)
    for k in ("expiry", "opened_at", "closed_at"):
        d[k] = db.iso(d[k])
    return d


def _open_position(conn, mode, symbol, lock=False):
    q = select(option_positions).where(option_positions.c.mode == mode, option_positions.c.status == "open",
                                       option_positions.c.product_symbol == symbol)
    return conn.execute(q.with_for_update() if lock else q).first()


def _plan(pos, action, contracts):
    """What an order does to the current position: (effect, new_side)."""
    if pos is None:
        return "open", ("long" if action == "buy" else "short")
    same = (pos.side == "long" and action == "buy") or (pos.side == "short" and action == "sell")
    if same:
        return "add", pos.side
    if contracts > pos.contracts:
        raise OptionsError(f"That would flip your {pos.side} position of {pos.contracts} contract(s). "
                           f"Close it first (at most {pos.contracts} contract(s) in this direction).")
    return ("close" if contracts == pos.contracts else "reduce"), pos.side


def _check_new_exposure(pos, effect, contracts):
    if effect not in ("open", "add"):
        return
    limit = int(rm.get_config().get("max_option_contracts", 10))
    total = contracts + (pos.contracts if pos is not None else 0)
    if total > limit:
        raise OptionsError(f"Limit: at most {limit} open contracts per option position (this would be {total}). "
                           f"Change 'max_option_contracts' on the Risk Management page.")
    tripped, info = rm.is_daily_breaker_tripped()
    if tripped:
        raise OptionsError(f"Daily loss circuit breaker is tripped - no new exposure today: {info}")


def _check_confirmation(mode, effect, new_side, confirm, phrase):
    if mode != "live":
        return
    if not confirm:
        raise OptionsError("Live order: confirmation required (confirm=true).")
    if new_side == "short" and effect in ("open", "add") and (phrase or "").strip().upper() != SELL_PHRASE:
        raise OptionsError(f"Selling an option you don't own can lose far more than the premium. "
                           f"Type '{SELL_PHRASE}' to confirm.")


def _broker():
    creds = cs.load_credentials()
    if not creds:
        raise OptionsError("Mode is 'live' but no Delta Exchange credentials are saved.")
    return DeltaBroker(creds["api_key"], creds["api_secret"], creds["environment"])


# ---------------------------------------------------------------- orders
def place_order(symbol, action, contracts, order_type="market", limit_price=None,
                slippage_pct=DEFAULT_SLIPPAGE_PCT, confirm=False, phrase=None,
                source="manual", note=None, mode=None, skip_confirmation=False):
    """Buys or sells `contracts` of option `symbol` now. Returns
    {"position", "fill", "message"}. Raises OptionsError when refused."""
    if action not in ("buy", "sell"):
        raise OptionsError("action must be 'buy' or 'sell'")
    if order_type not in ("market", "limit"):
        raise OptionsError("order_type must be 'market' or 'limit'")
    try:
        contracts = int(contracts)
    except (TypeError, ValueError):
        raise OptionsError("contracts must be a whole number")
    if contracts < 1:
        raise OptionsError("contracts must be at least 1")
    if order_type == "limit" and (limit_price is None or limit_price <= 0):
        raise OptionsError("limit_price must be a positive number for a limit order")

    try:
        p = om.product(symbol)
        q = om.quote(symbol)
    except Exception as e:
        raise OptionsError(f"Could not load {symbol}: {e}") from e
    if _expiry_dt(p) <= datetime.now(timezone.utc) + timedelta(minutes=1):
        raise OptionsError(f"{symbol} has expired or expires within a minute.")

    mode = mode or rm.get_mode()
    with _lock:
        with db.begin() as conn:
            pos = _open_position(conn, mode, symbol)
        effect, new_side = _plan(pos, action, contracts)
        _check_new_exposure(pos, effect, contracts)
        if not skip_confirmation:
            _check_confirmation(mode, effect, new_side, confirm, phrase)

        bid, ask, spot = q.get("bid"), q.get("ask"), q.get("spot")
        touch = ask if action == "buy" else bid
        if order_type == "limit":
            price_cap = float(limit_price)
        else:
            if not touch:
                raise OptionsError(f"No {'offer' if action == 'buy' else 'bid'} for {symbol} right now - "
                                   f"use a limit order or try another strike.")
            slip = max(0.0, float(slippage_pct or 0)) / 100
            price_cap = touch * (1 + slip) if action == "buy" else touch * (1 - slip)
        price_cap = _round_tick(price_cap, p["tick_size"], up=(action == "buy"))

        if mode == "paper":
            if not touch:
                raise OptionsError(f"No {'offer' if action == 'buy' else 'bid'} for {symbol} - can't fill in paper.")
            if (action == "buy" and price_cap < touch) or (action == "sell" and price_cap > touch):
                raise OptionsError(f"Paper orders fill only if marketable now: the {'ask' if action == 'buy' else 'bid'} "
                                   f"is {touch:g}, your limit is {price_cap:g}.")
            filled, fill_price = contracts, touch
            fee = estimate_fee(p, fill_price, filled, spot)
            order_json = {"paper": True, "bid": bid, "ask": ask, "fee_estimated": True}
        else:
            try:
                broker = _broker()
                ex_product = broker.get_product(symbol)
                resp = broker.place_order(product_id=ex_product["id"], size=contracts, side=action,
                                          order_type="limit_order", limit_price=price_cap, time_in_force="ioc",
                                          reduce_only=effect in ("reduce", "close"))
            except DeltaBrokerError as e:
                app_logger.log_error("options", f"Live {action} {contracts} {symbol} failed: {e}")
                raise OptionsError(f"Live order failed: {e}") from e
            unfilled = int(float(resp.get("unfilled_size") or 0))
            filled = int(float(resp.get("size") or contracts)) - unfilled
            fill_price = float(resp.get("average_fill_price") or 0) or price_cap
            fee = abs(float(resp.get("paid_commission") or 0))
            order_json = resp
            if filled <= 0:
                msg = (f"LIVE {action} {contracts} {symbol}: nothing filled at {price_cap:g} or better "
                       f"(immediate-or-cancel) - no position change.")
                app_logger.log_warning("options", msg)
                return {"position": _pos_view(pos) if pos else None, "fill": None, "message": msg}

        result = _record_fill(mode, p, action, filled, fill_price, fee, order_json, source, note)
    text = (f"{mode.upper()} {action.upper()} {filled}x {symbol} @ {fill_price:g}"
            f"{'' if filled == contracts else f' (of {contracts} requested)'} fee {fee:.4f}")
    rm.log_decision(p["underlying"], f"OPTION_{action.upper()}", text,
                    {"symbol": symbol, "contracts": filled, "price": fill_price, "mode": mode, "source": source})
    app_logger.log_info("options", text)
    return {**result, "message": text}


def _record_fill(mode, p, action, contracts, price, fee, order_json, source, note):
    """Applies a fill to the position (one transaction) and books P&L."""
    now = db.now_utc()
    cv = p["contract_value"]
    with db.begin() as conn:
        pos = _open_position(conn, mode, p["symbol"], lock=True)
        realized = 0.0
        if pos is None:
            pos_id = conn.execute(option_positions.insert().values(
                mode=mode, status="open", product_id=p["product_id"], product_symbol=p["symbol"],
                underlying=p["underlying"], option_type=p["option_type"], strike=p["strike"],
                expiry=_expiry_dt(p), side="long" if action == "buy" else "short", contracts=contracts,
                contract_value=cv, entry_price=price, realized_pnl=0, fees=fee, opened_at=now,
                source=source, note=(note or "")[:200] or None)).inserted_primary_key[0]
        else:
            pos_id = pos.id
            same = (pos.side == "long") == (action == "buy")
            if same:
                n = pos.contracts + contracts
                avg = (pos.entry_price * pos.contracts + price * contracts) / n
                conn.execute(option_positions.update().where(option_positions.c.id == pos.id).values(
                    contracts=n, entry_price=avg, fees=pos.fees + fee))
            else:
                direction = 1 if pos.side == "long" else -1
                realized = (price - pos.entry_price) * contracts * cv * direction
                left = pos.contracts - contracts
                values = {"contracts": left, "realized_pnl": pos.realized_pnl + realized,
                          "fees": pos.fees + fee, "exit_price": price}
                if left == 0:
                    values.update(status="closed", closed_at=now)
                conn.execute(option_positions.update().where(option_positions.c.id == pos.id).values(**values))
        fill_id = conn.execute(option_fills.insert().values(
            position_id=pos_id, ts=now, action=action, contracts=contracts, price=price,
            realized_pnl=realized, fee=fee, mode=mode, order_json=order_json)).inserted_primary_key[0]
        row = conn.execute(select(option_positions).where(option_positions.c.id == pos_id)).first()
    _book_pnl(realized - fee)
    return {"position": _pos_view(row), "fill": {"id": fill_id, "action": action, "contracts": contracts,
                                                  "price": price, "fee": fee, "realized_pnl": realized}}


def _book_pnl(amount):
    if amount:
        cfg = rm.get_config()
        rm.ensure_today_row(cfg["paper_starting_equity"])
        rm.record_realized_pnl(amount)


def close_position(position_id, order_type="market", limit_price=None,
                   slippage_pct=DEFAULT_SLIPPAGE_PCT, confirm=False, contracts=None):
    with db.begin() as conn:
        pos = conn.execute(select(option_positions).where(option_positions.c.id == position_id)).first()
    if pos is None:
        raise LookupError(f"Option position #{position_id} not found")
    if pos.status != "open":
        raise OptionsError(f"Position #{position_id} is already {pos.status}.")
    if pos.mode != rm.get_mode():
        raise OptionsError(f"Position #{position_id} is a {pos.mode}-mode position; switch to {pos.mode} mode to close it.")
    n = int(contracts or pos.contracts)
    return place_order(pos.product_symbol, "sell" if pos.side == "long" else "buy", n, order_type, limit_price,
                       slippage_pct, confirm=confirm, mode=pos.mode)


# ---------------------------------------------------------------- views
def positions(include_closed=50):
    """Open positions with live mark/bid/ask and unrealized P&L, then recent closed ones."""
    with db.begin() as conn:
        open_rows = conn.execute(select(option_positions).where(option_positions.c.status == "open")
                                 .order_by(option_positions.c.id)).all()
        closed_rows = conn.execute(select(option_positions).where(option_positions.c.status != "open")
                                   .order_by(option_positions.c.id.desc()).limit(include_closed)).all()
    quotes = {}
    for u in {r.underlying for r in open_rows}:
        try:
            quotes.update(om.tickers(u))
        except Exception:
            pass
    items = []
    for r in open_rows:
        v = _pos_view(r)
        q = quotes.get(r.product_symbol) or {}
        direction = 1 if r.side == "long" else -1
        mark = q.get("mark")
        exit_quote = q.get("bid") if r.side == "long" else q.get("ask")  # price you'd close at now
        scale = r.contracts * r.contract_value
        v.update(mark=mark, bid=q.get("bid"), ask=q.get("ask"), iv=q.get("iv"), delta=q.get("delta"),
                 theta=q.get("theta"), spot=q.get("spot"),
                 premium_value=(mark * scale) if mark is not None else None,
                 unrealized_pnl=((mark - r.entry_price) * scale * direction) if mark is not None else None,
                 close_now_pnl=((exit_quote - r.entry_price) * scale * direction) if exit_quote else None)
        items.append(v)
    summary = {
        "open_count": len(items),
        "unrealized_pnl": round(sum(i["unrealized_pnl"] or 0 for i in items), 6),
        "realized_pnl_open": round(sum(i["realized_pnl"] for i in items), 6),
    }
    return {"open": items, "closed": [_pos_view(r) for r in closed_rows], "summary": summary, "mode": rm.get_mode()}


def fills(position_id):
    with db.begin() as conn:
        rows = conn.execute(select(option_fills).where(option_fills.c.position_id == position_id)
                            .order_by(option_fills.c.id)).all()
    return [{**dict(r._mapping), "ts": db.iso(r.ts)} for r in rows]


# ---------------------------------------------------------------- expiry
def settle_expired():
    """Closes open positions whose option has expired, at intrinsic value."""
    cutoff = db.now_utc() - timedelta(minutes=2)
    with db.begin() as conn:
        rows = conn.execute(select(option_positions).where(option_positions.c.status == "open",
                                                           option_positions.c.expiry <= cutoff)).all()
    for r in rows:
        try:
            s = om.settlement_price(r.underlying, db.iso(r.expiry))
        except Exception as e:
            app_logger.log_warning("options", f"Can't settle #{r.id} {r.product_symbol} yet: {e}")
            continue
        intrinsic = max(s - r.strike, 0.0) if r.option_type == "call" else max(r.strike - s, 0.0)
        direction = 1 if r.side == "long" else -1
        realized = (intrinsic - r.entry_price) * r.contracts * r.contract_value * direction
        now = db.now_utc()
        with db.begin() as conn:
            done = conn.execute(option_positions.update().where(option_positions.c.id == r.id,
                                                                option_positions.c.status == "open").values(
                status="expired", closed_at=now, exit_price=intrinsic, contracts=0,
                realized_pnl=r.realized_pnl + realized)).rowcount
            if done:
                conn.execute(option_fills.insert().values(
                    position_id=r.id, ts=now, action="settle", contracts=r.contracts, price=intrinsic,
                    realized_pnl=realized, fee=0, mode=r.mode,
                    order_json={"settlement_price_approx": s, "intrinsic": intrinsic}))
        if done:
            _book_pnl(realized)
            text = (f"{r.mode.upper()} {r.product_symbol} expired: {r.underlying} ~{s:g} -> intrinsic {intrinsic:g}, "
                    f"P&L {realized:.4f}")
            rm.log_decision(r.underlying, "OPTION_EXPIRED", text, {"position_id": r.id})
            app_logger.log_info("options", text)


# ---------------------------------------------------------------- triggers
def _trigger_view(r):
    d = dict(r._mapping)
    d["condition"] = d.pop("direction")
    for k in ("expiry", "created_at", "triggered_at"):
        d[k] = db.iso(d[k])
    return d


def list_triggers(limit=200):
    with db.begin() as conn:
        rows = conn.execute(select(option_triggers).order_by(
            (option_triggers.c.status != "active"), option_triggers.c.id.desc()).limit(limit)).all()
    return [_trigger_view(r) for r in rows]


def create_trigger(symbol, condition, trigger_price, action, contracts, slippage_pct=DEFAULT_SLIPPAGE_PCT,
                   confirm=False, phrase=None, note=None, created_by=None):
    if condition not in ("above", "below"):
        raise OptionsError("condition must be 'above' or 'below'")
    if action not in ("buy", "sell"):
        raise OptionsError("action must be 'buy' or 'sell'")
    if not trigger_price or trigger_price <= 0:
        raise OptionsError("trigger_price must be a positive number")
    try:
        contracts = int(contracts)
    except (TypeError, ValueError):
        raise OptionsError("contracts must be a whole number")
    if contracts < 1:
        raise OptionsError("contracts must be at least 1")
    if not (0 <= (slippage_pct or 0) <= 50):
        raise OptionsError("slippage_pct must be between 0 and 50")
    p = om.product(symbol)
    if _expiry_dt(p) <= datetime.now(timezone.utc) + timedelta(minutes=MIN_MINUTES_TO_EXPIRY):
        raise OptionsError(f"{symbol} expires within {MIN_MINUTES_TO_EXPIRY} minutes - pick a later expiry.")
    current = om.spot(p["underlying"])
    if condition == "above" and current >= trigger_price:
        raise OptionsError(f"{p['underlying']} is already above {trigger_price:g} (now {current:g}) - it would fire immediately.")
    if condition == "below" and current <= trigger_price:
        raise OptionsError(f"{p['underlying']} is already below {trigger_price:g} (now {current:g}) - it would fire immediately.")

    mode = rm.get_mode()
    with db.begin() as conn:
        pos = _open_position(conn, mode, symbol)
    effect, new_side = _plan(pos, action, contracts)
    _check_new_exposure(pos, effect, contracts)
    _check_confirmation(mode, effect, new_side, confirm, phrase)

    with db.begin() as conn:
        tid = conn.execute(option_triggers.insert().values(
            underlying=p["underlying"], watch_symbol=om.UNDERLYINGS[p["underlying"]], direction=condition,
            trigger_price=trigger_price, product_symbol=symbol, option_type=p["option_type"], strike=p["strike"],
            expiry=_expiry_dt(p), side=action, contracts=contracts, max_slippage_pct=slippage_pct or 0, mode=mode,
            note=(note or "").strip()[:200] or None, status="active", created_by=created_by,
            price_at_creation=current)).inserted_primary_key[0]
        row = conn.execute(select(option_triggers).where(option_triggers.c.id == tid)).first()
    text = (f"Option trigger #{tid}: when {p['underlying']} goes {condition} {trigger_price:g} -> "
            f"{action.upper()} {contracts}x {symbol} ({mode} mode)")
    rm.log_decision(p["underlying"], "OPTION_TRIGGER_CREATED", text, {"trigger_id": tid})
    app_logger.log_info("options", text)
    return _trigger_view(row)


def cancel_trigger(trigger_id, reason=None):
    with db.begin() as conn:
        done = conn.execute(option_triggers.update().where(option_triggers.c.id == trigger_id,
                                                           option_triggers.c.status == "active")
                            .values(status="cancelled", result=reason or "Cancelled")).rowcount
        row = conn.execute(select(option_triggers).where(option_triggers.c.id == trigger_id)).first()
    if row is None:
        raise LookupError(f"Option trigger #{trigger_id} not found")
    if not done:
        raise OptionsError(f"Option trigger #{trigger_id} is already {row.status}.")
    return _trigger_view(row)


def cancel_all_triggers(reason="Cancelled by kill switch"):
    with db.begin() as conn:
        return conn.execute(option_triggers.update().where(option_triggers.c.status == "active")
                            .values(status="cancelled", result=reason)).rowcount


def _fire(t, price):
    if rm.get_mode() != t.mode:
        return "failed", None, (f"Not executed: created in {t.mode} mode, system is now in {rm.get_mode()} mode.")
    try:
        res = place_order(t.product_symbol, t.side, t.contracts, "market", slippage_pct=t.max_slippage_pct,
                          source="option_trigger", note=f"trigger #{t.id}", mode=t.mode, skip_confirmation=True)
    except OptionsError as e:
        return "failed", None, f"Not executed: {e}"
    if not res.get("fill"):
        return "failed", None, res["message"]
    return "triggered", res["position"]["id"], res["message"]


def check_triggers(prices_for):
    """Fires active option triggers whose condition is met. `prices_for` maps
    a set of perp symbols to {symbol: mark price}."""
    now = db.now_utc()
    with db.begin() as conn:
        conn.execute(option_triggers.update().where(option_triggers.c.status == "active",
                                                    option_triggers.c.expiry <= now + timedelta(minutes=1))
                     .values(status="expired", result="Option expired before the trigger fired"))
        active = conn.execute(select(option_triggers).where(option_triggers.c.status == "active")
                              .order_by(option_triggers.c.id)).all()
    if not active:
        return
    prices = prices_for({t.watch_symbol for t in active})
    for t in active:
        price = prices.get(t.watch_symbol)
        if price is None:
            continue
        if not (price >= t.trigger_price if t.direction == "above" else price <= t.trigger_price):
            continue
        with db.begin() as conn:
            claimed = conn.execute(option_triggers.update().where(option_triggers.c.id == t.id,
                                                                  option_triggers.c.status == "active")
                                   .values(status="executing")).rowcount
        if not claimed:
            continue
        try:
            status, pos_id, text = _fire(t, price)
        except Exception as e:
            status, pos_id, text = "failed", None, f"Error while executing: {e}"
            app_logger.log_error("options", f"Option trigger #{t.id} crashed: {e}",
                                 {"traceback": traceback.format_exc()})
        with db.begin() as conn:
            conn.execute(option_triggers.update().where(option_triggers.c.id == t.id).values(
                status=status, result=text, triggered_at=db.now_utc(), fired_price=price, position_id=pos_id))
        rm.log_decision(t.underlying, "OPTION_TRIGGER_" + ("FIRED" if status == "triggered" else "FAILED"),
                        f"#{t.id}: {text}", {"trigger_id": t.id})
        (app_logger.log_info if status == "triggered" else app_logger.log_warning)(
            "options", f"Option trigger #{t.id} {status}: {text}")


def monitor_pass(prices_for):
    """Called by the price-trigger monitor every few seconds."""
    for step in (settle_expired, lambda: check_triggers(prices_for)):
        try:
            step()
        except Exception as e:
            app_logger.log_error("options", f"Options monitor step failed: {e}",
                                 {"traceback": traceback.format_exc()})


def recover_interrupted():
    with db.begin() as conn:
        conn.execute(option_triggers.update().where(option_triggers.c.status == "executing").values(
            status="failed", result="Interrupted by a restart while executing - check option positions"))


def kill_all():
    """Kill switch: cancel option triggers, close every open option position of the current mode."""
    cancelled = cancel_all_triggers()
    closed, errors = [], []
    mode = rm.get_mode()
    with db.begin() as conn:
        rows = conn.execute(select(option_positions).where(option_positions.c.status == "open",
                                                           option_positions.c.mode == mode)).all()
    for r in rows:
        try:
            res = close_position(r.id, "market", slippage_pct=20, confirm=True)
            closed.append({"symbol": r.product_symbol, "message": res["message"]})
        except Exception as e:
            errors.append({"symbol": r.product_symbol, "error": str(e)})
    return {"cancelled_option_triggers": cancelled, "closed_options": closed, "option_errors": errors}
