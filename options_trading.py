"""
Options trading: buy/sell calls and puts now, or when a price trigger fires
===========================================================================
Positions: one open row per option (symbol) per mode in option_positions.
Buying/selling the same option nets into it - same direction adds (average
entry), the other direction reduces/closes it and realizes P&L. Flipping
long<->short in one order is refused (close first). Every fill is recorded
in option_fills.
Exception (SHARED_SOURCES): each Twin spreads / Ladder spreads trade has its
own row (contracts, fills, fees, P&L), also when several of them hold the
same option on the same side - Delta holds the total. Such a row is closed
by its id (position_id). An option is never held long by one trade and
short by another: that would net on Delta.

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
  - max_option_contracts (risk config) caps any one manual or Ask AI position's open
    contracts; a strategy's own positions: its Max contracts setting instead (contracts_cap).
  - The daily loss circuit breaker blocks new/added exposure (reducing is
    always allowed). Realized option P&L (after fees) counts toward it.
  - Live orders need confirm=true; opening or adding to a SHORT (selling an
    option you don't own - loss can far exceed the premium) also needs the
    phrase "SELL OPTIONS". Triggers are confirmed the same way at creation.
  - Option triggers remember their mode and never fire in another mode.
  - The kill switch cancels option triggers and closes open option positions.
  - Option triggers that BUY an option may carry exits on the UNDERLYING's
    price (stop-loss, T1-T3; option_exit_plans): after the fill, 65% of the
    contracts are sold when the underlying reaches T1, 25% at T2 and the rest
    at T3; the stop (all remaining contracts) moves to the entry after T1 and
    to T1 after T2 - the same rules as futures (trade_rules). T1 is at least
    1.5x the stop distance.
  - set_exits: the same exits set or changed by hand on any open position that is not a
    strategy's leg, bought or sold (a short is bought back).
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
import delta_margin
import options_market as om
import risk_manager as rm
import trade_rules
from db import option_condors, option_exit_plans, option_fills, option_positions, option_triggers
from delta_broker import DeltaBroker, DeltaBrokerError

SELL_PHRASE = "SELL OPTIONS"
EXIT_SOURCES = ("manual", "option_trigger", "option_exit")   # positions with their own stop / targets (not a trade's legs)
DEFAULT_SLIPPAGE_PCT = 5.0
MIN_MINUTES_TO_EXPIRY = 10
_lock = threading.Lock()  # one order at a time: netting reads then writes the position


# the strategies that trade options live: a strategy's position is its own - no other order may add to it, and
# a strategy never trades into a position it does not own (live_options.py checks before it sends anything)
STRATEGY_SOURCES = ("daily_premium", "dp_overnight", "dp_trend2130", "iron_condor", "gold_condor", "twin_spreads",
                    "ladder_spreads")
# strategies whose live trades may hold the same option, on the same side only: one position row per trade
SHARED_SOURCES = ("twin_spreads", "ladder_spreads")
# what may still reduce or close a strategy's live position: by hand (Options page, kill switch), the
# liquidation guard, option triggers / exit plans, the trade controls' leg levels
CLOSERS = ("manual", "liq_guard", "option_trigger", "option_exit", "leg_level")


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
    """Delta option fee: min(taker rate x underlying notional, cap x premium), plus 18% GST (as the
    commission Delta charges a live fill)."""
    cv = p["contract_value"]
    notional_fee = (p.get("taker_commission_rate") or 0) * (spot or 0) * cv * contracts
    premium_cap = (p.get("premium_commission_rate") or 1) * price * cv * contracts
    return round(max(0.0, min(notional_fee, premium_cap)) * (1 + trade_rules.GST), 6)


def _pos_view(r):
    d = dict(r._mapping)
    for k in ("expiry", "opened_at", "closed_at", "margin_at"):
        d[k] = db.iso(d.get(k))
    return d


def _open_position(conn, mode, symbol, lock=False, position_id=None):
    """The open position an order on `symbol` nets into: row position_id, or the option's only open one (None without
    one). OptionsError when position_id is not open, or several trades hold the option and none was named."""
    q = select(option_positions).where(option_positions.c.mode == mode, option_positions.c.status == "open",
                                       option_positions.c.product_symbol == symbol)
    if position_id is not None:
        q = q.where(option_positions.c.id == position_id)
    rows = conn.execute((q.with_for_update() if lock else q).order_by(option_positions.c.id)).all()
    if position_id is not None and not rows:
        raise OptionsError(f"Position #{position_id} ({symbol}) is not open.")
    if len(rows) > 1:
        raise OptionsError(f"{len(rows)} trades hold {symbol} (positions {', '.join(f'#{r.id}' for r in rows)}): "
                           f"close the trade or the position itself, not the option.")
    return rows[0] if rows else None


def share_clash(rows, side, source):
    """Why a new position of `source` on an option with these open live rows can't be opened on `side` (long /
    short), or None: only SHARED_SOURCES' trades share an option, and only on the same side."""
    for r in rows:
        held = f"#{r.id}, {r.side} {r.contracts}, {r.source or 'manual'}"
        if source not in SHARED_SOURCES or r.source not in SHARED_SOURCES:
            return (f"{r.product_symbol} already has an open live position ({held}): two trades on one option would "
                    f"net into one position.")
        if r.side != side:
            return (f"{r.product_symbol} is held {r.side} by another trade ({held}) and this one needs it {side}: the "
                    f"two would cancel out on Delta.")
    return None


def _check_new_row(mode, symbol, action, source):
    if mode != "live":
        raise OptionsError("Only live trades of a strategy get their own position on an option.")
    with db.begin() as conn:
        rows = conn.execute(select(option_positions).where(
            option_positions.c.mode == mode, option_positions.c.status == "open",
            option_positions.c.product_symbol == symbol)).all()
    why = share_clash(rows, "long" if action == "buy" else "short", source)
    if why:
        raise OptionsError(why)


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


def _check_owner(pos, effect, source):
    """Live only: options_trading keeps one position per option, so an order on an option a strategy holds would
    net into that strategy's trade (and a strategy's order into someone else's position)."""
    if pos is None or (pos.source or "manual") == source:
        return
    if source in STRATEGY_SOURCES:
        raise OptionsError(f"{pos.product_symbol} already has an open live position (#{pos.id}, {pos.source or 'manual'}): "
                           f"a strategy only trades its own positions.")
    if pos.source in STRATEGY_SOURCES and not (effect in ("reduce", "close") and source in CLOSERS):
        raise OptionsError(f"{pos.product_symbol} is held by the {pos.source} strategy (live position #{pos.id}): "
                           f"it can only be reduced or closed here, not added to.")


def _strategy_max_lots(source):
    """(max_lots, page) of a strategy's own Max contracts setting."""
    if source == "daily_premium":
        import daily_premium as m
        return m.get_settings()["max_lots"], "Daily premium"
    if source == "dp_overnight":
        import daily_premium_overnight as m
        return m.get_settings()["max_lots"], "DP Overnight"
    if source == "dp_trend2130":
        import daily_premium_trend21 as m
        return m.get_settings()["max_lots"], "DP Trend 21:30"
    if source == "iron_condor":
        import iron_condor_paper as m
        return m.SECTION.get_settings()["max_lots"], "Iron condor"
    if source == "gold_condor":
        import gold_condor_paper as m
        return m.SECTION.get_settings()["max_lots"], "Gold condor"
    if source == "twin_spreads":
        import twin_spreads as m
        return m.get_settings()["max_lots"], "Twin spreads"
    if source == "ladder_spreads":
        import ladder_spreads as m
        return m.get_settings()["max_lots"], "Ladder spreads"
    return None


def contracts_cap(source=None):
    """(max open contracts of one option position, where that is set). A strategy's own orders: that strategy's
    Max contracts setting (max_lots) - its trades are sized as a % of its capital, so the shared limit does not
    apply to them. Everything else (manual and Ask AI trades): Risk management's max_option_contracts. Only
    server code sets an order's source."""
    own = _strategy_max_lots(source)
    if own is not None:
        return int(own[0]), f"Max contracts in the {own[1]} settings"
    return int(rm.get_config().get("max_option_contracts", 10)), "'max_option_contracts' on the Risk Management page"


def _check_new_exposure(pos, effect, contracts, mode, source=None):
    if effect not in ("open", "add"):
        return
    limit, where = contracts_cap(source)
    total = contracts + (pos.contracts if pos is not None else 0)
    if total > limit:
        raise OptionsError(f"Limit: at most {limit} open contracts per option position (this would be {total}). "
                           f"Change {where}.")
    if mode == "live" and rm.day_start_equity("live") is None:
        _read_live_balance()
    tripped, info = rm.is_daily_breaker_tripped(mode)   # this mode's losses only
    if tripped:
        raise OptionsError(rm.breaker_text(info) + ".")


def _read_live_balance():
    """Reads the Delta balance once before the first live entry of the day, so
    the live daily loss limit has the day's start equity (risk_manager.note_live_balance)."""
    try:
        import liq_guard   # local: only needed here
        liq_guard.usd_wallet(_broker())
    except Exception:
        pass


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
                source="manual", note=None, mode=None, skip_confirmation=False, new_position=False,
                position_id=None):
    """Buys or sells `contracts` of option `symbol` now. Returns
    {"position", "fill", "message"}. Raises OptionsError when refused.
    new_position: opens a position row of its own (live SHARED_SOURCES trades); position_id: only reduces or
    closes that row."""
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
        if new_position:
            _check_new_row(mode, symbol, action, source)
            pos = None
        else:
            with db.begin() as conn:
                pos = _open_position(conn, mode, symbol, position_id=position_id)
        effect, new_side = _plan(pos, action, contracts)
        if position_id is not None and effect not in ("reduce", "close"):
            raise OptionsError(f"Position #{position_id} is {pos.side}: this order would add to it, not close it.")
        if mode == "live":
            _check_owner(pos, effect, source)
        _check_new_exposure(pos, effect, contracts, mode, source)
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

        result = _record_fill(mode, p, action, filled, fill_price, fee, order_json, source, note, spot=spot,
                              position_id=pos.id if pos is not None else None, new_position=new_position)
    text = (f"{mode.upper()} {action.upper()} {filled}x {symbol} @ {fill_price:g}"
            f"{'' if filled == contracts else f' (of {contracts} requested)'} fee {fee:.4f}")
    rm.log_decision(p["underlying"], f"OPTION_{action.upper()}", text,
                    {"symbol": symbol, "contracts": filled, "price": fill_price, "mode": mode, "source": source})
    app_logger.log_info("options", text)
    return {**result, "message": text}


def _record_fill(mode, p, action, contracts, price, fee, order_json, source, note, spot=None, position_id=None,
                 new_position=False):
    """Applies a fill to the option's position (position_id when given; new_position: always a new row; one
    transaction) and books P&L. Capital used: an open / add stores the margin estimated from Delta's rates (delta_margin.py; a live one is replaced by
    Delta's own figure within a minute), a reduce scales it down, a close keeps it."""
    now = db.now_utc()
    cv = p["contract_value"]
    grew = False
    with db.begin() as conn:
        pos = (None if new_position else
               _open_position(conn, mode, p["symbol"], lock=True, position_id=position_id))
        realized = 0.0
        if pos is None:
            pos_id = conn.execute(option_positions.insert().values(
                mode=mode, status="open", product_id=p["product_id"], product_symbol=p["symbol"],
                underlying=p["underlying"], option_type=p["option_type"], strike=p["strike"],
                expiry=_expiry_dt(p), side="long" if action == "buy" else "short", contracts=contracts,
                contract_value=cv, entry_price=price, realized_pnl=0, fees=fee, opened_at=now,
                source=source, note=(note or "")[:200] or None)).inserted_primary_key[0]
            grew = True
        else:
            pos_id = pos.id
            same = (pos.side == "long") == (action == "buy")
            if same:
                n = pos.contracts + contracts
                avg = (pos.entry_price * pos.contracts + price * contracts) / n
                conn.execute(option_positions.update().where(option_positions.c.id == pos.id).values(
                    contracts=n, entry_price=avg, fees=pos.fees + fee))
                grew = True
            else:
                direction = 1 if pos.side == "long" else -1
                realized = (price - pos.entry_price) * contracts * cv * direction
                left = pos.contracts - contracts
                values = {"contracts": left, "realized_pnl": pos.realized_pnl + realized,
                          "fees": pos.fees + fee, "exit_price": price}
                if left == 0:
                    values.update(status="closed", closed_at=now)
                elif pos.margin_usd is not None and pos.contracts:
                    values["margin_usd"] = round(pos.margin_usd * left / pos.contracts, 4)
                conn.execute(option_positions.update().where(option_positions.c.id == pos.id).values(**values))
        fill_id = conn.execute(option_fills.insert().values(
            position_id=pos_id, ts=now, action=action, contracts=contracts, price=price,
            realized_pnl=realized, fee=fee, mode=mode, order_json=order_json)).inserted_primary_key[0]
        row = conn.execute(select(option_positions).where(option_positions.c.id == pos_id)).first()
    _book_pnl(realized - fee)
    view = _pos_view(row)
    if grew:
        if spot is not None and delta_margin.cached(row.product_symbol):
            view.update(_store_margin(row.id, spot))
        else:   # Delta must be asked: not while the order lock is held (the next leg waits)
            threading.Thread(target=_store_margin, args=(row.id, spot), daemon=True).start()
    return {"position": view, "fill": {"id": fill_id, "action": action, "contracts": contracts,
                                                  "price": price, "fee": fee, "realized_pnl": realized}}


def _store_margin(position_id, spot):
    """Capital used of an option position just opened / added to: estimated from Delta's rates at
    the coin price `spot` (read now when not given). {} when it can't be worked out."""
    try:
        with db.begin() as conn:
            row = conn.execute(select(option_positions).where(option_positions.c.id == position_id)).first()
        if row is None or row.status != "open":
            return {}
        if spot is None:
            spot = om.quote(row.product_symbol).get("spot")
        m = delta_margin.option_estimate(row.product_symbol, row.side, row.contracts, row.entry_price, spot)
        if m is None:
            return {}
        now = db.now_utc()
        with db.begin() as conn:
            conn.execute(option_positions.update().where(option_positions.c.id == row.id).values(
                margin_usd=round(m, 4), margin_src="estimate", margin_at=now))
        return {"margin_usd": round(m, 4), "margin_src": "estimate", "margin_at": db.iso(now)}
    except Exception as e:
        app_logger.log_warning("options", f"Capital used of option position #{position_id}: "
                                          f"couldn't estimate the margin: {e}")
        return {}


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
                       slippage_pct, confirm=confirm, mode=pos.mode, position_id=pos.id)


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
    plans = {}
    if open_rows:
        with db.begin() as conn:
            for e in conn.execute(select(option_exit_plans).where(
                    option_exit_plans.c.position_id.in_([r.id for r in open_rows]),
                    option_exit_plans.c.status == "active")):
                plans[e.position_id] = _plan_view(e)
    items = []
    for r in open_rows:
        v = _pos_view(r)
        v["exits"] = plans.get(r.id)
        for k in ("current_stop", "t1", "t2", "t3", "targets_hit"):
            v[f"exit_{k}"] = (v["exits"] or {}).get(k)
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
    delta_margin.fill_option_positions(items)   # open positions from before Capital used was recorded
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
SETTLE_DELAY_MIN = 6      # first look for Delta's settlement this long after expiry (as iron_condor_paper)
SETTLE_WAIT_MIN = 30      # still not published this long after expiry: Delta's rule from its index
SETTLE_ASK_SECONDS = 30   # ask Delta about one position at most this often
SETTLE_TIMEOUT_S = 5      # one try, short: this runs in the price monitor loop
_settle_asked = {}        # position id -> when Delta was last asked
_settle_paused = {"until": None}   # Delta could not be reached: no asking before this time


def _settlement(r, now):
    """(value of the option at expiry per coin, settlement price or None, source) of an expired position:
    Delta's own settlement value of the option ("Delta"; the price is worked out from it when the option
    expired in the money), as the Iron condor section and the backtests settle (iron_condor_paper); still
    not published SETTLE_WAIT_MIN after expiry, Delta's rule from its index ("index": the average of its
    last 30 minutes). None while neither is available yet."""
    import iron_condor_paper as icp     # local: its settlement helpers are shared with the backtests
    exp = r.expiry.replace(tzinfo=timezone.utc) if r.expiry.tzinfo is None else r.expiry
    late = now >= exp + timedelta(minutes=SETTLE_WAIT_MIN)
    try:
        v = icp.delta_settlement(r.product_symbol, timeout=SETTLE_TIMEOUT_S, tries=1)
    except Exception:
        if not late:
            raise                        # Delta can't be reached: asked again later
        v = None
    if v is not None:
        return v, (icp.price_from_settled(r.strike, r.option_type, v) if v > 0 else None), "Delta"
    if not late:
        return None
    px = icp.index_settlement(r.underlying, int(exp.timestamp()), timeout=SETTLE_TIMEOUT_S)   # raises on a network error
    if px is None:
        return None
    return (max(px - r.strike, 0.0) if r.option_type == "call" else max(r.strike - px, 0.0)), px, "index"


def settle_expired():
    """Closes open positions whose option has expired, at Delta's own settlement value of the option
    (_settlement), looked for from SETTLE_DELAY_MIN after expiry."""
    now = db.now_utc()
    if _settle_paused["until"] and now < _settle_paused["until"]:
        return
    with db.begin() as conn:
        rows = conn.execute(select(option_positions).where(
            option_positions.c.status == "open",
            option_positions.c.expiry <= now - timedelta(minutes=SETTLE_DELAY_MIN))).all()
    for k in [k for k, t in _settle_asked.items() if t < now - timedelta(hours=6)]:
        _settle_asked.pop(k, None)
    for r in rows:
        if r.id in _settle_asked and _settle_asked[r.id] > now - timedelta(seconds=SETTLE_ASK_SECONDS):
            continue
        _settle_asked[r.id] = now
        try:
            got = _settlement(r, now)
        except Exception as e:
            app_logger.log_warning("options", f"Can't settle #{r.id} {r.product_symbol} yet: {e}")
            _settle_paused["until"] = now + timedelta(seconds=SETTLE_ASK_SECONDS)
            break                        # Delta can't be reached: no more asking on this pass
        if got is None:
            continue                     # Delta has not published it yet
        intrinsic, s, src = got
        _settle_asked.pop(r.id, None)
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
                    order_json={"settlement_price": s, "source": src, "intrinsic": intrinsic}))
        if done:
            _book_pnl(realized)
            at = f"{r.underlying} {s:g} ({src})" if s is not None else f"worthless ({src})"
            text = f"{r.mode.upper()} {r.product_symbol} expired: {at} -> value {intrinsic:g}, P&L {realized:.4f}"
            rm.log_decision(r.underlying, "OPTION_EXPIRED", text, {"position_id": r.id})
            app_logger.log_info("options", text)


# ---------------------------------------------------------------- triggers
def _plan_view(e):
    if e is None:
        return None
    return {"id": e.id, "status": e.status, "direction": e.direction, "entry_level": e.entry_level,
            "stop_loss": e.stop_loss, "t1": e.t1, "t2": e.t2, "t3": e.t3, "current_stop": e.current_stop,
            "targets_hit": e.targets_hit, "initial_contracts": e.initial_contracts, "note": e.note,
            "position_id": e.position_id, "trigger_id": e.trigger_id}


def _trigger_view(r):
    d = dict(r._mapping)
    d["condition"] = d.pop("direction")
    for k in ("expiry", "created_at", "triggered_at"):
        d[k] = db.iso(d[k])
    with db.begin() as conn:
        e = conn.execute(select(option_exit_plans).where(option_exit_plans.c.trigger_id == r.id)).first()
    d["exits"] = _plan_view(e)
    for k in ("stop_loss", "t1", "t2", "t3"):
        d[f"exit_{k}"] = getattr(e, k) if e is not None else None
    return d


def list_triggers(limit=200):
    with db.begin() as conn:
        rows = conn.execute(select(option_triggers).order_by(
            (option_triggers.c.status != "active"), option_triggers.c.id.desc()).limit(limit)).all()
    return [_trigger_view(r) for r in rows]


def _exit_levels(p, trigger_price, exits):
    """Validated {direction, stop_loss, t1, t2, t3, note} for a trigger's
    exits (underlying levels), or None when no exits were asked for."""
    if not exits or all(exits.get(k) is None for k in ("stop_loss", "t1", "t2", "t3")):
        return None
    sl, t1 = exits.get("stop_loss"), exits.get("t1")
    if not sl or not t1:
        raise OptionsError("Exits need at least a stop-loss and T1 (underlying prices).")
    direction = "buy" if p["option_type"] == "call" else "sell"     # call profits as the underlying rises
    entry = float(trigger_price)
    if (direction == "buy" and sl >= entry) or (direction == "sell" and sl <= entry):
        raise OptionsError(f"For a {p['option_type'].upper()} the stop-loss must be "
                           f"{'below' if direction == 'buy' else 'above'} the trigger price {entry:g}.")
    t2, t3 = exits.get("t2"), exits.get("t3")
    if t2 is None or t3 is None:
        d2, d3 = trade_rules.default_targets(direction, entry, t1)
        t2, t3 = t2 or d2, t3 or d3
    t1n, t2n, t3n, adjusted = trade_rules.enforce_min_reward(direction, entry, float(sl), float(t1), float(t2), float(t3))
    err = trade_rules.validate_targets(direction, entry, t1n, t2n, t3n)
    if err:
        raise OptionsError(err)
    note = (f"T1 moved {t1:g} -> {t1n:g} (T1 must be at least {trade_rules.MIN_T1_R:g}x the stop distance)"
            if adjusted else None)
    return {"direction": direction, "stop_loss": float(sl), "t1": t1n, "t2": t2n, "t3": t3n, "note": note}


def set_exits(position_id, stop_loss=None, t1=None, t2=None, t3=None, user=None):
    """Sets or changes an open option position's stop-loss and targets, all on the UNDERLYING's price
    (option_exit_plans; manage_exits closes 65% at T1, 25% at T2, the rest at T3 and everything at the stop). A call
    bought or a put sold gains as the coin rises, the others as it falls. None = kept (T2 / T3 of a new plan:
    worked out from T1). A target already hit can't be changed."""
    with db.begin() as conn:
        pos = conn.execute(select(option_positions).where(option_positions.c.id == position_id)).first()
        e = conn.execute(select(option_exit_plans).where(option_exit_plans.c.position_id == position_id,
                                                         option_exit_plans.c.status == "active")).first()
    if pos is None:
        raise LookupError(f"Option position #{position_id} not found")
    if pos.status != "open" or pos.contracts <= 0:
        raise OptionsError(f"Position #{position_id} is already {pos.status}.")
    with db.begin() as conn:
        legs = {i for ids in conn.execute(select(option_condors.c.position_ids).where(
            option_condors.c.status == "open")).scalars() for i in ids or []}
    if pos.source not in EXIT_SOURCES or pos.id in legs:
        raise OptionsError(f"Position #{position_id} is a leg of a strategy's trade: change the levels of that trade.")
    if pos.mode != rm.get_mode():
        raise OptionsError(f"Position #{position_id} is a {pos.mode}-mode position; switch to {pos.mode} mode to change "
                           f"its stop and targets.")
    sent = {"stop_loss": stop_loss, "t1": t1, "t2": t2, "t3": t3}
    if all(v is None for v in sent.values()):
        raise OptionsError("Send a stop-loss or a target to change.")
    for k, v in sent.items():
        if v is not None and not (math.isfinite(float(v)) and float(v) > 0):
            raise OptionsError(f"{k} must be a positive price.")
    spot = om.spot(pos.underlying)
    if not spot:
        raise OptionsError(f"No {pos.underlying} price right now - try again in a moment.")
    up = (pos.option_type == "call") == (pos.side == "long")
    direction, hit = ("buy" if up else "sell"), (e.targets_hit if e is not None else 0)
    for k in (1, 2, 3):
        if k <= hit and sent[f"t{k}"] is not None:
            raise OptionsError(f"T{k} has already been hit.")
    old = {"stop_loss": e.current_stop, "t1": e.t1, "t2": e.t2, "t3": e.t3} if e is not None else {}
    new = {k: float(v) if v is not None else old.get(k) for k, v in sent.items()}
    if new["stop_loss"] is None or new["t1"] is None:
        raise OptionsError("A stop-loss and T1 are both needed.")
    d2, d3 = trade_rules.default_targets(direction, spot, new["t1"])
    new["t2"], new["t3"] = new["t2"] or d2, new["t3"] or d3
    beyond = (lambda a, b: a > b) if up else (lambda a, b: a < b)
    side = "above" if up else "below"
    if not beyond(spot, new["stop_loss"]):
        raise OptionsError(f"The stop-loss must be {'below' if up else 'above'} {pos.underlying} now ({spot:g}), or it "
                           f"would close the position at once.")
    ts_ = [new["t1"], new["t2"], new["t3"]]
    last = spot
    for k, v in enumerate(ts_, 1):
        if k <= hit:
            continue
        if v <= 0:
            raise OptionsError(f"T{k} worked out from T1 is not a price: send T{k} too.")
        if not beyond(v, last):
            raise OptionsError(f"T{k} must be {side} " + (f"{pos.underlying} now ({spot:g})." if last == spot else
                                                          f"T{k - 1} ({last:g})."))
        last = v
    # the stop moves to entry_level after T1: a plan set now (or a T1 moved inside the old entry) counts from here
    entry = e.entry_level if e is not None and (hit or beyond(new["t1"], e.entry_level)) else spot
    values = dict(stop_loss=new["stop_loss"] if not hit else e.stop_loss, current_stop=new["stop_loss"], t1=new["t1"],
                  t2=new["t2"], t3=new["t3"], entry_level=entry, note=f"Set by {user or 'hand'}")
    with db.begin() as conn:
        if e is not None:
            n = conn.execute(option_exit_plans.update().where(
                option_exit_plans.c.id == e.id, option_exit_plans.c.status == "active",
                option_exit_plans.c.targets_hit == hit).values(**values)).rowcount
            if not n:
                raise OptionsError("A target or the stop was just hit: look at the position again.")
        else:
            conn.execute(option_exit_plans.insert().values(
                position_id=pos.id, mode=pos.mode, underlying=pos.underlying, watch_symbol=om.UNDERLYINGS[pos.underlying],
                direction=direction, targets_hit=0, initial_contracts=pos.contracts, status="active", **values))
        row = conn.execute(select(option_exit_plans).where(option_exit_plans.c.position_id == pos.id,
                                                           option_exit_plans.c.status == "active")).first()
    text = (f"{pos.mode.upper()} option position #{pos.id} {pos.product_symbol}: exits on {pos.underlying} set by hand - "
            f"stop {new['stop_loss']:g}, T1 {new['t1']:g}, T2 {new['t2']:g}, T3 {new['t3']:g}")
    rm.log_decision(pos.underlying, "OPTION_EXITS_SET", text, {"position_id": pos.id, "plan_id": row.id})
    app_logger.log_info("options", text)
    return _plan_view(row)


def create_trigger(symbol, condition, trigger_price, action, contracts, slippage_pct=DEFAULT_SLIPPAGE_PCT,
                   confirm=False, phrase=None, note=None, created_by=None, exits=None):
    """exits: optional {"stop_loss","t1","t2","t3"} on the UNDERLYING's price
    (BUY triggers only) - managed automatically after the fill."""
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

    levels = _exit_levels(p, trigger_price, exits)
    if levels and action != "buy":
        raise OptionsError("Automatic stop-loss / targets are for BUY triggers (long calls or puts) only.")

    mode = rm.get_mode()
    with db.begin() as conn:
        pos = _open_position(conn, mode, symbol)
    if levels and pos is not None:
        raise OptionsError(f"A {mode} position in {symbol} is already open - close it first, so the automatic "
                           f"exits manage only this trade.")
    effect, new_side = _plan(pos, action, contracts)
    _check_new_exposure(pos, effect, contracts, mode)
    _check_confirmation(mode, effect, new_side, confirm, phrase)

    with db.begin() as conn:
        tid = conn.execute(option_triggers.insert().values(
            underlying=p["underlying"], watch_symbol=om.UNDERLYINGS[p["underlying"]], direction=condition,
            trigger_price=trigger_price, product_symbol=symbol, option_type=p["option_type"], strike=p["strike"],
            expiry=_expiry_dt(p), side=action, contracts=contracts, max_slippage_pct=slippage_pct or 0, mode=mode,
            note=(note or "").strip()[:200] or None, status="active", created_by=created_by,
            price_at_creation=current)).inserted_primary_key[0]
        if levels:
            conn.execute(option_exit_plans.insert().values(
                trigger_id=tid, mode=mode, underlying=p["underlying"], watch_symbol=om.UNDERLYINGS[p["underlying"]],
                direction=levels["direction"], entry_level=trigger_price, stop_loss=levels["stop_loss"],
                t1=levels["t1"], t2=levels["t2"], t3=levels["t3"], current_stop=levels["stop_loss"],
                status="pending", note=levels["note"]))
        row = conn.execute(select(option_triggers).where(option_triggers.c.id == tid)).first()
    text = (f"Option trigger #{tid}: when {p['underlying']} goes {condition} {trigger_price:g} -> "
            f"{action.upper()} {contracts}x {symbol} ({mode} mode)")
    if levels:
        text += (f"; exits on {p['underlying']}: SL {levels['stop_loss']:g}, T1 {levels['t1']:g}, "
                 f"T2 {levels['t2']:g}, T3 {levels['t3']:g}")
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
    with db.begin() as conn:
        conn.execute(option_exit_plans.update().where(option_exit_plans.c.trigger_id == t.id,
                                                      option_exit_plans.c.status == "pending").values(
            status="active", position_id=res["position"]["id"], entry_level=price,
            initial_contracts=res["fill"]["contracts"]))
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


def _cancel_orphan_plans():
    """Pending exit plans whose trigger is no longer active/executing
    (cancelled, expired, failed) will never get a position."""
    with db.begin() as conn:
        live = select(option_triggers.c.id).where(option_triggers.c.status.in_(("active", "executing")))
        conn.execute(option_exit_plans.update().where(option_exit_plans.c.status == "pending",
                                                      option_exit_plans.c.trigger_id.not_in(live))
                     .values(status="cancelled", note="Trigger did not fill - no exits to manage"))


def _plan_note(plan_id, text, status=None, **values):
    with db.begin() as conn:
        conn.execute(option_exit_plans.update().where(option_exit_plans.c.id == plan_id).values(
            note=text[:1000], **({"status": status} if status else {}), **values))


def _sell(pos, contracts, why, e):
    """Closes `contracts` of an option position for an exit: a long is sold, a short bought back. Returns the
    number actually closed (live orders are IOC and can fill partly/not at all)."""
    res = place_order(pos.product_symbol, "sell" if pos.side == "long" else "buy", contracts, "market", slippage_pct=20, confirm=True,
                      source="option_exit", note=f"exit plan #{e.id}: {why}", mode=pos.mode,
                      skip_confirmation=True, position_id=pos.id)
    return (res.get("fill") or {}).get("contracts", 0), res["message"]


def manage_exits(prices_for):
    """Applies stop-loss / T1-T3 (on the underlying's price) to every active
    exit plan. Runs in the price monitor loop (every few seconds)."""
    _cancel_orphan_plans()
    with db.begin() as conn:
        plans = conn.execute(select(option_exit_plans).where(option_exit_plans.c.status == "active")).all()
    if not plans:
        return
    prices = prices_for({e.watch_symbol for e in plans})
    mode = rm.get_mode()
    for e in plans:
        with db.begin() as conn:
            pos = conn.execute(select(option_positions).where(option_positions.c.id == e.position_id)).first()
        if pos is None or pos.status != "open" or pos.contracts <= 0:
            _plan_note(e.id, f"Position {'closed' if pos is not None else 'missing'} - exits finished.", "done")
            continue
        if pos.expiry and (pos.expiry if pos.expiry.tzinfo else pos.expiry.replace(tzinfo=timezone.utc)) <= db.now_utc():
            continue        # expired: settle_expired closes it at Delta's settlement
        if pos.mode != mode:
            continue        # a paper position can't be closed in live mode (and vice versa); wait
        price = prices.get(e.watch_symbol)
        if price is None:
            continue
        buy = e.direction == "buy"
        try:
            stop_hit = price <= e.current_stop if buy else price >= e.current_stop
            if stop_hit:
                why = trade_rules.stop_reason(e.targets_hit)
                sold, msg = _sell(pos, pos.contracts, f"{why} at {e.underlying} {price:g}", e)
                left = pos.contracts - sold
                text = f"{why}: {e.underlying} {price:g} crossed the stop {e.current_stop:g} - {msg}"
                _plan_note(e.id, text if left == 0 else text + f" ({left} contracts still open - retrying)",
                           "done" if left == 0 else None)
                if sold:
                    rm.log_decision(e.underlying, f"OPTION_EXIT_{why}", text, {"position_id": pos.id, "plan_id": e.id})
                continue
            hit, stop, contracts_left = e.targets_hit, e.current_stop, pos.contracts
            splits = trade_rules.split_contracts(e.initial_contracts or pos.contracts)
            for k, level in ((1, e.t1), (2, e.t2), (3, e.t3)):
                if hit >= k or not (price >= level if buy else price <= level):
                    continue
                n = contracts_left if k == 3 else min(splits[k - 1], contracts_left)
                sold, msg = (_sell(pos, n, f"T{k} at {e.underlying} {price:g}", e) if n > 0 else (0, "nothing to sell"))
                if n > 0 and sold == 0:
                    _plan_note(e.id, f"T{k} reached ({e.underlying} {price:g}) but the sell didn't fill: {msg} - retrying")
                    break
                contracts_left -= sold
                hit = k
                stop = trade_rules.trailing_stop(e.direction, hit, e.entry_level, e.t1, stop)
                text = (f"T{k}: {e.underlying} {price:g} reached {level:g} - closed {sold} of {pos.contracts}; "
                        f"stop now {stop:g}. {msg}")
                done = k == 3 or contracts_left <= 0
                _plan_note(e.id, text, "done" if done else None, targets_hit=hit, current_stop=stop)
                rm.log_decision(e.underlying, f"OPTION_EXIT_T{k}", text, {"position_id": pos.id, "plan_id": e.id})
                if done:
                    break
                with db.begin() as conn:
                    pos = conn.execute(select(option_positions).where(option_positions.c.id == pos.id)).first()
        except OptionsError as ex:
            if (e.note or "") != f"Exit failed: {ex}":
                app_logger.log_warning("options", f"Option exit plan #{e.id} ({pos.product_symbol}) failed: {ex}")
            _plan_note(e.id, f"Exit failed: {ex}")


def monitor_pass(prices_for):
    """Called by the price-trigger monitor every few seconds."""
    def condors():
        import condor_manager   # local: condor_manager imports this module
        condor_manager.check(prices_for)

    for step in (settle_expired, lambda: check_triggers(prices_for), lambda: manage_exits(prices_for), condors):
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
