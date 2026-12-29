"""
Liquidation guard: no bot position should ever reach Delta's liquidation price
=============================================================================
Delta Exchange India margins every position on its own (isolated margin). A
position is liquidated when its margin plus unrealized P&L falls to the
maintenance margin, roughly when the price has moved 1/leverage - MM% against
it; Delta then also cancels the position's stop and target orders. Four layers
keep a position away from that point:

1. Leverage per trade (choose_leverage). The risk setting "leverage" is a
   maximum (crypto and metals); "leverage_stocks" is the maximum for the
   bStocks perps, which can jump at the US market open. The bot picks less
   when the stop is wide, so the liquidation price sits at least
   "liq_buffer_x" (default 2) times the stop distance from the entry:
       L = floor(1 / (buffer x stop% + MM% + ALLOWANCE))
   MM% is the product's maintenance margin (Delta /v2/products). Sizing stays
   risk-based, so leverage changes the margin locked, never the dollar risk.

2. Margin check before the order (margin_check). Live: from Delta's wallet,
   the margin already locked (positions + orders) plus the new trade's must
   stay within "max_margin_pct" of the balance, and the new margin plus the
   entry fee must fit in the available balance. Paper: the same with the open
   paper positions' margin. A trade that fails is skipped, not shrunk.

3. Check after the fill (verify_after_fill). Reads the position back from
   Delta until it has a liquidation price, and requires
   |entry - liquidation| >= liq_buffer_x x |entry - stop|; otherwise the
   position is closed at once (reason LIQ_GUARD) and an e-mail goes out.

4. Watchdog (monitor_pass, every price-monitor pass, ~15 s), for positions
   the bot opened that are open on Delta:
   - a stop-loss order Delta reports as cancelled is placed again;
   - price FAILED_STOP_X x the stop distance past the stop (the stop did not
     fill) -> close at market;
   - price has used close_at of the way from the entry to the liquidation
     price -> close at market (0.75 at a 2x buffer: half way between the
     stop and the liquidation price);
   - a live short option leg with the same 75% rule: the Daily Premium trade
     it belongs to is closed whole, any other short is bought back; a new
     Daily Premium short leg must also have its liquidation price at least
     entry + buffer x (spread width - entry) or the trade is closed;
   - a position on Delta the bot did not open is reported by e-mail (at most
     once an hour), never closed.
"""
import math
import threading
import time
import traceback
from datetime import datetime, timedelta, timezone

import requests
from sqlalchemy import select

import app_logger
import credential_store as cs
import db
import delta_costs
import exit_manager
import fetch_data
import risk_manager as rm
from delta_broker import DeltaBroker, DeltaBrokerError
from trade_rules import (bankruptcy_price, liquidation_price, margin_verdict, option_liq_estimate,
                         past_level, taker_fee)

ALLOWANCE = 0.002          # fees + liquidation penalty kept between the buffer and Delta's price (0.2% of price)
FAILED_STOP_X = 0.5        # close when the price is this x the initial stop distance past the stop
CLOSE_AT_MAX = 0.85        # never wait longer than this share of the way to the liquidation price
VERIFY_TRIES, VERIFY_WAIT = 6, 1.0      # after an entry: read the position back up to 6 x 1 s
NEW_OPTION_MINUTES = 10    # an option leg this young gets the after-fill check
ALERT_SECONDS = 3600       # the same warning e-mail at most once an hour
PRODUCT_TTL = 3600
FALLBACK_LIMITS = (0.02, 25.0)  # product unreadable: assume MM 2% and 25x max (the strictest listed product)
SOURCE = "liq_guard"

_products = {}             # symbol -> (fetched_at, product dict)
_products_lock = threading.Lock()
_alerts = {}               # key -> last sent (epoch s)
_option_checked = set()    # option position ids that passed the after-fill check
_events = []               # recent guard actions, newest last (status endpoint)
_events_lock = threading.Lock()


# ---------------------------------------------------------------- settings
def settings(cfg=None):
    cfg = cfg or rm.get_config()

    def num(key, lo, hi):
        try:
            v = float(cfg.get(key, rm.DEFAULT_CONFIG[key]))
        except (TypeError, ValueError):
            v = float(rm.DEFAULT_CONFIG[key])
        return min(max(v, lo), hi)

    buffer_x = num("liq_buffer_x", 1.2, 10.0)
    return {
        "max_leverage": rm.get_leverage(cfg),
        "max_leverage_stocks": num("leverage_stocks", 1, rm.MAX_LEVERAGE),
        "buffer_x": buffer_x,
        "max_margin_pct": num("max_margin_pct", 0, 100),
        "close_at": close_at(buffer_x),
        "paper_options": bool(cfg.get("liq_paper_options", rm.DEFAULT_CONFIG["liq_paper_options"])),
    }


def option_close_at(cfg=None):
    """liq_close_at for the option backtests (daily_premium_bt / iron_condor_bt):
    close_at when the paper option estimate is on (liq_paper_options), else 0
    (off). 0 on any error, so a backtest never fails on it."""
    try:
        s = settings(cfg)
        return float(s["close_at"]) if s["paper_options"] else 0.0
    except Exception:
        return 0.0


def close_at(buffer_x):
    """Share of the entry -> liquidation distance at which the watchdog
    closes: half way between the stop (1/buffer of the way) and liquidation."""
    return min(CLOSE_AT_MAX, (1 + 1 / buffer_x) / 2)


def is_stock(symbol):
    """bStocks perps (US shares and the Nasdaq 100): they can gap at the US open."""
    return "bStocks" in fetch_data.ASSETS.get(symbol, "") or (symbol or "").endswith("BUSD")


# ---------------------------------------------------------------- products
def product_info(symbol, product=None):
    """Delta's product record (margins, max leverage), cached for an hour.
    `product` (already fetched by the caller) refreshes the cache."""
    now = time.time()
    with _products_lock:
        if product:
            _products[symbol] = (now, product)
            return product
        hit = _products.get(symbol)
        if hit and now - hit[0] < PRODUCT_TTL:
            return hit[1]
    try:
        r = requests.get(f"{fetch_data.BASE}/products/{symbol}", timeout=10)
        r.raise_for_status()
        p = r.json()["result"]
    except Exception:
        return hit[1] if hit else None   # stale beats nothing; None -> fallback limits
    with _products_lock:
        _products[symbol] = (now, p)
    return p


def _num(v, default=None):
    try:
        x = float(v)
        return x if math.isfinite(x) else default
    except (TypeError, ValueError):
        return default


def limits(product, contracts=0):
    """(maintenance margin as a fraction, max leverage) of a position of
    `contracts` in `product`. Delta quotes margins in % plus a per-contract
    scaling factor (bigger positions need more margin)."""
    if not product:
        return FALLBACK_LIMITS
    im = _num(product.get("initial_margin"), 0) + _num(product.get("initial_margin_scaling_factor"), 0) * contracts
    mm = _num(product.get("maintenance_margin"), 0) + _num(product.get("maintenance_margin_scaling_factor"), 0) * contracts
    if im <= 0 or mm <= 0:
        return FALLBACK_LIMITS
    return mm / 100.0, min(100.0 / im, float(rm.MAX_LEVERAGE))


# ---------------------------------------------------------------- 1. leverage
def choose_leverage(symbol, entry, stop, cfg=None, product=None, contracts=0):
    """(leverage, info): the highest whole leverage that keeps the liquidation
    price buffer_x x the stop distance away, within the configured maximum
    for the symbol's class and the product's own maximum."""
    s = settings(cfg)
    stock = is_stock(symbol)
    cap = s["max_leverage_stocks"] if stock else s["max_leverage"]
    mm, product_max = limits(product_info(symbol, product), contracts)
    stop_frac = abs(entry - stop) / entry if entry else 0.0
    safe = 1.0 / (s["buffer_x"] * stop_frac + mm + ALLOWANCE)
    choice = min(cap, product_max, safe)
    lev = max(1, int(math.floor(choice + 1e-9)))
    by = "stop distance" if choice == safe and safe < cap else ("product maximum" if choice == product_max
                                                               else "stock maximum" if stock else "maximum")
    info = {"leverage": lev, "limited_by": by, "max": cap, "safe": round(safe, 2), "product_max": round(product_max, 2),
            "mm_pct": round(mm * 100, 4), "stop_pct": round(stop_frac * 100, 3), "buffer_x": s["buffer_x"],
            "stock": stock}
    return lev, info


def leverage_note(info):
    if info["limited_by"] == "stop distance":
        return (f"leverage {info['leverage']}x (lowered from {info['max']:g}x: stop {info['stop_pct']:g}% away, "
                f"liquidation kept {info['buffer_x']:g}x the stop distance away)")
    return f"leverage {info['leverage']}x"


# ---------------------------------------------------------------- 2. margin
def usd_wallet(broker):
    """Delta's USD wallet: balance, available, locked margin (positions + orders)."""
    rows = broker.get_balances() or []
    w = next((r for r in rows if r.get("asset_symbol") == "USD"), None) or {}
    used = sum(_num(w.get(k), 0) for k in ("position_margin", "order_margin"))
    balance = _num(w.get("balance"), 0)
    rm.note_live_balance(balance)   # the first read of the day: the live daily loss limit's start equity
    return {"balance": balance, "available": _num(w.get("available_balance"), 0), "used": used}


def paper_used_margin():
    """Margin of the open paper futures positions: value at entry / leverage."""
    total = 0.0
    for p in rm.get_all_open_positions():
        if not exit_manager._paper(p):
            continue
        lev = _num(p.get("leverage")) or rm.get_leverage()
        total += abs(float(p["size"])) * float(p["entry_price"]) / max(lev, 1.0)
    return total


def margin_check(mode, notional, leverage, cfg=None, equity=None, broker=None, symbol=None):
    """(ok, reason, info) for a new futures position of value `notional` (its entry fee at
    `symbol`'s Delta taker rate)."""
    s = settings(cfg)
    new = notional / max(leverage, 1)
    fee = notional * taker_fee(symbol)
    if mode == "live":
        w = usd_wallet(broker)
        balance, available, used = w["balance"], w["available"], w["used"]
    else:
        balance = float(equity or 0)
        used = paper_used_margin()
        available = balance - used
    info = {"new_margin": round(new, 4), "used_margin": round(used, 4), "balance": round(balance, 4),
            "available": round(available, 4), "max_margin_pct": s["max_margin_pct"], "leverage": leverage}
    ok, reason = margin_verdict(new, fee, balance, used, available, s["max_margin_pct"], leverage)
    return ok, reason, info


def opposite_check(broker, symbol, side):
    """(ok, reason) for a new live futures position. Delta keeps one net position per coin: an order against a
    position that is already open there closes that one instead of opening a new trade, and the new stop would then
    protect nothing. Raises DeltaBrokerError if the positions can't be read (no entry then)."""
    p = _open_on_delta(broker.get_positions()).get(symbol)
    size = _num(p.get("size"), 0) if p else 0
    if size == 0 or (size > 0) == (side == "buy"):
        return True, ""
    held, want = ("long", "short") if size > 0 else ("short", "long")
    return False, (f"a {held} of {abs(size):g} contracts in {symbol} is already open on Delta. This {want} would close "
                   f"or shrink it instead of opening a new trade - close the {held} first.")


# ---------------------------------------------------------------- helpers
def _event(kind, symbol, text, **extra):
    e = {"ts": datetime.now(timezone.utc).isoformat(), "kind": kind, "symbol": symbol, "text": text, **extra}
    with _events_lock:
        _events.append(e)
        del _events[:-50]
    return e


def _email(subject, body, key=None):
    """Sends in the background (SMTP can take seconds); `key` limits the same
    alert to once per ALERT_SECONDS."""
    if key is not None:
        now = time.time()
        if now - _alerts.get(key, 0) < ALERT_SECONDS:
            return
        _alerts[key] = now

    def send():
        try:
            import trade_controls   # local: trade_controls imports the options modules
            trade_controls.send_email(subject, body)
        except Exception as e:
            app_logger.log_warning("liq_guard", f"Alert e-mail not sent ({e}): {subject}")

    threading.Thread(target=send, daemon=True).start()


def _report(kind, symbol, text, level="warning", email=True, key=None, **extra):
    """Logs a guard action (decision log, app log, recent events) and e-mails
    it; `key` limits the e-mail to once an hour (a failure retried every pass)."""
    _event(kind, symbol, text, **extra)
    rm.log_decision(symbol, "LIQ_GUARD", text, {"kind": kind, **extra})
    (app_logger.log_error if level == "error" else app_logger.log_warning)("liq_guard", text)
    if email:
        _email(f"Liquidation guard: {symbol} - {kind.replace('_', ' ')}", text, key=key)


def _broker():
    creds = cs.load_credentials()
    if not creds:
        return None
    return DeltaBroker(creds["api_key"], creds["api_secret"], creds["environment"])


def _open_on_delta(rows):
    """{product_symbol: position} for Delta positions with a non-zero size."""
    out = {}
    for p in rows or []:
        if _num(p.get("size"), 0) != 0:
            out[p.get("product_symbol") or str(p.get("product_id"))] = p
    return out


def _used_share(side, entry, price, liq):
    """How much of the entry -> liquidation distance the price has used (0..1+)."""
    if side in ("buy", "long"):
        span = entry - liq
        return (entry - price) / span if span > 0 else None
    span = liq - entry
    return (price - entry) / span if span > 0 else None


def _close_future(symbol, price, broker, why, kind):
    try:
        ev = exit_manager.close_manual(symbol, price, broker, reason="LIQ_GUARD")
    except DeltaBrokerError as e:
        _report("close_failed", symbol, f"{symbol}: {why} - but the close order FAILED: {e}. Close it on Delta now "
                                        f"(the guard retries every pass).", level="error", key=f"close-failed:{symbol}")
        return False
    if ev is None:
        return False
    _report(kind, symbol, f"{symbol} closed at {ev.get('exit_price', price):g} - {why}. P&L {ev.get('pnl') or 0:.2f} USD.",
            pnl=ev.get("pnl"))
    return True


# ---------------------------------------------------------------- 3. after the fill
def _check_new_future(pos, dpos, broker, s, price=None):
    """Liquidation at least buffer_x x the stop distance away, on Delta's own
    numbers; else the position is closed. Returns True if it was closed."""
    symbol, side = pos["symbol"], pos["side"]
    entry = _num(dpos.get("entry_price")) or float(pos["entry_price"])
    liq = _num(dpos.get("liquidation_price"))
    stop = _num(pos.get("initial_stop_loss")) or float(pos["stop_loss"])
    need = s["buffer_x"] * abs(entry - stop)
    have = abs(entry - liq)
    wrong_side = (liq >= entry) if side == "buy" else (liq <= entry)
    ratio = have / abs(entry - stop) if entry != stop else None
    if wrong_side or have < need:
        price = price or _num(dpos.get("mark_price")) or entry
        why = (f"liquidation price {liq:g} is only {ratio or 0:.2f}x the stop distance from the entry {entry:g} "
               f"(stop {stop:g}, needed {s['buffer_x']:g}x) - margin {dpos.get('margin')} USD")
        return _close_future(symbol, price, broker, why, "entry_too_close")
    with exit_manager._lock:
        fresh = rm.get_open_position(symbol)
        if fresh is None:
            return False
        ids = exit_manager._ids(fresh)
        ids["liq_guard"] = {"liquidation_price": liq, "entry_price": entry, "x_stop": round(ratio, 2) if ratio else None,
                            "checked_at": datetime.now(timezone.utc).isoformat()}
        rm.update_position(symbol, order_ids=ids)
    return False


def verify_after_fill(broker, symbol, cfg=None):
    """Called right after a live futures entry. Waits for Delta to price the
    liquidation, then applies the after-fill rule. Never raises; returns a
    short note for the entry log."""
    try:
        s = settings(cfg)
        for i in range(VERIFY_TRIES):
            pos = rm.get_open_position(symbol)
            if pos is None:
                return ""
            dpos = _open_on_delta(broker.get_positions()).get(symbol)
            if dpos and _num(dpos.get("liquidation_price")):
                if _check_new_future(pos, dpos, broker, s):
                    return " - CLOSED by the liquidation guard: liquidation too close (see the log)"
                return f" - liquidation {float(dpos['liquidation_price']):g}"
            time.sleep(VERIFY_WAIT)
        return " - liquidation price not reported yet: the 15 s watchdog checks it"
    except Exception as e:
        app_logger.log_error("liq_guard", f"{symbol}: after-fill check failed: {e}",
                             {"traceback": traceback.format_exc()})
        return " - liquidation check failed (the watchdog retries)"


# ---------------------------------------------------------------- paper futures
# A paper position has no exchange behind it, so its liquidation price is
# worked out with Delta's formula (trade_rules.liquidation_price) from its
# leverage and the product's maintenance margin, stored on the position
# (order_ids["liq_guard"]) and used like Delta's: the after-entry rule, the
# watchdog's close at close_at of the way, and - if the price still gets
# past it - the exit manager books the position LIQUIDATED at the bankruptcy
# price (the whole margin lost).
def paper_contracts(symbol, size):
    """Delta contracts of a paper size in coin units (margins scale with contracts)."""
    import contracts
    cv = _num(contracts.contract_value(symbol)) or 0.0
    return abs(float(size)) / cv if cv > 0 else 0


def paper_levels(symbol, side, entry, leverage, size):
    """{liquidation_price, bankruptcy_price, ...} of a paper position of
    `size` coin units (paper sizes are in the coin, not in contracts)."""
    mm, _ = limits(product_info(symbol), paper_contracts(symbol, size))
    lev = max(_num(leverage) or rm.get_leverage(), 1.0)
    return {"liquidation_price": liquidation_price(side, entry, lev, mm), "bankruptcy_price": bankruptcy_price(side, entry, lev),
            "entry_price": float(entry), "leverage": lev, "mm_pct": round(mm * 100, 4), "paper": True}


def paper_levels_of(pos):
    """The stored levels of an open paper position; worked out for one
    opened before the guard (not stored: the caller may hold the exit
    manager's lock - the watchdog stores them)."""
    lv = exit_manager._ids(pos).get("liq_guard")
    if isinstance(lv, dict) and _num(lv.get("liquidation_price")) is not None and _num(lv.get("bankruptcy_price")) is not None:
        return lv
    return paper_levels(pos["symbol"], pos["side"], float(pos["entry_price"]), pos.get("leverage"), pos["size"])


def _store_levels(symbol, lv):
    with exit_manager._lock:
        fresh = rm.get_open_position(symbol)
        if fresh is None:
            return
        ids = exit_manager._ids(fresh)
        ids["liq_guard"] = {**lv, "checked_at": datetime.now(timezone.utc).isoformat()}
        rm.update_position(symbol, order_ids=ids)


def after_paper_entry(symbol, cfg=None):
    """Right after a paper futures entry: the liquidation price on Delta's
    formula must be at least liq_buffer_x x the stop distance from the entry
    (else the position is closed at once, as live), and the levels are stored
    for the watchdog and the exit manager. Never raises; returns a note for
    the entry log."""
    try:
        pos = rm.get_open_position(symbol)
        if pos is None or not exit_manager._paper(pos):
            return ""
        s = settings(cfg)
        entry, side = float(pos["entry_price"]), pos["side"]
        lv = paper_levels(symbol, side, entry, pos.get("leverage"), pos["size"])
        liq = lv["liquidation_price"]
        stop = _num(pos.get("initial_stop_loss")) or float(pos["stop_loss"])
        dist = abs(entry - stop)
        ratio = abs(entry - liq) / dist if dist > 0 else None
        if ratio is not None and ratio < s["buffer_x"] - 1e-9:
            why = (f"liquidation price {liq:g} is only {ratio:.2f}x the stop distance from the entry {entry:g} "
                   f"(stop {stop:g}, needed {s['buffer_x']:g}x) at {lv['leverage']:g}x (paper)")
            if _close_future(symbol, entry, None, why, "entry_too_close"):
                return " - CLOSED by the liquidation guard: liquidation too close (see the log)"
        _store_levels(symbol, {**lv, "x_stop": round(ratio, 2) if ratio else None})
        return f" - liquidation {liq:g} (paper, {ratio:.1f}x the stop distance)" if ratio else f" - liquidation {liq:g} (paper)"
    except Exception as e:
        app_logger.log_error("liq_guard", f"{symbol}: paper liquidation check failed: {e}",
                             {"traceback": traceback.format_exc()})
        return " - liquidation check failed (the watchdog retries)"


def _watch_paper_future(pos, price, s):
    symbol, side = pos["symbol"], pos["side"]
    lv = exit_manager._ids(pos).get("liq_guard")
    if not (isinstance(lv, dict) and _num(lv.get("bankruptcy_price")) is not None):
        lv = paper_levels_of(pos)      # opened before the guard: recorded, the 75% rule applies from now
        _store_levels(symbol, lv)
    if price is None:
        return
    liq = float(lv["liquidation_price"])
    if past_level(side, price, liq):
        return   # liquidated: the exit manager books it at the bankruptcy price in this same pass
    if exit_manager._stop_hit(side, price, float(pos["stop_loss"])):
        return   # the exit manager books the stop at this price (a paper stop always fills)
    entry = float(pos["entry_price"])
    used = _used_share(side, entry, price, liq)
    if used is not None and used >= s["close_at"]:
        _close_future(symbol, price, None, f"price {price:g} has used {used * 100:.0f}% of the way from the entry "
                                           f"{entry:g} to the liquidation price {liq:g} (closes at "
                                           f"{s['close_at'] * 100:.0f}%, paper)", "near_liquidation")


# ---------------------------------------------------------------- paper options (estimate)
# Delta does not publish how it margins a sold option, so a paper sold leg's
# liquidation is estimated (trade_rules.option_liq_estimate): its margin is
# the spread's maximum loss (width less the net credit), so it would be
# liquidated when its premium has risen by that much. The whole trade is
# closed when the sold leg's mark has used close_at of that rise. A sold leg
# with no bought leg of the same type open is not estimated. The option
# backtests apply the same rule (setting liq_close_at).
def _paper_option_trades():
    """(kind, trade) of every open paper options trade: Daily Premium,
    Iron condor, Gold condor, Twin spreads, Ladder spreads. Trades placed in live mode are
    real Delta positions: the live watchdog reads those from Delta."""
    import trade_controls as tc
    out = []
    for kind in tc.KINDS:
        T = tc._table(kind)
        with db.begin() as conn:
            rows = conn.execute(select(T).where(T.c.status.in_(("open", "stop_hedge")))).all()
        out += [(kind, t) for t in rows if tc._live(kind, t) and tc._leg_mode(kind, t) != "live"
                and getattr(t, "mode", None) != "live"]
    return out


def option_pairs(kind, t):
    """[(sold leg, bought leg, width)] of a trade's open legs: each open sold
    leg with the nearest open bought leg of the same type."""
    import trade_controls as tc
    legs = tc._open_legs_now(kind, t)
    strikes = {l["leg"]: _num(l.get("strike")) for l in t.legs or []}
    out = []
    for sl in legs:
        if sl["action"] != "sell" or strikes.get(sl["leg"]) is None:
            continue
        typ = "call" if "call" in sl["leg"] else "put"
        longs = [l for l in legs if l["action"] == "buy" and typ in l["leg"] and strikes.get(l["leg"]) is not None]
        if longs:
            lg = min(longs, key=lambda l: abs(strikes[l["leg"]] - strikes[sl["leg"]]))
            out.append((sl, lg, abs(strikes[lg["leg"]] - strikes[sl["leg"]])))
    return out


def _close_options_trade(kind, t, why):
    """Closes a whole options trade (paper or live Daily Premium) as the
    liquidation guard. Returns the close result; raises if it failed."""
    import trade_controls as tc
    try:
        r = tc._close_all(kind, t.id, "liquidation guard") or {}
    finally:
        tc._tidy_leg_orders(kind, t.id)
    if not r.get("ok", True):
        raise RuntimeError(r.get("message") or "the close did not complete")
    tc._upsert(kind, t.id, triggered=f"liquidation guard: {why}"[:200])
    return r


def _watch_paper_option_trade(kind, t, s, marks):
    if t.expiry is not None:
        exp = t.expiry if t.expiry.tzinfo else t.expiry.replace(tzinfo=timezone.utc)
        if datetime.now(timezone.utc) >= exp:
            return   # expired: it settles by itself
    for sl, lg, width in option_pairs(kind, t):
        mark = _num(marks.get(sl["symbol"]))
        entry, long_entry = _num(sl.get("entry")), _num(lg.get("entry"))
        if mark is None or entry is None or long_entry is None:
            continue
        margin, est = option_liq_estimate(entry, long_entry, width)
        if margin <= 0 or mark < entry + s["close_at"] * margin:
            continue
        name = f"{kind} #{t.id} {t.underlying}"
        why = (f"sold {sl['leg'].replace('_', ' ')} {sl['symbol']} mark {mark:g} has used "
               f"{(mark - entry) / margin * 100:.0f}% of the way from its entry {entry:g} to the estimated "
               f"liquidation {est:g} (margin estimate {margin:g} = the {width:g} spread width less the credit; "
               f"closes at {s['close_at'] * 100:.0f}%, paper)")
        try:
            r = _close_options_trade(kind, t, why)
        except Exception as e:
            _report("close_failed", name, f"{name}: {why} - but closing FAILED: {e} (retried every pass).",
                    level="error", key=f"close-failed:{kind}:{t.id}")
            return
        _report("near_liquidation", name, f"{name} closed whole - {why}. {r.get('message', '')}")
        return


def _paper_pass(prices_for, s):
    futs = [p for p in rm.get_all_open_positions() if exit_manager._paper(p)]
    prices = prices_for([p["symbol"] for p in futs]) if futs else {}
    for pos in futs:
        try:
            _watch_paper_future(pos, prices.get(pos["symbol"]), s)
        except Exception as e:
            app_logger.log_error("liq_guard", f"{pos['symbol']}: paper watchdog failed: {e}",
                                 {"traceback": traceback.format_exc()})
    if not s["paper_options"]:
        return
    import trade_controls as tc
    marks = {}
    for kind, t in _paper_option_trades():
        try:
            if t.underlying not in marks:
                marks[t.underlying] = tc._marks(t.underlying)
            _watch_paper_option_trade(kind, t, s, marks[t.underlying])
        except Exception as e:
            app_logger.log_error("liq_guard", f"{kind} #{t.id}: paper option watchdog failed: {e}",
                                 {"traceback": traceback.format_exc()})


# ---------------------------------------------------------------- 4. watchdog
def _restore_stop(pos, dpos, broker):
    """Places the stop again if Delta reports it cancelled (it is cancelled
    with the position on a liquidation, or by hand). Runs under the exit
    manager's lock, so it never races a stop move. Returns (what, note) or None."""
    symbol, side = pos["symbol"], pos["side"]
    with exit_manager._lock:
        fresh = rm.get_open_position(symbol)
        if fresh is None:
            return None
        ids = exit_manager._ids(fresh)
        stop = ids.get("stop_loss")
        if not (ids.get("multi_target") and isinstance(stop, dict) and stop.get("id")):
            return None
        state = broker.get_order(stop["id"]) or {}
        st = state.get("state")
        unfilled = _num(state.get("unfilled_size"), 0)
        if not (st == "cancelled" or (st == "closed" and unfilled > 0)):
            return None
        # Read the position again: a target that filled a moment ago also
        # cancels the stop, and then there is nothing left to protect.
        dpos = _open_on_delta(broker.get_positions()).get(symbol)
        if dpos is None:
            return None
        size = int(abs(_num(dpos.get("size"), 0)))
        product_id = ids.get("product_id") or dpos.get("product_id")
        try:
            new_order = broker.replace_stop(product_id, None, size, side, float(fresh["stop_loss"]))
        except DeltaBrokerError as e:
            # replace_stop already closed what was left at market: book it at Delta's fill and commission.
            exit_manager._cancel_targets(broker, product_id, ids, int(fresh.get("targets_hit") or 0))
            fill, fee = delta_costs.order_fill(broker, getattr(e, "close_order", None))
            price = fill or _num(dpos.get("mark_price")) or float(fresh["stop_loss"])
            pnl = rm.close_position(symbol, price, "LIQ_GUARD", is_paper=False, exit_fee=fee)
            return ("closed", f"{symbol}: the stop-loss order was {st} on Delta and could not be placed again, so the "
                              f"position was closed at market (~{price:g}, P&L {pnl or 0:.2f} USD). {e}")
        ids["stop_loss"] = new_order
        rm.update_position(symbol, order_ids=ids)
        return ("restored", f"{symbol}: the stop-loss order was {st} on Delta - placed again at {float(fresh['stop_loss']):g} "
                            f"for {size} contract(s).")


def _watch_future(pos, dpos, price, broker, s):
    symbol, side = pos["symbol"], pos["side"]
    ids = exit_manager._ids(pos)
    entry = _num(dpos.get("entry_price")) or float(pos["entry_price"])
    price = price or _num(dpos.get("mark_price"))
    liq = _num(dpos.get("liquidation_price"))
    if liq and not ids.get("liq_guard"):
        if _check_new_future(pos, dpos, broker, s, price):
            return

    note = _restore_stop(pos, dpos, broker)
    if note:
        _report("stop_" + note[0], symbol, note[1], level="error" if note[0] == "closed" else "warning")
        if note[0] == "closed":
            return
    if not price:
        return
    pos = rm.get_open_position(symbol) or pos
    stop = float(pos["stop_loss"])
    initial = _num(pos.get("initial_stop_loss")) or stop
    dist = abs(float(pos["entry_price"]) - initial)
    past = (stop - price) if side == "buy" else (price - stop)
    if dist > 0 and past >= FAILED_STOP_X * dist:
        _close_future(symbol, price, broker, f"price {price:g} is {past / dist:.2f}x the stop distance past the stop "
                                             f"{stop:g} - the stop order did not fill", "stop_failed")
        return
    if liq:
        used = _used_share(side, entry, price, liq)
        if used is not None and used >= s["close_at"]:
            _close_future(symbol, price, broker, f"price {price:g} has used {used * 100:.0f}% of the way from the entry "
                                                 f"{entry:g} to the liquidation price {liq:g} (closes at "
                                                 f"{s['close_at'] * 100:.0f}%)", "near_liquidation")


def _live_short_options():
    from db import option_positions
    with db.begin() as conn:
        return conn.execute(select(option_positions).where(option_positions.c.status == "open",
                                                           option_positions.c.mode == "live",
                                                           option_positions.c.contracts > 0)).all()


def _trade_of(position_id):
    """(kind, trade) of the open live options trade holding this option
    position (Daily Premium and its overnight / 21:30 trend trades, Iron
    condor, Gold condor, Twin / Ladder spreads), or (None, None)."""
    import trade_controls as tc
    for kind in tc.KINDS:
        T = tc._table(kind)
        with db.begin() as conn:
            rows = conn.execute(select(T).where(T.c.status.in_(("open", "stop_hedge")), T.c.mode == "live")).all()
        for t in rows:
            if any(l.get("position_id") == position_id for l in (t.legs or [])):
                return kind, t
    return None, None


def _spread_width(t, short_leg):
    """Distance to the trade's long leg of the same option type (None if naked)."""
    kind = "call" if "call" in (short_leg.get("leg") or "") else "put"
    longs = [l for l in t.legs or [] if l["action"] == "buy" and kind in (l.get("leg") or "")]
    if not longs:
        return None
    return min(abs(float(l["strike"]) - float(short_leg["strike"])) for l in longs)


def _close_option(row, owner, why, kind):
    """Closes a short option: the whole trade holding it (owner = (trade kind,
    trade) from _trade_of), or only the short when no trade holds it."""
    symbol = row.product_symbol
    tkind, t = owner
    try:
        if t is not None:
            r = _close_options_trade(tkind, t, why)
            done = f"{'Daily Premium' if tkind == 'dp' else tkind.upper()} trade #{t.id} closed: {r.get('message')}"
            ok = True
        else:
            import options_trading as ot
            r = ot.place_order(symbol, "buy", int(row.contracts), slippage_pct=20, source=SOURCE,
                               note=f"Liquidation guard: {why}"[:200], mode="live", skip_confirmation=True,
                               position_id=row.id) or {}
            done = f"short bought back: {r.get('message')}"
            ok = bool((r.get("fill") or {}).get("contracts"))   # IOC: nothing filled is not an error
        if not ok:
            raise RuntimeError(r.get("message") or "the close did not fill")
    except Exception as e:
        _report("close_failed", symbol, f"{symbol}: {why} - but closing FAILED: {e}. Close it on Delta now "
                                        f"(the guard retries every pass).", level="error", key=f"close-failed:{symbol}")
        return
    _report(kind, symbol, f"{symbol}: {why}. {done}")


def _watch_option(row, dpos, s):
    if row.side != "short":
        return   # a bought option can't be liquidated: its premium is paid in full
    entry = _num(dpos.get("entry_price")) or float(row.entry_price)
    mark = _num(dpos.get("mark_price"))
    liq = _num(dpos.get("liquidation_price"))
    if not (mark and liq) or liq <= entry:
        return
    owner = _trade_of(row.id)
    t = owner[1]
    opened = row.opened_at if row.opened_at.tzinfo else row.opened_at.replace(tzinfo=timezone.utc)
    if (t is not None and row.id not in _option_checked
            and datetime.now(timezone.utc) - opened < timedelta(minutes=NEW_OPTION_MINUTES)):
        leg = next((l for l in t.legs or [] if l.get("position_id") == row.id), None)
        width = _spread_width(t, leg) if leg else None
        if width:
            need = entry + s["buffer_x"] * max(width - entry, 0)
            if liq < need:
                _close_option(row, owner, f"short leg liquidation price {liq:g} is under {need:g} (entry {entry:g} + "
                                      f"{s['buffer_x']:g}x the {width:g} spread width less the premium)", "entry_too_close")
                return
        _option_checked.add(row.id)
    used = _used_share("short", entry, mark, liq)
    if used is not None and used >= s["close_at"]:
        _close_option(row, owner, f"short leg mark {mark:g} has used {used * 100:.0f}% of the way from the entry {entry:g} "
                              f"to the liquidation price {liq:g} (closes at {s['close_at'] * 100:.0f}%)",
                      "near_liquidation")


def _alert_unknown(sym, dpos, s):
    entry, mark, liq = (_num(dpos.get(k)) for k in ("entry_price", "mark_price", "liquidation_price"))
    side = "buy" if _num(dpos.get("size"), 0) > 0 else "sell"
    used = _used_share(side, entry, mark, liq) if entry and mark and liq else None
    near = used is not None and used >= s["close_at"]
    key = f"unknown-near:{sym}" if near else f"unknown:{sym}"
    if time.time() - _alerts.get(key, 0) < ALERT_SECONDS:
        return
    _alerts[key] = time.time()
    text = (f"Position on Delta not opened by the bot: {sym} size {dpos.get('size')}, entry {entry}, mark {mark}, "
            f"liquidation {liq}" + (f" ({used * 100:.0f}% of the way there)" if used is not None else "")
            + ". The guard does not close positions it did not open.")
    if near:
        text = "NEAR LIQUIDATION. " + text
    _event("unmanaged", sym, text)
    app_logger.log_warning("liq_guard", text)
    _email(f"Liquidation guard: {sym} {'near liquidation' if near else 'not managed by the bot'}", text)


def monitor_pass(prices_for):
    """Registered in price_triggers.EXTRA_PASSES (api.py): paper positions
    (futures, and option trades if liq_paper_options), then live ones."""
    s = settings()
    try:
        _paper_pass(prices_for, s)
    except Exception as e:
        app_logger.log_error("liq_guard", f"Paper watchdog failed: {e}", {"traceback": traceback.format_exc()})
    _live_pass(prices_for, s)


def _margin_due():
    try:
        import delta_margin   # local: it is only needed here
        return delta_margin.live_due()
    except Exception:
        return False


def _refresh_margin(on_delta, live_futs):
    """Capital used: Delta's margin of the live positions, stored once a minute (delta_margin.py)."""
    try:
        import delta_margin
        delta_margin.refresh_live(on_delta, live_futs)
    except Exception as e:
        app_logger.log_warning("liq_guard", f"Could not store Delta's margin: {e}")


def _live_pass(prices_for, s):
    live_futs = [p for p in rm.get_all_open_positions() if not exit_manager._paper(p)]
    live_opts = _live_short_options()
    if not (live_futs or live_opts or rm.any_live() or _margin_due()):
        return
    broker = _broker()
    if broker is None:
        if live_futs or live_opts:
            app_logger.log_warning("liq_guard", "Live positions are open but no Delta credentials are saved - "
                                                "the liquidation guard can't watch them.")
        return
    if rm.day_start_equity("live") is None:
        try:
            usd_wallet(broker)   # stores today's live start equity soon after 00:00 UTC
        except Exception:
            pass
    try:
        on_delta = _open_on_delta(broker.get_positions())
    except DeltaBrokerError as e:
        if time.time() - _alerts.get("positions-error", 0) > ALERT_SECONDS:
            _alerts["positions-error"] = time.time()
            app_logger.log_warning("liq_guard", f"Could not read positions from Delta: {e}")
        return
    _refresh_margin(on_delta, live_futs)
    prices = prices_for([p["symbol"] for p in live_futs]) if live_futs else {}
    known = set()
    for pos in live_futs:
        known.add(pos["symbol"])
        dpos = on_delta.get(pos["symbol"])
        if dpos is None:
            continue   # not open on Delta: the exit manager books the fill
        try:
            _watch_future(pos, dpos, prices.get(pos["symbol"]), broker, s)
        except Exception as e:
            app_logger.log_error("liq_guard", f"{pos['symbol']}: watchdog failed: {e}",
                                 {"traceback": traceback.format_exc()})
    for row in live_opts:
        known.add(row.product_symbol)
        dpos = on_delta.get(row.product_symbol)
        if dpos is None:
            continue
        try:
            _watch_option(row, dpos, s)
        except Exception as e:
            app_logger.log_error("liq_guard", f"{row.product_symbol}: option watchdog failed: {e}",
                                 {"traceback": traceback.format_exc()})
    for sym, dpos in on_delta.items():
        if sym not in known:
            _alert_unknown(sym, dpos, s)


# ---------------------------------------------------------------- status
def status():
    """Settings, margin in use against the cap, and every live position's
    distance to liquidation (GET /trading/liquidation-guard)."""
    cfg = rm.get_config()
    s = settings(cfg)
    # "live" when real futures orders may be placed: the site-wide mode or a strategy is Live.
    mode = "live" if rm.any_live() else "paper"
    with _events_lock:
        recent = list(reversed(_events[-20:]))
    out = {"mode": mode, "settings": s, "allowance_pct": ALLOWANCE * 100, "failed_stop_x": FAILED_STOP_X,
           "positions": [], "paper_positions": [], "paper_options": [], "recent": recent}
    try:
        _paper_status(out, s)
    except Exception as e:
        out["paper_error"] = str(e)
    if mode != "live":
        equity = None
        try:
            equity = float(cfg.get("paper_starting_equity") or 0) + rm.total_paper_pnl()
        except Exception:
            pass
        used = paper_used_margin()
        out["margin"] = {"used": round(used, 2), "balance": round(equity, 2) if equity is not None else None,
                         "cap": round(s["max_margin_pct"] / 100 * equity, 2) if equity else None,
                         "used_pct": round(used / equity * 100, 1) if equity else None,
                         "note": "paper: open paper positions' margin against the paper equity"}
        return out
    broker = _broker()
    if broker is None:
        out["error"] = "No Delta credentials saved."
        return out
    try:
        w = usd_wallet(broker)
        cap = s["max_margin_pct"] / 100 * w["balance"]
        out["margin"] = {**{k: round(v, 4) for k, v in w.items()}, "cap": round(cap, 4),
                         "used_pct": round(w["used"] / w["balance"] * 100, 1) if w["balance"] > 0 else None}
        db_syms = {p["symbol"] for p in rm.get_all_open_positions() if not exit_manager._paper(p)}
        db_syms |= {r.product_symbol for r in _live_short_options()}
        for sym, p in _open_on_delta(broker.get_positions()).items():
            entry, mark, liq = (_num(p.get(k)) for k in ("entry_price", "mark_price", "liquidation_price"))
            side = "buy" if _num(p.get("size"), 0) > 0 else "sell"
            used = _used_share(side, entry, mark, liq) if entry and mark and liq else None
            out["positions"].append({"symbol": sym, "size": p.get("size"), "entry_price": entry, "mark_price": mark,
                                     "liquidation_price": liq, "margin": _num(p.get("margin")),
                                     "margin_mode": p.get("margin_mode"),
                                     "used_pct": round(used * 100, 1) if used is not None else None,
                                     "managed": sym in db_syms})
    except DeltaBrokerError as e:
        out["error"] = str(e)
    return out


def _paper_status(out, s):
    """Paper futures (Delta's formula) and paper option trades (the estimate)."""
    import price_triggers
    futs = [p for p in rm.get_all_open_positions() if exit_manager._paper(p)]
    prices = price_triggers.mark_prices([p["symbol"] for p in futs]) if futs else {}
    for p in futs:
        lv = paper_levels_of(p)
        mark = _num(prices.get(p["symbol"]))
        liq = float(lv["liquidation_price"])
        used = _used_share(p["side"], float(p["entry_price"]), mark, liq) if mark else None
        out["paper_positions"].append({
            "symbol": p["symbol"], "side": p["side"], "size": p["size"], "entry_price": p["entry_price"],
            "stop_loss": p["stop_loss"], "mark_price": mark, "leverage": lv.get("leverage"),
            "liquidation_price": round(liq, 8), "bankruptcy_price": round(float(lv["bankruptcy_price"]), 8),
            "margin": round(abs(float(p["size"])) * float(p["entry_price"]) / max(float(lv.get("leverage") or 1), 1), 4),
            "used_pct": round(used * 100, 1) if used is not None else None})
    if not s["paper_options"]:
        return
    import trade_controls as tc
    marks = {}
    for kind, t in _paper_option_trades():
        if t.underlying not in marks:
            try:
                marks[t.underlying] = tc._marks(t.underlying)
            except Exception:
                marks[t.underlying] = {}
        for sl, lg, width in option_pairs(kind, t):
            entry, long_entry = _num(sl.get("entry")), _num(lg.get("entry"))
            if entry is None or long_entry is None:
                continue
            margin, est = option_liq_estimate(entry, long_entry, width)
            mark = _num(marks[t.underlying].get(sl["symbol"]))
            out["paper_options"].append({
                "kind": kind, "trade_id": t.id, "underlying": t.underlying, "leg": sl["leg"], "symbol": sl["symbol"],
                "entry": entry, "mark": mark, "width": width, "margin_estimate": round(margin, 4),
                "liquidation_estimate": round(est, 4), "closes_at": round(entry + s["close_at"] * margin, 4),
                "used_pct": round((mark - entry) / margin * 100, 1) if mark is not None and margin > 0 else None})
