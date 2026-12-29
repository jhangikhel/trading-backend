"""
Live orders for the options strategies that trade paper or live (Strategy control)
==================================================================================
DP Overnight (daily_premium_overnight), DP 21:30 trend (daily_premium_trend21), Iron condor and Gold condor
(iron_condor_paper.CondorSection), Twin spreads (twin_spreads), Ladder spreads (ladder_spreads). Each keeps its
trades in its own table, as in paper; in live mode every leg is also a real order on Delta Exchange
(options_trading.place_order, mode "live", source = the strategy's name below), and the trade's P&L and fees are
those of its live positions.

  * Going live needs the phrase "SELL OPTIONS" (the strategies sell options) and a saved exchange API key
    (check_mode), as Daily premium.
  * Opening (open_legs): bought legs first, so a sold option is never held without its cover; every leg must
    fill in full (immediate-or-cancel limit orders, 10% past the touch); otherwise every leg that filled is
    closed again (20% past the touch) and the trade is "failed" - "COULD NOT UNDO" in its note when that
    failed too (close those on the Options page). Before any order: no leg may be an option that already has
    an open live position (any source: options_trading keeps one position per option and mode, so two
    trades on one option would net) and no leg may exceed the strategy's own Max contracts (max_lots);
    otherwise nothing is sent and the trade is "skipped".
  * One option, several trades (options_trading.SHARED_SOURCES: Twin and Ladder spreads): these two often pick the
    same strikes, so their trades may hold the same option when all hold it on the same side. Every trade has its
    own position row; Delta holds the total. The opposite side (one trade's sold option is the other's bought one)
    would cancel out on Delta, so that trade is still "skipped". Their entries run one at a time (_entry_lock). A
    sold option added to is margined so that the liquidation price of the total clears the guard for the widest
    spread holding it (_shared_leverage).
  * Leverage (set_leverage; every strategy above, and Daily premium before its own orders): Delta margins a sold
    option on its own, without the bought leg that covers it, and at Delta's default leverage its liquidation
    price is so near that the liquidation guard (liq_guard._watch_option) closes the trade right after the fill.
    So before any order each sold option's order leverage is set to one whose liquidation price clears the
    guard, and the margin of the whole trade at that leverage (a condor: both sold sides) must fit the balance
    available now; otherwise nothing is sent and the trade is "skipped". Leverage only changes the margin
    locked, never the contracts or the most the trade can lose.
  * Closing (close_legs): sold legs first; a bought leg is not sold while a sold leg it covers could not be
    bought back. Each leg is closed with up to three immediate-or-cancel orders (10%, 20%, 35% past the
    touch). A leg whose position was already closed (by hand on the Options page, the kill switch, the
    liquidation guard, Delta's settlement) counts as closed at that position's exit price.
  * Settlement: Delta settles expired options itself; options_trading.settle_expired closes their positions
    (status "expired", the settlement value) and the strategy books its trade from them (gone()).
  * P&L (totals): realized P&L less every fee of the trade's positions - the real fills, fees and settlement.
"""
import threading
from datetime import datetime, timezone

from sqlalchemy import select

import app_logger
import credential_store as cs
import db
import options_trading as ot
from db import ls_trades, option_positions, ts_trades

LIVE_PHRASE = "SELL OPTIONS"
SOURCES = {"overnight": "dp_overnight", "trend2130": "dp_trend2130", "iron_condor": "iron_condor",
           "gold_condor": "gold_condor", "twin_spreads": "twin_spreads", "ladder_spreads": "ladder_spreads"}
OPEN_SLIP, UNDO_SLIPS, CLOSE_SLIPS = 10, (20, 35), (10, 20, 35)
MODES = ("paper", "live")
LIQ_CUSHION = 1.1        # the liquidation distance aimed for, x what the guard asks (Delta's formula is estimated)
MARGIN_SPARE = 1.05      # the balance must cover the spread's margin x this (fees, a price moving before the fill)


_entry_lock = threading.RLock()    # one live entry at a time: strategies run in their own threads


class LiveSkip(Exception):
    """Nothing was sent: the trade can't be opened live now (the message says why)."""


class LiveError(Exception):
    """Orders went wrong. legs = the legs still held (filled and not undone), for the trade's record."""

    def __init__(self, msg, legs=None):
        super().__init__(msg)
        self.legs = legs or []


# ---------------------------------------------------------------- settings
def clean_mode(v):
    v = str(v or "").strip().lower()
    if v not in MODES:
        raise ValueError("Mode must be paper or live.")
    return v


def check_mode(cur, new, phrase):
    """Switching a strategy to live (mode live and on, when it was not both before) needs the phrase and a saved
    exchange API key: PermissionError / ValueError (the API's 403 / 400), as Daily premium."""
    going_live = new.get("mode") == "live" and new.get("enabled") and not (
        cur.get("mode") == "live" and cur.get("enabled"))
    if not going_live:
        return
    if (phrase or "").strip().upper() != LIVE_PHRASE:
        raise PermissionError(f"Live trading sells real options. Type '{LIVE_PHRASE}' to confirm.")
    if not cs.load_credentials():
        raise ValueError("No exchange API key saved - add it on the Exchange settings page first.")


def live_balance():
    """(available USD balance of the live account, None) or (None, reason)."""
    import daily_premium as dp
    eq, src = dp.account_equity("live")
    return (eq, None) if eq is not None else (None, f"the live balance could not be read ({src})")


def lots_cap(source=None):
    """Max contracts of one live option position for orders of `source` (options_trading.contracts_cap)."""
    return ot.contracts_cap(source)[0]


# ---------------------------------------------------------------- positions
def _open_rows(conn, symbol):
    return conn.execute(select(option_positions).where(
        option_positions.c.mode == "live", option_positions.c.status == "open",
        option_positions.c.product_symbol == symbol).order_by(option_positions.c.id)).all()


def _rows(ids):
    ids = [i for i in ids if i]
    if not ids:
        return {}
    with db.begin() as conn:
        return {r.id: r for r in conn.execute(select(option_positions).where(option_positions.c.id.in_(ids))).all()}


def conflict(legs, lots, source=None, ignore=()):
    """Why these legs can't be opened live now by `source` (nothing is sent then), or None. ignore: ids of
    positions that will be closed first (the spread a roll replaces)."""
    limit, where = ot.contracts_cap(source)
    if lots > limit:
        return f"{lots} contracts is more than the {limit} allowed per option position ({where})."
    with db.begin() as conn:
        for l in legs:
            why = ot.share_clash([r for r in _open_rows(conn, l["symbol"]) if r.id not in ignore],
                                 "long" if l["action"] == "buy" else "short", source)
            if why:
                return why
    return None


def roll_conflict(t, legs, lots, source):
    """conflict() of the spread that would replace the open trade t: asked before t is closed."""
    return conflict(legs, lots, source, ignore={l.get("position_id") for l in t.legs or []})


def totals(legs):
    """(P&L, fees) in USD of the live positions of these legs: realized P&L less every fee (entry, closes;
    Delta's settlement is in the realized P&L). A position still open counts at its entry price."""
    rows = _rows({l.get("position_id") for l in legs or []})
    fees = sum(r.fees or 0 for r in rows.values())
    return sum(r.realized_pnl or 0 for r in rows.values()) - fees, fees


def gone(legs):
    """{leg name: {"price", "expired"}} of these (open) legs whose live position is no longer open: closed
    outside the strategy or settled by Delta (options_trading.settle_expired)."""
    rows = _rows([l.get("position_id") for l in legs])
    out = {}
    for l in legs:
        r = rows.get(l.get("position_id"))
        if r is not None and r.status != "open":
            out[l["leg"]] = {"price": float(r.exit_price or 0), "expired": r.status == "expired"}
    return out


# ---------------------------------------------------------------- orders
def _own(l, source):
    """The order's position row: of a strategy that shares options, always the leg's own."""
    return {"position_id": l["position_id"]} if source in ot.SHARED_SOURCES and l.get("position_id") else {}


def _order(l, action, n, source, note, slips):
    """Up to len(slips) immediate-or-cancel orders until n contracts filled: (filled, average price, fees, error)."""
    got, cash, fees, err = 0, 0.0, 0.0, None
    for slip in slips:
        try:
            r = ot.place_order(l["symbol"], action, n - got, source=source, mode="live", note=note,
                               skip_confirmation=True, slippage_pct=slip, **_own(l, source))
        except Exception as e:
            err = str(e)
            break
        f = r.get("fill")
        if f and f.get("contracts"):
            got += int(f["contracts"])
            cash += float(f["price"]) * int(f["contracts"])
            fees += float(f.get("fee") or 0)
        if got >= n:
            return got, cash / got, fees, None
        err = r.get("message") or "nothing filled"
    return got, (cash / got if got else None), fees, err


def _rates(product, spot, lots):
    im = (float(product["initial_margin"]) + float(product.get("initial_margin_scaling_factor") or 0) * lots) / 100
    mm = (float(product["maintenance_margin"])
          + float(product.get("maintenance_margin_scaling_factor") or 0) * lots) / 100
    if not (spot > 0 and im > 0 and mm > 0):
        raise ValueError("Delta's margin rates or the coin price are missing")
    return im, mm


def leverage_for(product, spot, width, price, lots, buffer_x):
    """The highest whole order leverage at which the sold option's liquidation price clears the guard: at least
    entry + buffer_x x (width - entry), with LIQ_CUSHION. Isolated margin: Delta liquidates once the loss reaches
    the initial less the maintenance margin, so 1 / leverage = maintenance margin % + that distance / spot. Never
    above what the product allows for this many contracts. price: the lowest the order can fill at (the lower the
    entry, the farther the guard wants it). None: not even 1x is enough."""
    im, mm = _rates(product, spot, lots)
    need = mm + LIQ_CUSHION * buffer_x * max(width - price, 0) / spot
    lev = int(1 / max(need, im) + 1e-9)
    return lev if lev >= 1 else None


def _cover_width(legs, sold):
    """Distance from the sold leg to the bought leg covering it, or None."""
    kind = sold["leg"].split("_")[-1]
    widths = [abs(float(b["strike"]) - float(sold["strike"])) for b in legs
              if b["action"] == "buy" and b["leg"].split("_")[-1] == kind]
    return min(widths) if widths else None


def _holders(ids):
    """{position id: (leverage, spread width, entry)} of the sold options of open Twin / Ladder trades."""
    out = {}
    with db.begin() as conn:
        for T in (ts_trades, ls_trades):
            for legs in conn.execute(select(T.c.legs).where(
                    T.c.mode == "live", T.c.expiry > datetime.now(timezone.utc))).scalars():
                for l in legs or []:
                    if l.get("position_id") in ids and l["action"] == "sell" and l.get("leverage"):
                        w = _cover_width(legs, l)
                        if w is not None:
                            out[l["position_id"]] = (float(l["leverage"]), w, float(l["price"]))
    return out


def _shared_leverage(product, spot, width, price, lots, buffer_x, held, dpos):
    """leverage_for() of `lots` more contracts of a sold option other trades already hold (held: their open position
    rows; dpos: Delta's position in it, or None). Delta keeps one position: its liquidation distance is that of all
    the margin over all the contracts. So the new contracts carry enough margin for the total to clear the guard for
    the widest spread and the lowest entry holding it. Never above a leverage already used, so it is also enough if
    Delta applies the new leverage to the whole position."""
    old = sum(int(r.contracts) for r in held)
    total = old + lots
    im, mm = _rates(product, spot, total)
    known = _holders({r.id for r in held})
    if len(known) != len(held):
        raise LiveSkip(f"{held[0].product_symbol} is held by another trade whose leverage is not known.")
    margin = sum(int(r.contracts) / known[r.id][0] for r in held)             # x spot, in contracts
    entry, liq = (float((dpos or {}).get(k) or 0) for k in ("entry_price", "liquidation_price"))
    if dpos and abs(float(dpos.get("size") or 0)) == old and liq > entry > 0:   # what Delta really holds, when less
        margin = min(margin, old * ((liq - entry) / spot + _rates(product, spot, old)[1]))
    widest = max([width] + [w for _, w, _ in known.values()])
    lowest = min([price] + [e for _, _, e in known.values()])
    need = mm + LIQ_CUSHION * buffer_x * max(widest - lowest, 0) / spot
    frac = max((total * need - margin) / lots, im, 1 / min(v for v, _, _ in known.values()))
    lev = int(1 / frac + 1e-9)
    return lev if lev >= 1 else None


def set_leverage(legs, lots):
    """Sets each sold leg's order leverage on Delta (leverage_for) after checking that the trade's margin at it fits
    the available balance. legs: price = the bid (sold) / ask (bought) now. Returns {symbol: leverage}. LiveSkip
    when it can't be done - no order was sent."""
    import liq_guard
    import options_market as om
    try:
        broker, buffer_x, todo, margin = ot._broker(), liq_guard.settings()["buffer_x"], [], 0.0
        with db.begin() as conn:
            held = {l["symbol"]: _open_rows(conn, l["symbol"]) for l in legs if l["action"] == "sell"}
        on_delta = liq_guard._open_on_delta(broker.get_positions()) if any(held.values()) else {}
        for l in legs:
            product = broker.get_product(l["symbol"])
            size = float(product["contract_value"]) * lots
            if l["action"] == "buy":
                margin += float(l["price"]) * (1 + OPEN_SLIP / 100) * size
                continue
            width = _cover_width(legs, l)
            if width is None:
                raise LiveSkip(f"{l['symbol']} has no bought option covering it.")
            spot = float(om.quote(l["symbol"]).get("spot") or 0)
            low, rows = float(l["price"]) * (1 - OPEN_SLIP / 100), held[l["symbol"]]
            lev = (_shared_leverage(product, spot, width, low, lots, buffer_x, rows, on_delta.get(l["symbol"]))
                   if rows else leverage_for(product, spot, width, low, lots, buffer_x))
            if lev is None:
                raise LiveSkip(f"{l['symbol']}: no leverage keeps its liquidation price far enough away.")
            margin += (float(l["price"]) + spot / lev) * size
            todo.append((l["symbol"], product["id"], lev))
        free = liq_guard.usd_wallet(broker)["available"]
        if margin * MARGIN_SPARE > free:
            raise LiveSkip(f"the trade needs about {margin * MARGIN_SPARE:.2f} USD of margin (sold option at "
                           f"{', '.join(f'{v}x' for _, _, v in todo)}), more than the {free:.2f} USD available.")
        for sym, pid, lev in todo:
            got = (broker.set_leverage(pid, lev) or {}).get("leverage")
            if got is not None and float(got) != lev:
                raise LiveSkip(f"Delta set {sym}'s leverage to {got}x instead of {lev}x.")
    except LiveSkip:
        raise
    except Exception as e:
        raise LiveSkip(f"the sold option's leverage could not be set: {e}") from e
    return {sym: lev for sym, _, lev in todo}


def open_legs(legs, lots, source, note):
    """Opens every leg (bought ones first) with `lots` contracts. Returns the legs as filled: price = the
    average fill price, fee_usd, position_id, contracts. LiveSkip: nothing was sent; LiveError: a leg did not
    fill in full - the ones that did were closed again (the error's legs: those that could not be)."""
    with _entry_lock:
        return _open_legs(legs, lots, source, note)


def _open_legs(legs, lots, source, note):
    why = conflict(legs, lots, source)
    if why:
        raise LiveSkip(why)
    own = {"new_position": True} if source in ot.SHARED_SOURCES else {}
    levs = set_leverage(legs, lots)
    legs = [{**l, "leverage": levs[l["symbol"]]} if l["symbol"] in levs else l for l in legs]
    filled, failure = {}, None
    for i in sorted(range(len(legs)), key=lambda i: legs[i]["action"] != "buy"):
        l = legs[i]
        try:
            r = ot.place_order(l["symbol"], l["action"], lots, source=source, mode="live", note=note,
                               skip_confirmation=True, slippage_pct=OPEN_SLIP, **own)
        except Exception as e:
            failure = f"{l['leg']} {l['symbol']}: {e}"
            break
        f = r.get("fill") or {}
        got = int(f.get("contracts") or 0)
        if got:
            filled[i] = {**l, "contracts": got, "price": float(f["price"]), "fee_usd": float(f.get("fee") or 0),
                         "position_id": (r.get("position") or {}).get("id")}
        if got < lots:
            failure = f"{l['leg']} {l['symbol']}: {got} of {lots} filled"
            break
    if failure is None:
        return [filled[i] for i in range(len(legs))]
    left, bad = [], []
    for l in sorted(filled.values(), key=lambda l: l["action"] != "sell"):     # sold ones first
        n, _, _, err = _order(l, "buy" if l["action"] == "sell" else "sell", l["contracts"], source,
                              f"{note} (undo)", UNDO_SLIPS)
        if n < l["contracts"]:
            bad.append(f"{l['symbol']} ({l['contracts'] - n} of {l['contracts']}): {err}")
            left.append({**l, "contracts": l["contracts"] - n})
    text = (f"Not opened - {failure}. Undid {len(filled) - len(left)} leg(s)."
            + (f" COULD NOT UNDO: {'; '.join(bad)} - close these on the Options page." if bad else ""))
    (app_logger.log_error if bad else app_logger.log_warning)(source, text)
    raise LiveError(text, left)


def close_legs(legs, want, source, note):
    """Closes legs of a live trade. want = {leg name: contracts to close, None = all it holds}. Sold legs first;
    once a sold leg can't be closed in full, no bought leg is sold. Returns (done, error): done = {leg name:
    {"contracts", "price", "fee", "full", "gone"}} for every leg with something closed (gone: its position was
    already closed elsewhere - price = that position's exit price); error = what went wrong, or None."""
    rows = _rows([l.get("position_id") for l in legs if l["leg"] in want])
    done = {}
    for l in sorted((l for l in legs if l["leg"] in want), key=lambda l: l["action"] != "sell"):
        r = rows.get(l.get("position_id"))
        if r is None or r.status != "open" or r.contracts <= 0:
            done[l["leg"]] = {"contracts": want[l["leg"]] or l.get("contracts"), "full": True, "gone": True,
                              "price": float(r.exit_price or 0) if r is not None else 0.0, "fee": 0.0}
            continue
        n = min(int(want[l["leg"]] or r.contracts), int(r.contracts))
        got, price, fees, err = _order(l, "buy" if l["action"] == "sell" else "sell", n, source, note, CLOSE_SLIPS)
        if got:
            done[l["leg"]] = {"contracts": got, "price": price, "fee": fees, "full": got >= n, "gone": False}
        if got < n:
            msg = f"{l['symbol']}: {got} of {n} closed ({err})"
            if l["action"] == "sell":
                return done, msg + " - the bought legs are kept until it is."
            app_logger.log_error(source, f"Live close: {msg}")
            return done, msg
    return done, None


# ---------------------------------------------------------------- a strategy's live entry
def open_trade(T, tid, u, p, source, label):
    """Places the orders of the plan p for trade `tid` of table T (inserted with status "opening" - so a crash
    mid-way leaves a record, and the entry is not taken twice), then saves it: "open" with the legs as filled
    (credit, fees and max loss / profit from the real fills), or "skipped" (nothing sent) / "failed" with the
    reason in its note. (legs as filled, None) or (None, reason)."""
    with _entry_lock:           # held until the legs are saved: the next entry reads their leverage (_holders)
        return _open_trade(T, tid, u, p, source, label)


def _open_trade(T, tid, u, p, source, label):
    import daily_premium_bt as bt
    now = db.now_utc()
    with db.begin() as conn:
        note = conn.execute(select(T.c.note).where(T.c.id == tid)).scalar()
    lots = int(p["lots"])
    try:
        legs = open_legs(p["legs"], lots, source, label)
    except LiveSkip as e:
        why = f"Not opened (live) - {e}"
        with db.begin() as conn:
            conn.execute(T.update().where(T.c.id == tid).values(
                status="skipped", note=" ".join(x for x in (note, why) if x), closed_at=now))
        return None, why
    except LiveError as e:
        with db.begin() as conn:
            conn.execute(T.update().where(T.c.id == tid).values(
                status="failed", legs=e.legs or None, note=" ".join(x for x in (note, str(e)) if x), closed_at=now))
        return None, str(e)
    credit = sum(l["price"] if l["action"] == "sell" else -l["price"] for l in legs)
    fees = sum(l["fee_usd"] for l in legs)
    cv = bt.CONTRACT_VALUE[u]
    worse = (float(p.get("credit") or credit) - credit) * cv * lots + fees - float(p.get("entry_fees") or 0)
    values = {"status": "open", "legs": legs, "credit": credit, "fees_usd": fees}
    if p.get("max_loss_usd") is not None:
        values["max_loss_usd"] = float(p["max_loss_usd"]) + worse
    if p.get("max_profit_usd") is not None:
        values["max_profit_usd"] = float(p["max_profit_usd"]) - worse
    with db.begin() as conn:
        conn.execute(T.update().where(T.c.id == tid).values(**values))
    return legs, None


def entry_status(T, ids):
    """Trade now's result (entry_now.py) from the trades' rows: "done" when one opened, else "failed" (orders
    went wrong) or "skipped"."""
    ids = [i for i in ids or [] if i]
    if not ids:
        return "skipped"
    with db.begin() as conn:
        got = {r.status for r in conn.execute(select(T.c.status).where(T.c.id.in_(ids))).all()}
    return "done" if got - {"failed", "skipped"} else "failed" if "failed" in got else "skipped"
