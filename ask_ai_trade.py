"""Ask AI page: "Take trade" on a coin's card - the AI's option trade and a futures trade in its direction.

Both follow the site's mode (Risk management: paper or live). A live trade needs confirm=true and the typed
phrase LIVE_PHRASE; it places real orders on Delta Exchange.

Option trade (the card's "Trade on this expiry" legs), kept in ai_trades:
  quote_option  the saved answer's legs priced now: credit, width, max profit / loss, the lots that risk the
                Risk management risk per trade (editable), a default coin-price stop on EVERY side the structure
                loses on (_default_stops: the AI's stop when it is past the sold strike, else the option rule
                of Daily premium), the default coin-price target (the AI's T1 when the structure gains on that
                side: every leg closes there), and what the trade makes or loses if the coin reached T1 / T2 / T3 or the stop NOW,
                worked out from each leg's Greeks (delta + gamma for the move; theta shown as $ per hour of
                waiting), held between the trade's max loss and max profit; a level past the target shows what
                closing at the target makes.
  open_option   paper: filled at Delta's touch (sell at the bid, buy at the ask) with Delta's option fee, in
                this table only - no option_positions row, so it never nets with Daily premium's legs on the
                same strike, and it is not in the paper equity (like the condor sections). Live: Delta orders
                through options_trading (longs first; the filled legs undone if one fails), refused while a leg's
                option is already held live.
  monitor_pass  every RULES_SECONDS: closes every leg when the coin price (options_market.spot) is at / beyond
                a stop or the target, and settles each leg at Delta's settlement value from SETTLE_DELAY_MIN
                after expiry.
  close_trade   by hand, at the stop or at the target: paper at the touch with fees; live by the opposite
                Delta orders.
  set_levels    Open trades' Edit levels: the stops and the target of an open trade, changed or removed (the
                app watches them; no order on Delta).

Futures trade: price_triggers.trade_now (source "ask_ai") with the AI's stop and T1 / T2 / T3 and the lots
chosen in the dialog; managed like every futures position (65% / 25% / 10% at the targets, the stop to the
entry after T1 and to T1 after T2). quote_futures shows what it makes at each target and loses at the stop.
"""
import math
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from sqlalchemy import select

import app_logger
import ask_ai as ai
import contracts
import db
import delta_costs
import delta_margin
import dp_stop
import liq_guard
import options_market as om
import options_trading as ot
import price_triggers as pt
import risk_manager as rm
import trade_controls as tc
import trading_scheduler as ts
import trail_rules
from db import ai_trades, option_positions
from trade_rules import (MIN_T1_R, TARGET_SPLITS, default_targets, enforce_min_reward, split_contracts,
                         validate_targets)

LAST_KEY = "ask_ai_last"          # ask_ai_api's saved answer
SOURCE = "ask_ai"
LIVE_PHRASE = "TRADE LIVE"
MIN_MINUTES_LEFT = 10             # no new option trade this close to expiry
RULES_SECONDS = 5                 # stop / expiry checks at most this often
OPEN_STATUSES = ("opening", "open", "closing")
STOP_SIDES = {"call_spread": ("above",), "put_spread": ("below",),
              "iron_condor": ("above", "below"), "iron_butterfly": ("above", "below")}
# The option rule's ATR multiple where it is not dp_stop.ATR_X (1). An iron butterfly sells both options at the price,
# so 1 x ATR past the strike is hit on ordinary moves. Backtest to 28 Dec 2026, 75 USD risk a trade, 1 x -> 3 x ATR (each
# the farther of it and the chain's stop): BTC + ETH 12 months 174 -> 1,157 USD, 6 months 400 -> 1,188, 15 days
# -55 -> -25; gold since 24 Jul -192 -> 332.
STOP_ATR_X = {"iron_butterfly": 3.0}

_open_lock = threading.Lock()
_pass_lock = threading.Lock()
_last_pass = {"at": 0.0, "warned": 0.0}
_plock_bar = {}                   # {trade id: 5-minute candle of the last profit-lock check}


class TradeError(Exception):
    pass


def _now():
    return datetime.now(timezone.utc)


def _num(v):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _aware(dt):
    if isinstance(dt, str):
        dt = datetime.fromisoformat(dt.replace("Z", "+00:00"))
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt


def _saved(coin):
    """(the saved Ask AI run, this coin's part of it) - the answer the card shows."""
    coin = (coin or "").upper()
    if coin not in ai.COINS:
        raise TradeError(f"coin must be one of {list(ai.COINS)}")
    snap, _ = tc._load_setting(LAST_KEY)
    c = ((snap or {}).get("coins") or {}).get(coin)
    if not c or c.get("stage") != "done" or not c.get("answer"):
        raise TradeError(f"There is no AI answer for {om.LABELS.get(coin, coin)} yet: ask the AI first.")
    return snap, c


def _equity(mode):
    equity, src = ts._current_equity(mode)
    if equity is None:
        raise TradeError(f"{ts.LIVE_EQUITY_MISSING.get(src, src)} - a live trade is never sized from the paper "
                         f"amount.")
    return float(equity)


def _margin_estimate(legs, lots, spot):
    """Capital used: the margin Delta would block for the legs at their prices (delta_margin, from Delta's rates:
    a bought leg its premium, a sold one the premium + the initial margin % of the coin price). None if not known."""
    try:
        v = delta_margin.legs_estimate(legs, lots, spot)
    except Exception:
        return None
    return None if v is None else round(v, 2)


def _money(v, nd=2):
    return None if v is None else round(v, nd)


# ---------------------------------------------------------------- option trade: pricing
def _leg_name(l):
    return f"{'short' if l['action'] == 'sell' else 'long'}_{l['type']}"


def _fresh_quotes(symbols):
    """{symbol: Delta's quote now} for these options: one request each, all at the same time (a 4-leg trade
    waits for the slowest leg, not for the 4 in a row). The first failed request raises, as om.quote."""
    syms = list(dict.fromkeys(symbols))
    if len(syms) <= 1:
        return {s: om.quote(s) for s in syms}
    with ThreadPoolExecutor(max_workers=min(4, len(syms))) as ex:
        return dict(zip(syms, ex.map(om.quote, syms)))


def _priced_legs(coin, ai_legs, fresh):
    """The AI's legs with Delta's quote now (fresh: one request per leg, as before an order; else the 5-s
    cached chain) and the price a market order fills at (sell at the bid, buy at the ask)."""
    book = _fresh_quotes(l.get("symbol") for l in ai_legs) if fresh else om.tickers(coin)
    legs, problems = [], []
    for l in ai_legs:
        sym = l.get("symbol")
        q = book.get(sym)
        if not q:
            problems.append(f"{sym} is no longer listed: ask the AI again.")
            continue
        sell = l["action"] == "sell"
        px = q.get("bid") if sell else q.get("ask")
        if not px:
            problems.append(f"No {'bid' if sell else 'offer'} on the {l['type']} {l['strike']:g} to "
                            f"{'sell' if sell else 'buy'} right now.")
        legs.append({"leg": _leg_name(l), "action": l["action"], "type": l["type"], "strike": float(l["strike"]),
                     "symbol": sym, "price": px,
                     **{k: q.get(k) for k in ("bid", "ask", "mark", "iv", "delta", "gamma", "theta", "vega")}})
    return legs, problems


def _width(legs):
    sold = {l["type"]: l["strike"] for l in legs if l["action"] == "sell"}
    bought = {l["type"]: l["strike"] for l in legs if l["action"] == "buy"}
    widths = [abs(sold[t] - bought[t]) for t in sold if t in bought]
    return max(widths) if widths else None


def _sign(l):
    return 1 if l["action"] == "sell" else -1


def _leg_move(l, ds, years):
    """(change of the leg's price per coin if the coin moved ds now, how): delta + gamma from Delta's Greeks;
    Black-Scholes on its IV when Delta gives no Greeks for it; None when neither is known."""
    d, g = _num(l.get("delta")), _num(l.get("gamma"))
    if d is not None and g is not None:
        return d * ds + 0.5 * g * ds * ds, "greeks"
    iv, mark, spot = _num(l.get("iv")), _num(l.get("mark")), l.get("_spot")
    if iv and mark is not None and spot:
        iv = iv / 100 if iv > 5 else iv
        call = l["type"] == "call"
        return dp_stop.bs(spot + ds, l["strike"], years, iv, call) - dp_stop.bs(spot, l["strike"], years, iv, call), "iv"
    return None, None


def _if_hit(legs, level, spot, years, cv, lots, open_fees, max_profit, max_loss, products, close):
    """P&L in USD if the coin reached `level` now: each leg at its mark moved by delta x move + gamma x move^2 / 2
    (Delta's Greeks), the whole held between -max_loss and +max_profit (what the strikes allow), less the entry
    fees. close=True (the stop: the trade is closed there) also pays half each leg's bid/ask spread and
    Delta's fee on the closing orders."""
    ds = level - spot
    gross, close_fees, how = 0.0, 0.0, set()
    for l in legs:
        mark = _num(l.get("mark"))
        if mark is None or l.get("price") is None:
            return None
        move, src = _leg_move({**l, "_spot": spot}, ds, years)
        if move is None:
            return None
        how.add(src)
        value = max(0.0, mark + move)
        if close:
            bid, ask = _num(l.get("bid")), _num(l.get("ask"))
            half = (ask - bid) / 2 if bid and ask and ask > bid else 0.0
            value = value + half if l["action"] == "sell" else max(0.0, value - half)
            close_fees += ot.estimate_fee(products[l["symbol"]], value, lots, level)
        gross += _sign(l) * (l["price"] - value) * cv * lots
    gross = max(-max_loss, min(max_profit, gross))   # what the strikes allow (before fees)
    return {"pnl": _money(gross - open_fees - close_fees), "close_fees": _money(close_fees, 4),
            "how": "greeks" if how == {"greeks"} else "iv" if "greeks" not in how else "greeks+iv"}


def _rule_stop(coin, legs, q, sold, credit, spot, x=dp_stop.ATR_X):
    """The option rule's stop on one losing side (q +1 above / -1 below), as Daily premium's default stop
    (dp_stop): the farther of the sold strike +/- x ATR(14, 1-hour candles) and the option chain's stop.
    What can't be read is left out; with neither, the break-even. None when the price is already past it."""
    bar = int(time.time()) // 300 * 300
    levels = []
    try:
        levels.append(dp_stop.atr_level(q, sold, tc._atr_at(coin, bar), x))
    except Exception as e:
        app_logger.log_warning("ask_ai", f"{coin}: ATR for the default stop not read ({e})")
    try:
        rows, marks, at = tc._chain_at(coin, om.product(legs[0]["symbol"]).get("expiry"), bar)
        levels.append(dp_stop.chain_level(rows, at or spot, q, sold, credit, lambda k: marks.get(k, (None, None))))
    except Exception as e:
        app_logger.log_warning("ask_ai", f"{coin}: option chain for the default stop not read ({e})")
    lvl = dp_stop.farther(q, levels)
    if lvl is None:
        lvl = sold + q * credit
    return round(lvl, 2) if q * (lvl - spot) > 0 else None


def _default_stops(structure, levels, spot, coin, legs, credit):
    """({"above": stop or None, "below": ...}, {side: "ai" / "rule"}, notes): one stop on every side the structure
    loses on. The AI's stop is a chart level for its direction, on one side only, and may lie before the sold
    strike, where the trade is still winning: it is used only when it is past the sold strike on a losing side;
    the option rule (_rule_stop) gives the others."""
    out, src, notes = {"above": None, "below": None}, {}, []
    sl = _num(levels.get("stop_loss"))
    ai_side = None if sl is None or sl == spot else "above" if sl > spot else "below"
    name = structure.replace("_", " ")
    for side in STOP_SIDES.get(structure, ()):
        q, kind = (1, "call") if side == "above" else (-1, "put")
        sold = next(l["strike"] for l in legs if l["action"] == "sell" and l["type"] == kind)
        if ai_side == side and q * (sl - sold) >= 0:
            out[side], src[side] = sl, "ai"
            continue
        out[side] = _rule_stop(coin, legs, q, sold, credit, spot, STOP_ATR_X.get(structure, dp_stop.ATR_X))
        if out[side] is None:
            notes.append(f"NO STOP {side} the price: it is already past the level the option rule gives. Set one, or "
                         f"the trade is held to expiry on that side.")
            continue
        src[side] = "rule"
        if ai_side == side:
            notes.append(f"The AI's stop {sl:.10g} is before the sold {kind} {sold:.10g}, where this {name} is still "
                         f"winning: the stop {side} is set past the strike, at {out[side]:.10g}.")
    if ai_side is not None and ai_side not in STOP_SIDES.get(structure, ()):
        notes.append(f"The AI's stop {sl:.10g} is {ai_side} the price, where this {name} does not lose: the stop is "
                     f"set on its losing side instead.")
    return out, src, notes


def _default_target(structure, levels, spot):
    """(tp_above, tp_below, note): the AI's T1 when the structure gains on that side of the price - every leg closes
    when the coin gets there. On a side it loses on there is none: closing there would book a loss as a target."""
    t1 = _num(levels.get("t1"))
    if t1 is None or not spot or t1 == spot:
        return None, None, "The AI gave no T1: no target, unless you set one."
    side = "above" if t1 > spot else "below"
    if side in STOP_SIDES.get(structure, ()):
        return None, None, (f"The AI's T1 {t1:.10g} is on a side this {structure.replace('_', ' ')} loses on: no target, "
                            f"unless you set one (it earns from time, to expiry).")
    return (t1, None, None) if side == "above" else (None, t1, None)


def _stop_arg(v, default, what="stop"):
    """A level sent by the dialog: None (not sent) = the default, "" = none, else the number."""
    if v is None:
        return default
    if isinstance(v, str):
        v = v.strip()
        if v == "":
            return None
    f = _num(v)
    if f is None or f <= 0:
        raise TradeError(f"A {what} must be a positive number (got {v!r}).")
    return f


def _level_problems(spot, sa, sb, ta, tb):
    """What is wrong with these coin-price levels against the price now (each on its side; a target nearer than the
    stop on the same side, or the stop would close the trade first)."""
    out = []
    for name, v, above in (("stop above", sa, True), ("stop below", sb, False),
                           ("target above", ta, True), ("target below", tb, False)):
        if v is not None and (v <= spot if above else v >= spot):
            out.append(f"The {name} ({v:.10g}) must be {'above' if above else 'below'} the price ({spot:.10g}).")
    if sa is not None and ta is not None and ta >= sa:
        out.append(f"The target above ({ta:.10g}) must be below the stop above ({sa:.10g}), or the stop closes the trade first.")
    if sb is not None and tb is not None and tb <= sb:
        out.append(f"The target below ({tb:.10g}) must be above the stop below ({sb:.10g}), or the stop closes the trade first.")
    return out


def _pick_mode(mode=None):
    """(mode of a new Ask AI trade, live allowed). Live is offered only while Manual trades is set to Live (the
    site-wide mode, Strategies page); paper always. None = the site's mode."""
    site = rm.get_mode()
    m = (mode or site).strip().lower()
    if m not in ("paper", "live"):
        raise TradeError("mode must be 'paper' or 'live'.")
    if m == "live" and site != "live":
        raise TradeError("Live trading is off: set Manual trades to Live on the Strategies page first.")
    return m, site == "live"


def quote_option(coin, lots=None, sl_above=None, sl_below=None, fresh=False, tp_above=None, tp_below=None, mode=None):
    """The option trade the card shows, priced now, for `lots` (default: the suggested lots) in `mode` (paper / live,
    default the site's). problems lists what stops it from being opened."""
    mode, live_allowed = _pick_mode(mode)
    snap, c = _saved(coin)
    coin = coin.upper()
    a, m = c["answer"], c.get("market") or {}
    tr = a.get("trade") or {}
    st = tr.get("structure")
    out = {"coin": coin, "kind": "option", "asked_at": snap.get("finished"), "timeframe": c.get("timeframe"),
           "structure": st, "mode": mode, "live_allowed": live_allowed, "problems": [], "notes": []}
    if st not in STOP_SIDES or not tr.get("legs"):
        out["problems"].append("The AI suggested no option trade on this expiry.")
        return out
    expiry = _aware(m["expiry"])
    out["expiry"] = expiry.isoformat()
    left = (expiry - _now()).total_seconds()
    if left < MIN_MINUTES_LEFT * 60:
        out["problems"].append(f"This expiry {'has ended' if left <= 0 else 'ends in under %d minutes' % MIN_MINUTES_LEFT}"
                               f": ask the AI again for the next one.")
        return out
    legs, probs = _priced_legs(coin, tr["legs"], fresh)
    out["problems"] += probs
    spot = om.spot(coin)
    out["spot"] = spot
    shape = ai._shape_problem(st, legs, spot) if len(legs) == len(tr["legs"]) else None
    if shape:
        out["problems"].append(shape)
    products = {l["symbol"]: om.product(l["symbol"]) for l in legs}
    for l in legs:
        l["cv"] = float(products[l["symbol"]]["contract_value"] or 0)
    cv = legs[0]["cv"] if legs else float(m.get("contract_value") or 0)
    if any(l["cv"] != cv for l in legs):
        out["problems"].append("The legs have different contract sizes.")
    out.update(legs=legs, contract_value=cv)
    if out["problems"] or not cv:
        if not cv:
            out["problems"].append("Unknown contract size.")
        return out
    credit = sum(_sign(l) * l["price"] for l in legs)
    width = _width(legs)
    out.update(credit=round(credit, 4), width=width)
    if credit <= 0:
        out["problems"].append("No net credit at the current bid/ask.")
        return out
    loss_per_lot = (width - credit) * cv
    cfg = rm.get_config()
    try:
        equity = _equity(mode)
    except TradeError as e:
        out["problems"].append(str(e))
        return out
    risk_pct = float(cfg["risk_per_trade_pct"])
    cap = int(cfg.get("max_option_contracts", 10))
    risk_usd = equity * risk_pct / 100
    suggested = int(risk_usd // loss_per_lot) if loss_per_lot > 0 else 1
    if suggested < 1:
        suggested = 1
        out["notes"].append(f"1 lot can lose ${loss_per_lot:.2f}, more than your {risk_pct:g}% risk per trade "
                            f"(${risk_usd:.2f}).")
    if suggested > cap:
        out["notes"].append(f"Suggested lots held to {cap}, Risk management's max option contracts (the "
                            f"{risk_pct:g}% risk per trade would allow {suggested}).")
        suggested = cap
    out.update(equity=round(equity, 2), risk_pct=risk_pct, risk_usd=round(risk_usd, 2), max_lots=cap,
               suggested_lots=suggested, credit_per_lot=round(credit * cv, 4), max_loss_per_lot=round(loss_per_lot, 4))
    n = suggested if lots in (None, "") else int(lots)
    if n < 1:
        out["problems"].append("Lots must be at least 1.")
        return out
    if n > cap:
        out["problems"].append(f"At most {cap} lots (Risk management's max option contracts).")
    out["lots"] = n
    mg = _margin_estimate(legs, n, spot)
    out.update(margin_usd=mg, margin_pct_of_equity=round(100 * mg / equity, 2) if mg is not None and equity else None)

    stops, out["sl_src"], notes = _default_stops(st, a.get("levels") or {}, spot, coin, legs, credit)
    d_above, d_below = stops["above"], stops["below"]
    out["default_sl_above"], out["default_sl_below"] = d_above, d_below
    out["notes"] += notes
    try:
        sa, sb = _stop_arg(sl_above, d_above), _stop_arg(sl_below, d_below)
    except TradeError as e:
        out["problems"].append(str(e))
        sa = sb = None
    t_above, t_below, t_note = _default_target(st, a.get("levels") or {}, spot)
    out["default_tp_above"], out["default_tp_below"] = t_above, t_below
    if t_note:
        out["notes"].append(t_note)
    try:
        ta, tb = _stop_arg(tp_above, t_above, "target"), _stop_arg(tp_below, t_below, "target")
    except TradeError as e:
        out["problems"].append(str(e))
        ta = tb = None
    out["problems"] += _level_problems(spot, sa, sb, ta, tb)
    out["sl_above"], out["sl_below"], out["tp_above"], out["tp_below"] = sa, sb, ta, tb

    open_fees = sum(ot.estimate_fee(products[l["symbol"]], l["price"], n, spot) for l in legs)
    max_profit = credit * cv * n
    max_loss = (width - credit) * cv * n
    years = left / (365 * 86400)
    out.update(open_fees=round(open_fees, 4), max_profit_usd=_money(max_profit - open_fees),
               max_loss_usd=_money(max_loss + open_fees),
               break_even_up=next((round(l["strike"] + credit, 2) for l in legs
                                   if l["action"] == "sell" and l["type"] == "call"), None),
               break_even_down=next((round(l["strike"] - credit, 2) for l in legs
                                     if l["action"] == "sell" and l["type"] == "put"), None))
    greeks = {}
    for g in ("delta", "gamma", "theta", "vega"):
        vals = [_num(l.get(g)) for l in legs]
        if all(v is not None for v in vals):
            greeks[g] = sum(-_sign(l) * v for l, v in zip(legs, vals)) * cv * n   # the position, in USD
    out["greeks"] = {"delta_usd_per_1": _money(greeks.get("delta"), 6), "gamma": _money(greeks.get("gamma"), 8),
                     "theta_usd_per_hour": _money(greeks["theta"] / 24, 4) if "theta" in greeks else None,
                     "theta_usd_per_day": _money(greeks.get("theta"), 4),
                     "vega_usd_per_iv_point": _money(greeks.get("vega"), 4)}
    lv = a.get("levels") or {}
    scen = []
    # the target closes every leg: its own P&L, and a level past it (in its direction) closes there first
    tgt = {}
    for side, lvl in (("above", ta), ("below", tb)):
        if lvl is not None:
            r = _if_hit(legs, lvl, spot, years, cv, n, open_fees, max_profit, max_loss, products, close=True)
            tgt[side] = {"price": lvl, **(r or {"pnl": None})}
    used = set()
    for k in ("t1", "t2", "t3"):
        lvl = _num(lv.get(k))
        if lvl is None:
            continue
        side = "above" if lvl > spot else "below"
        t = tgt.get(side)
        move = round(lvl - spot, 2)
        if t is not None and abs(lvl - t["price"]) <= 1e-9 * max(1.0, abs(lvl)):
            used.add(side)
            scen.append({"name": k.upper(), "price": lvl, "move": move,
                         **{x: t[x] for x in t if x != "price"}, "closes": True, "target": True})
        elif t is not None and (lvl > t["price"] if side == "above" else lvl < t["price"]):
            scen.append({"name": k.upper(), "price": lvl, "move": move,
                         **{x: t[x] for x in t if x != "price"}, "closes": True, "via_target": t["price"]})
        else:
            r = _if_hit(legs, lvl, spot, years, cv, n, open_fees, max_profit, max_loss, products, close=False)
            scen.append({"name": k.upper(), "price": lvl, "move": move, **(r or {"pnl": None}), "closes": False})
    for side, t in tgt.items():
        if side not in used:
            scen.append({"name": f"TP {side}", "move": round(t["price"] - spot, 2), **t, "closes": True,
                         "target": True})
    for side, t in tgt.items():
        if t.get("pnl") is not None and t["pnl"] < 0:
            out["notes"].append(f"Closing at the target {side} ({t['price']:g}) would LOSE {-t['pnl']:.2f} USD if the coin "
                                f"got there now: the move works against a sold strike, and only time decay pays for "
                                f"it. Move the target or remove it to hold for the decay.")
    for name, lvl in (("SL above", sa), ("SL below", sb)):
        if lvl is not None:
            r = _if_hit(legs, lvl, spot, years, cv, n, open_fees, max_profit, max_loss, products, close=True)
            scen.append({"name": name, "price": lvl, "move": round(lvl - spot, 2), **(r or {"pnl": None}),
                         "closes": True})
    out["scenarios"] = scen
    out["hours_left"] = round(left / 3600, 2)
    return out


# ---------------------------------------------------------------- option trade: open / close / settle
def _row_view(r):
    d = dict(r._mapping)
    for k in ("expiry", "opened_at", "closed_at"):
        d[k] = db.iso(d.get(k))
    d["perp"] = om.UNDERLYINGS.get(d["underlying"])
    d["contract_value"] = next((l.get("cv") for l in (d.get("legs") or []) if l.get("cv")), None)
    return d


def _get(tid):
    with db.begin() as conn:
        r = conn.execute(select(ai_trades).where(ai_trades.c.id == tid)).first()
    if r is None:
        raise TradeError(f"Ask AI trade #{tid} not found.")
    return r


def _update(tid, **kw):
    with db.begin() as conn:
        conn.execute(ai_trades.update().where(ai_trades.c.id == tid).values(**kw))


def _live_held(symbols):
    with db.begin() as conn:
        rows = conn.execute(select(option_positions.c.product_symbol).where(
            option_positions.c.mode == "live", option_positions.c.status == "open",
            option_positions.c.product_symbol.in_(list(symbols)))).all()
    return sorted({r.product_symbol for r in rows})


def _check_live(confirm, phrase):
    if not confirm or (phrase or "").strip().upper() != LIVE_PHRASE:
        raise TradeError(f"This is a LIVE trade: it places real orders on Delta Exchange. Tick the "
                         f"confirmation and type {LIVE_PHRASE} to go ahead.")


def _legs_text(legs):
    return ", ".join(f"{l['action']} {l['strike']:g}{'C' if l['type'] == 'call' else 'P'}" for l in legs)


def open_option(coin, lots, sl_above=None, sl_below=None, confirm=False, phrase=None, user=None, tp_above=None,
                tp_below=None, mode=None):
    """Opens the card's option trade now in `mode` (default the site's). Returns the trade row."""
    if not _open_lock.acquire(blocking=False):
        raise TradeError("Another Ask AI trade is being placed - wait a moment.")
    try:
        q = quote_option(coin, lots, sl_above, sl_below, fresh=True, tp_above=tp_above, tp_below=tp_below,
                         mode=mode)
        if q["problems"]:
            raise TradeError(" ".join(q["problems"]))
        coin, mode, n, cv = q["coin"], q["mode"], q["lots"], q["contract_value"]
        legs = sorted(q["legs"], key=lambda l: l["action"] != "buy")   # longs first: a short is never held uncovered
        if mode == "live":
            _check_live(confirm, phrase)
            held = _live_held(l["symbol"] for l in legs)
            if held:
                raise TradeError(f"Already held live: {', '.join(held)}. Delta nets one position per option, so "
                                 f"this trade would mix with it - close that first.")
        base = {k: q[k] for k in ("structure", "width", "spot")}
        with db.begin() as conn:
            tid = conn.execute(ai_trades.insert().values(
                underlying=coin, mode=mode, status="opening", expiry=_aware(q["expiry"]), lots=n,
                legs=[_leg_keep(l) for l in legs],
                sl_above=q["sl_above"], sl_below=q["sl_below"], tp_above=q["tp_above"], tp_below=q["tp_below"],
                asked_at=q.get("asked_at"),
                created_by=user, opened_at=db.now_utc(), **base)).inserted_primary_key[0]
        filled, failure = [], None
        if mode == "paper":
            products = {l["symbol"]: om.product(l["symbol"]) for l in legs}
            for l in legs:
                filled.append({**_leg_keep(l), "price": l["price"], "contracts": n,
                               "fee": ot.estimate_fee(products[l["symbol"]], l["price"], n, q["spot"])})
        else:
            for l in legs:
                try:
                    r = ot.place_order(l["symbol"], l["action"], n, source=SOURCE, mode="live",
                                       note=f"Ask AI #{tid} {coin} {l['leg']}", skip_confirmation=True,
                                       slippage_pct=10)
                except ot.OptionsError as e:
                    failure = f"{l['leg']} {l['symbol']}: {e}"
                    break
                f = r.get("fill") or {}
                got = int(f.get("contracts") or 0)
                if got:
                    filled.append({**_leg_keep(l), "price": f.get("price"), "contracts": got,
                                   "fee": f.get("fee") or 0.0})
                if got < n:
                    failure = f"{l['leg']} {l['symbol']}: {got} of {n} filled"
                    break
        if failure is not None:
            errs, uncovered = [], set()
            for l in reversed(filled):       # shorts first; a long stays while the short it covers is not closed
                if l["action"] == "buy" and l["type"] in uncovered:
                    errs.append(f"{l['symbol']}: kept, it covers the sold {l['type']}")
                    continue
                f, err = _live_close_leg(l, tid, "undo")
                if not err and int(f["contracts"]) < f["asked"]:
                    err = f"{l['symbol']}: {f['contracts']} of {f['asked']} closed"
                if err:
                    errs.append(err)
                    if l["action"] == "sell":
                        uncovered.add(l["type"])
            text = (f"Ask AI {coin} option trade not opened - {failure}. Undid {len(filled) - len(errs)} leg(s)."
                    + (f" COULD NOT UNDO: {'; '.join(errs)} - close these on the Options page." if errs else ""))
            _update(tid, status="failed", legs=filled, note=text, closed_at=db.now_utc())
            rm.log_decision(coin, "ASK_AI_FAILED", text, {"trade_id": tid}, strategy=SOURCE)
            (app_logger.log_error if errs else app_logger.log_warning)("ask_ai", text)
            raise TradeError(text)
        credit = sum(_sign(l) * l["price"] for l in filled)
        fees = sum(l["fee"] or 0.0 for l in filled)
        mg = _margin_estimate(filled, n, q["spot"])   # live: Delta's own figure replaces it within a minute
        _update(tid, status="open", legs=filled, credit=credit, fees_usd=fees,
                max_profit_usd=credit * cv * n - fees, max_loss_usd=(q["width"] - credit) * cv * n + fees,
                capital_usd=q.get("equity"), margin_usd=mg, margin_src="estimate" if mg is not None else None,
                margin_at=db.now_utc() if mg is not None else None,
                plock=trail_rules.enabled("ask_ai_options"))   # the optional profit lock, kept by the trade
        stops = (", ".join(x for x in (f"stop above {q['sl_above']:g}" if q["sl_above"] else "",
                                       f"stop below {q['sl_below']:g}" if q["sl_below"] else "") if x) or "no stop")
        stops += ", " + (", ".join(x for x in (f"target above {q['tp_above']:g}" if q["tp_above"] else "",
                                               f"target below {q['tp_below']:g}" if q["tp_below"] else "") if x)
                         or "no target")
        text = (f"{mode.upper()} Ask AI {coin} {q['structure'].replace('_', ' ')} x{n}: {_legs_text(filled)} "
                f"(expires {q['expiry']}) - credit {credit * cv * n:.2f} USD, fees {fees:.2f}, "
                f"max loss {(q['width'] - credit) * cv * n + fees:.2f} USD, {stops}")
        rm.log_decision(coin, "ASK_AI_OPENED", text, {"trade_id": tid, "quote": _brief(q)}, strategy=SOURCE)
        app_logger.log_info("ask_ai", text)
        return _row_view(_get(tid))
    finally:
        _open_lock.release()


def _leg_keep(l):
    return {k: l[k] for k in ("leg", "symbol", "strike", "type", "action", "cv")}


def _brief(q):
    return {k: q.get(k) for k in ("structure", "expiry", "spot", "credit", "width", "lots", "sl_above", "sl_below",
                                  "tp_above", "tp_below", "max_profit_usd", "max_loss_usd", "open_fees", "asked_at")}


GONE = "position left to close"   # the leg is no longer held (closed elsewhere): nothing to retry


def _live_close_leg(l, tid, why):
    """Closes this trade's contracts of a live leg still held with the opposite Delta order: (fill or None, error or
    None). The order can fill in part: the fill's contracts against its "asked".
    Only what is still held on that side is closed (another trade may have closed the netted position)."""
    n = int(l.get("contracts") or 0) - int((l.get("part") or {}).get("contracts") or 0)
    if n <= 0:
        return None, f"{l['symbol']}: no {GONE}"
    with db.begin() as conn:
        pos = conn.execute(select(option_positions).where(
            option_positions.c.mode == "live", option_positions.c.status == "open",
            option_positions.c.product_symbol == l["symbol"])).first()
    want = "short" if l["action"] == "sell" else "long"
    if pos is None or pos.side != want:
        return None, f"{l['symbol']}: no live {want} {GONE}"
    n = min(n, int(pos.contracts))
    back = "buy" if l["action"] == "sell" else "sell"
    try:
        r = ot.place_order(l["symbol"], back, n, source=SOURCE, mode="live", skip_confirmation=True,
                           note=f"Ask AI #{tid} {why} {l['leg']}", slippage_pct=20)
    except ot.OptionsError as e:
        return None, f"{l['symbol']}: {e}"
    f = r.get("fill")
    if not (f or {}).get("contracts"):
        return None, f"{l['symbol']}: {r.get('message')}"
    return {**f, "asked": n}, None


def _add_part(l, contracts, price, fee):
    """Contracts of a leg closed by an order that filled in part: kept on the leg (part) until the rest is closed."""
    p = l.get("part") or {"contracts": 0, "price": 0.0, "fee": 0.0}
    n = p["contracts"] + contracts
    l["part"] = {"contracts": n, "price": (p["price"] * p["contracts"] + price * contracts) / n, "fee": p["fee"] + fee}


def _book_exit(l, price, fee, **extra):
    """The rest of a leg closed at `price`: its exit is the average over the parts closed before."""
    p = l.pop("part", None)
    n = int(l.get("contracts") or 0)
    if p and n:
        k = min(p["contracts"], n)
        price, fee = (p["price"] * k + price * (n - k)) / n, fee + p["fee"]
    l.pop("closing", None)
    l.update(exit_price=price, exit_fee=fee, **extra)


def _pnl(legs):
    """(P&L after fees, fees) of legs that all have an exit price."""
    gross = sum(_sign(l) * (l["price"] - l["exit_price"]) * l["cv"] * int(l.get("contracts") or 0) for l in legs)
    fees = sum((l.get("fee") or 0.0) + (l.get("exit_fee") or 0.0) for l in legs)
    return gross - fees, fees


def _claim(tid):
    with db.begin() as conn:
        return conn.execute(ai_trades.update().where(ai_trades.c.id == tid, ai_trades.c.status == "open")
                            .values(status="closing")).rowcount == 1


def close_trade(tid, why="manual", spot=None):
    """Closes every leg still open now: paper at Delta's touch (buy back at the ask, sell at the bid) with its
    fee, live with the opposite Delta orders (shorts first). why: manual / stop_loss / take_profit /
    profit_lock (booked as take_profit).
    Live: a bought leg is sold only once the sold leg it covers is closed. A close that could not finish (an order
    not filled, or filled in part) leaves the trade open with "closing" on its legs, and monitor_pass goes on with
    it, wherever the price is by then."""
    if not _claim(tid):
        r = _get(tid)
        raise TradeError(f"Ask AI trade #{tid} is {r.status}, not open.")
    r = _get(tid)
    legs = [dict(l) for l in (r.legs or [])]
    errs, retry, uncovered = [], False, set()
    try:
        spot = spot or om.spot(r.underlying)
        quotes = (_fresh_quotes(l["symbol"] for l in legs if l.get("exit_price") is None)
                  if r.mode == "paper" else {})
        for l in sorted(legs, key=lambda l: l["action"] != "sell"):   # shorts first: a short is never left uncovered
            if l.get("exit_price") is not None:
                continue
            if r.mode == "paper":
                q = quotes[l["symbol"]]
                if l["action"] == "sell":
                    px = q.get("ask") or q.get("mark")
                    if px is None:
                        errs.append(f"{l['symbol']}: no offer to buy it back")
                        continue
                else:
                    px = q.get("bid") or 0.0          # no bid: worth nothing to sell
                l.update(exit_price=px, exit_fee=ot.estimate_fee(om.product(l["symbol"]), px, l["contracts"], spot))
            else:
                if l["action"] == "buy" and l["type"] in uncovered:
                    errs.append(f"{l['symbol']}: kept, it covers the sold {l['type']} not closed yet")
                    continue
                f, err = _live_close_leg(l, tid, why)
                if not err and int(f["contracts"]) < f["asked"]:
                    _add_part(l, int(f["contracts"]), f.get("price"), f.get("fee") or 0.0)
                    err = f"{l['symbol']}: {f['contracts']} of {f['asked']} closed"
                if err:
                    errs.append(err)
                    if GONE not in err:
                        retry = True
                        if l["action"] == "sell":
                            uncovered.add(l["type"])
                    continue
                _book_exit(l, f.get("price"), f.get("fee") or 0.0)
    except Exception as e:
        errs.append(f"{type(e).__name__}: {e}")
        retry = True
    if errs:
        for l in legs:
            l.pop("closing", None)
            if retry and l.get("exit_price") is None:
                l["closing"] = why
        text = f"Ask AI #{tid} {r.underlying}: could not close every leg - {'; '.join(errs)}"
        _update(tid, status="open", legs=legs, note=text)
        rm.log_decision(r.underlying, "ASK_AI_CLOSE_FAILED", text, {"trade_id": tid}, strategy=SOURCE)
        app_logger.log_warning("ask_ai", text)
        raise TradeError(text)
    pnl, fees = _pnl(legs)
    status = "take_profit" if why == "profit_lock" else why if why in ("stop_loss", "take_profit") else "closed"
    _update(tid, status=status, legs=legs, pnl_usd=pnl, fees_usd=fees, closed_at=db.now_utc())
    how = {"stop_loss": "at the stop", "take_profit": "at the target",
           "profit_lock": "by the profit lock"}.get(why, "by hand")
    text = (f"{r.mode.upper()} Ask AI #{tid} {r.underlying} {r.structure.replace('_', ' ')} closed {how} "
            f"(coin {spot:g}): P&L {pnl:+.2f} USD after {fees:.2f} fees")
    kind = {"stop_loss": "ASK_AI_STOP", "take_profit": "ASK_AI_TARGET",
            "profit_lock": "ASK_AI_PROFIT_LOCK"}.get(why, "ASK_AI_CLOSED")
    rm.log_decision(r.underlying, kind, text, {"trade_id": tid}, strategy=SOURCE)
    app_logger.log_info("ask_ai", text)
    return _row_view(_get(tid))


def _settle(r, now):
    """Each open leg at Delta's settlement value (options_trading._settlement); the trade closes when all have
    one. Delta itself settles live positions (options_trading.settle_expired books them)."""
    legs = [dict(l) for l in (r.legs or [])]
    for l in legs:
        if l.get("exit_price") is not None:
            continue
        got = ot._settlement(SimpleNamespace(expiry=r.expiry, product_symbol=l["symbol"], strike=l["strike"],
                                             option_type=l["type"], underlying=r.underlying), now)
        if got is None:
            return False                   # not published yet
        value, price, src = got
        _book_exit(l, value, 0.0, settled=src, settle_price=price)
    pnl, fees = _pnl(legs)
    with db.begin() as conn:
        done = conn.execute(ai_trades.update().where(ai_trades.c.id == r.id, ai_trades.c.status == "open").values(
            status="expired", legs=legs, pnl_usd=pnl, fees_usd=fees, closed_at=db.now_utc())).rowcount
    if done:
        text = (f"{r.mode.upper()} Ask AI #{r.id} {r.underlying} {r.structure.replace('_', ' ')} settled at expiry: "
                f"P&L {pnl:+.2f} USD after {fees:.2f} fees")
        rm.log_decision(r.underlying, "ASK_AI_EXPIRED", text, {"trade_id": r.id}, strategy=SOURCE)
        app_logger.log_info("ask_ai", text)
    return True


def monitor_pass(mark_prices=None):
    """Price-monitor pass (price_triggers.EXTRA_PASSES): the coin-price stops and target, then the expiry
    settlement."""
    if not _pass_lock.acquire(blocking=False):
        return
    try:
        if time.time() - _last_pass["at"] < RULES_SECONDS:
            return
        _last_pass["at"] = time.time()
        with db.begin() as conn:
            rows = conn.execute(select(ai_trades).where(ai_trades.c.status == "open")).all()
        if not rows:
            return
        now = db.now_utc()
        spots = {}
        for r in rows:
            try:
                exp = _aware(r.expiry)
                if now >= exp:
                    if now >= exp + timedelta(minutes=ot.SETTLE_DELAY_MIN):
                        _settle(r, now)
                    continue
                why = next((l["closing"] for l in r.legs or [] if l.get("closing")), None)
                if why:                    # a close that could not finish: gone on with, wherever the price is now
                    close_trade(r.id, why)
                    continue
                if r.sl_above is None and r.sl_below is None and r.tp_above is None and r.tp_below is None:
                    continue
                if r.underlying not in spots:
                    spots[r.underlying] = om.spot(r.underlying)
                s = spots[r.underlying]
                if (r.sl_above is not None and s >= r.sl_above) or (r.sl_below is not None and s <= r.sl_below):
                    close_trade(r.id, "stop_loss", spot=s)
                elif (r.tp_above is not None and s >= r.tp_above) or (r.tp_below is not None and s <= r.tp_below):
                    close_trade(r.id, "take_profit", spot=s)
                elif _profit_lock(r, now):
                    close_trade(r.id, "profit_lock", spot=s)
            except Exception as e:
                if time.time() - _last_pass["warned"] > 60:
                    _last_pass["warned"] = time.time()
                    app_logger.log_warning("ask_ai", f"Ask AI #{r.id}: stop / target / expiry check failed: {e}",
                                           {"traceback": traceback.format_exc()})
    finally:
        _pass_lock.release()


def _profit_lock(r, now):
    """The optional profit lock (trail_rules.py) of an option trade with a stop and a target: once per 5-minute
    candle, the profit if closed now at Delta's touch (shorts bought back at the ask, longs sold at the bid; fees
    of the open), as a share of the max profit; the best share is kept on the trade. True: close it now."""
    if not getattr(r, "plock", None) or (r.structure or "") == "futures":
        return False
    if (r.sl_above is None and r.sl_below is None) or (r.tp_above is None and r.tp_below is None):
        return False
    if not r.max_profit_usd or r.max_profit_usd <= 0:
        return False
    bar = int(now.timestamp()) // trail_rules.BAR_SEC
    if _plock_bar.get(r.id) == bar:
        return False
    q = om.tickers(r.underlying)
    gross = 0.0
    for l in r.legs or []:
        px = l.get("exit_price")
        if px is None:
            t = q.get(l["symbol"]) or {}
            px = (t.get("ask") or t.get("mark")) if l["action"] == "sell" else (t.get("bid") or 0.0)
            if px is None:
                return False              # no price: tried again on the next pass
        gross += _sign(l) * (l["price"] - px) * l["cv"] * int(l.get("contracts") or 0)
    profit = gross - sum(l.get("fee") or 0.0 for l in r.legs or [])
    _plock_bar[r.id] = bar
    best, close = trail_rules.lock_check(profit, r.max_profit_usd, r.plock_best)
    if best != r.plock_best:
        _update(r.id, plock_best=best)
    if close:
        text = (f"Ask AI #{r.id} {r.underlying}: "
                + trail_rules.lock_text(best, profit / r.max_profit_usd).replace("the credit", "the max profit"))
        rm.log_decision(r.underlying, "ASK_AI_PROFIT_LOCK", text, {"trade_id": r.id}, strategy=SOURCE)
    return close


LEVELS = ("sl_above", "sl_below", "tp_above", "tp_below")


def set_levels(tid, levels, user=None):
    """Open trades' Edit levels: the stops and the target of an open option trade. levels: {sl_above, sl_below,
    tp_above, tp_below}, each given one replaced (None / "" = removed), the others kept. Checked against the coin
    price now (options_market.spot, as the monitor): each on its side, a target nearer than the stop on the same
    side. The app watches them (monitor_pass): nothing is placed on Delta, paper or live. Returns the trade row."""
    unknown = set(levels) - set(LEVELS)
    if unknown:
        raise TradeError(f"Unknown level(s): {', '.join(sorted(unknown))}.")
    r = _get(tid)
    if r.status != "open":
        raise TradeError(f"Ask AI trade #{tid} is {r.status}, not open.")
    new = {k: getattr(r, k) for k in LEVELS}
    for k, v in levels.items():
        new[k] = _stop_arg("" if v is None else v, None, "stop" if k.startswith("sl") else "target")
    spot = om.spot(r.underlying)
    bad = _level_problems(spot, *(new[k] for k in LEVELS))
    if bad:
        raise TradeError(" ".join(bad))
    changed = {k: v for k, v in new.items() if v != getattr(r, k)}
    if not changed:
        raise TradeError("Nothing changed.")
    with db.begin() as conn:
        done = conn.execute(ai_trades.update().where(ai_trades.c.id == tid, ai_trades.c.status == "open")
                            .values(**changed)).rowcount
    if not done:
        raise TradeError(f"Ask AI trade #{tid} is no longer open.")
    name = {"sl_above": "stop above", "sl_below": "stop below", "tp_above": "target above", "tp_below": "target below"}
    fmt = lambda v: "none" if v is None else f"{v:.10g}"
    text = (f"{r.mode.upper()} Ask AI #{tid} {r.underlying}: levels changed by hand (coin {spot:.10g}) - "
            + ", ".join(f"{name[k]} {fmt(getattr(r, k))} -> {fmt(v)}" for k, v in changed.items()))
    rm.log_decision(r.underlying, "ASK_AI_LEVELS", text, {"trade_id": tid, "by": user}, strategy=SOURCE)
    app_logger.log_info("ask_ai", text)
    return _row_view(_get(tid))


def recover_interrupted():
    """A restart during a close leaves 'closing': back to 'open' so the monitor and the Close button retry."""
    with db.begin() as conn:
        conn.execute(ai_trades.update().where(ai_trades.c.status == "closing").values(status="open"))


def list_trades(status="open", limit=200):
    with db.begin() as conn:
        q = select(ai_trades)
        q = q.where(ai_trades.c.status.in_(OPEN_STATUSES)) if status == "open" else \
            q.where(ai_trades.c.status.notin_(OPEN_STATUSES)) if status == "closed" else q
        rows = conn.execute(q.order_by(ai_trades.c.id.desc()).limit(limit)).all()
    items = [_row_view(r) for r in rows]
    delta_margin.fill_trades(ai_trades, [d for d in items if d["status"] != "failed"])   # Capital used of earlier trades
    return items


# ---------------------------------------------------------------- futures trade
def _futures_plan(coin, c, price):
    """(side, stop, t1, t2, t3, problems): the AI's levels as trade_now uses them (T2 / T3 filled in when
    missing, T1 moved out to 1.5x the stop distance)."""
    lv = (c["answer"].get("levels") or {})
    d, sl = lv.get("direction"), _num(lv.get("stop_loss"))
    t1, t2, t3 = (_num(lv.get(k)) for k in ("t1", "t2", "t3"))
    if d not in ("up", "down"):
        return None, None, None, None, None, ["The AI gave no direction for a futures trade."]
    if sl is None or t1 is None:
        return None, None, None, None, None, ["The AI's stop-loss and T1 are both needed for a futures trade."]
    side = "buy" if d == "up" else "sell"
    err = pt.validate_levels(side, price, sl, t1)
    if err:
        return side, sl, t1, t2, t3, [f"The price ({price:g}) is already past the AI's levels: {err}"]
    d2, d3 = default_targets(side, price, t1)
    t2 = t2 or d2
    t3 = t3 or (d3 if t2 == d2 else t2 + (t2 - t1))
    err = validate_targets(side, price, t1, t2, t3)
    return side, sl, t1, t2, t3, ([err] if err else [])


def quote_futures(coin, lots=None, mode=None):
    """The futures trade in the AI's direction for `lots` contracts (default: the risk per trade), with what it
    makes at each target and loses at the stop (Delta's fee rates; funding left out). mode: paper / live, default
    the site's."""
    mode, live_allowed = _pick_mode(mode)
    snap, c = _saved(coin)
    coin = coin.upper()
    symbol = om.UNDERLYINGS[coin]
    out = {"coin": coin, "kind": "futures", "symbol": symbol, "asked_at": snap.get("finished"),
           "timeframe": c.get("timeframe"), "mode": mode, "live_allowed": live_allowed, "problems": [], "notes": []}
    price = pt.mark_price(symbol)
    side, sl, t1, t2, t3, probs = _futures_plan(coin, c, price)
    out.update(price=price, side=side, stop_loss=sl, ai_targets=[t1, t2, t3])
    out["problems"] += probs
    if probs:
        return out
    tp1, tp2, tp3, moved = enforce_min_reward(side, price, sl, t1, t2, t3)
    out["targets"] = [tp1, tp2, tp3]
    if moved:
        out["notes"].append(f"Targets moved out: T1 must be at least {MIN_T1_R:g}x the stop distance from the "
                            f"price ({abs(price - sl):g}).")
    cfg = rm.get_config()
    allowed, why = rm.can_open_new_position(symbol, mode)
    if not allowed:
        out["problems"].append(why)
    try:
        equity = _equity(mode)
    except TradeError as e:
        out["problems"].append(str(e))
        return out
    cv = float(contracts.contract_value(symbol))
    risk_pct = float(cfg["risk_per_trade_pct"])
    size, risk_usd = rm.compute_position_size(equity, risk_pct, price, sl)
    suggested = max(1, round(size / cv))
    n = suggested if lots in (None, "") else int(lots)
    if n < 1:
        out["problems"].append("Lots must be at least 1.")
        return out
    units = n * cv
    dist = abs(price - sl)
    out.update(equity=round(equity, 2), risk_pct=risk_pct, risk_usd=round(risk_usd, 2), contract_value=cv,
               suggested_lots=suggested, lots=n, units=units, risk_at_stop=_money(units * dist),
               risk_pct_of_equity=round(units * dist / equity * 100, 2) if equity else None,
               notional=_money(units * price))
    try:   # Capital used: Delta's isolated margin, the entry value / the leverage the liquidation guard picks
        lev = liq_guard.choose_leverage(symbol, price, sl, cfg)[0]
        out.update(leverage=lev, margin_usd=_money(units * price / lev),
                   margin_pct_of_equity=round(100 * units * price / lev / equity, 2) if equity else None)
    except Exception:
        out.update(leverage=None, margin_usd=None, margin_pct_of_equity=None)
    if units * dist > risk_usd * 1.0001 and n > suggested:
        out["notes"].append(f"{n} lots risk ${units * dist:.2f} at the stop, more than your {risk_pct:g}% risk "
                            f"per trade (${risk_usd:.2f}).")
    # The exits: paper splits the size exactly 65 / 25 / 10; live whole contracts (split_contracts).
    parts = [units * x for x in TARGET_SPLITS] if mode == "paper" else [k * cv for k in split_contracts(n)]
    dirn = 1 if side == "buy" else -1
    gain = lambda px, u: (px - price) * dirn * u
    fee = lambda u, px, reason=None: delta_costs.futures_fee(symbol, u, px, reason) if u > 0 else 0.0
    entry_fee = fee(units, price)
    a, b, rest = parts
    scen = [
        {"name": "SL", "price": sl, "how": "the whole position at the stop (before T1)",
         "pnl": gain(sl, units), "fees": entry_fee + fee(units, sl, "SL")},
        {"name": "T1", "price": tp1, "how": "65% at T1, the rest back at the entry (the stop moves there)",
         "pnl": gain(tp1, a), "fees": entry_fee + fee(a, tp1, "T1") + fee(b + rest, price, "SL")},
        {"name": "T2", "price": tp2, "how": "65% at T1, 25% at T2, the rest back at T1 (the stop moves there)",
         "pnl": gain(tp1, a) + gain(tp2, b) + gain(tp1, rest),
         "fees": entry_fee + fee(a, tp1, "T1") + fee(b, tp2, "T2") + fee(rest, tp1, "SL")},
        {"name": "T3", "price": tp3, "how": "65% at T1, 25% at T2, 10% at T3: every target",
         "pnl": gain(tp1, a) + gain(tp2, b) + gain(tp3, rest),
         "fees": entry_fee + fee(a, tp1, "T1") + fee(b, tp2, "T2") + fee(rest, tp3, "T3")},
    ]
    for s in scen:
        s["pnl"] = _money(s["pnl"] - s["fees"])
        s["fees"] = _money(s["fees"], 4)
        s["move"] = round(s["price"] - price, 2)
    out["parts_lots"] = [round(x / cv, 6) for x in parts]
    out["scenarios"] = scen
    out["max_profit_usd"] = scen[3]["pnl"]
    out["max_loss_usd"] = _money(-scen[0]["pnl"])
    return out


def open_futures(coin, lots, confirm=False, phrase=None, user=None, mode=None):
    """The futures trade now through price_triggers.trade_now. Returns {ok, status, message, trigger}."""
    if not _open_lock.acquire(blocking=False):
        raise TradeError("Another Ask AI trade is being placed - wait a moment.")
    try:
        q = quote_futures(coin, lots, mode)
        if q["problems"]:
            raise TradeError(" ".join(q["problems"]))
        if q["mode"] == "live":
            _check_live(confirm, phrase)
        t1, t2, t3 = q["ai_targets"]
        try:
            row = pt.trade_now(q["symbol"], q["side"], q["stop_loss"], t1, note=f"Ask AI {q['coin']} ({q['timeframe']})",
                               created_by=user, take_profit_2=t2, take_profit_3=t3, source=SOURCE,
                               size=q["units"], mode=q["mode"])
        except pt.TriggerError as e:
            raise TradeError(str(e))
        ok = row.get("status") == "triggered"
        return {"ok": ok, "status": row.get("status"), "message": row.get("result"), "trigger": row}
    finally:
        _open_lock.release()
