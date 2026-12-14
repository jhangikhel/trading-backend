"""
Iron condor management: adjustments suggested, applied on one-click confirm
===========================================================================
condor_trade_api opens a condor as 4 ordinary option positions and calls
register() here, which links them (option_condors). check() runs in the
options monitor loop (every few seconds) and SUGGESTS adjustments
(option_condor_events, status pending); nothing is traded until the user
applies one (apply()), which re-checks it against live prices first.

Rules (user choice), on the condor's live value - what it would cost to close
now: shorts bought back at the ask, longs sold at the bid:
  time_exit      2 hours before expiry -> close all (avoid settlement risk)
  stop_loss      loss if closed now >= 2x the credit collected -> close all
  take_profit    profit if closed now >= 50% of the credit collected -> close all
  close_tested   the underlying is beyond a short strike -> close that side's
                 spread (cut the loss), keep the other side
  roll_untested  the underlying has covered half the distance from the opening
                 price to a short strike (that side is "tested") -> close the
                 OTHER side's spread and re-open it closer: new short strike
                 as far below/above the price as the tested short is now, same
                 wing width; collects extra credit. Once per side.
Close-all rules come first, then close_tested, then roll_untested. A
suggestion that no longer applies is marked expired.
"""
import traceback
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

import app_logger
import db
import options_market as om
import options_trading as ot
import risk_manager as rm
from db import option_condor_events, option_condors, option_positions

TAKE_PROFIT_FRAC = 0.5
STOP_LOSS_MULT = 2.0
TIME_EXIT = timedelta(hours=2)
ROLL_TRIGGER = 0.5          # fraction of the open->short-strike distance already covered
ADJUST_SLIPPAGE_PCT = 10.0
SIDES = {"put": ("long_put", "short_put"), "call": ("short_call", "long_call")}
CLOSE_ALL = ("time_exit", "stop_loss", "take_profit")


def _underlying(symbol):
    u = symbol.upper().replace("USD", "")
    return om.check_underlying(u)


def register(underlying_symbol, lots, quote, fills):
    """Links the 4 just-filled legs as one condor. fills: [{leg, symbol,
    action, contracts, position_id, price}]. Returns the condor id."""
    u = _underlying(underlying_symbol)
    by_leg = {f["leg"]: f for f in fills}
    strikes = {l.get("leg") or l.get("name"): l.get("strike") for l in (quote.get("legs") or [])} if isinstance(
        quote.get("legs"), list) else {k: v.get("strike") for k, v in (quote.get("legs") or {}).items()}
    legs, credit = {}, 0.0
    for leg in ("long_put", "short_put", "short_call", "long_call"):
        f = by_leg[leg]
        strike = strikes.get(leg) or om.product(f["symbol"])["strike"]
        legs[leg] = {"symbol": f["symbol"], "strike": float(strike), "position_id": f["position_id"]}
        credit += f["price"] if f["action"] == "sell" else -f["price"]
    p = om.product(legs["short_call"]["symbol"])
    cv = float(p["contract_value"])
    spot = quote.get("spot") or om.spot(u)
    with db.begin() as conn:
        cid = conn.execute(option_condors.insert().values(
            mode=rm.get_mode(), underlying=u, watch_symbol=om.UNDERLYINGS[u], expiry=ot._expiry_dt(p), lots=int(lots),
            contract_value=cv, legs=legs, position_ids=[l["position_id"] for l in legs.values()],
            credit_per_coin=credit, credit_usd_total=credit * cv * int(lots), spot_at_open=float(spot),
            rolled={"put": 0, "call": 0}, status="open")).inserted_primary_key[0]
    text = (f"Iron condor #{cid} {u}: {lots} lot(s), credit {credit:g}/coin, zone "
            f"{legs['short_put']['strike']:g}-{legs['short_call']['strike']:g}")
    rm.log_decision(f"{u}USD", "CONDOR_REGISTERED", text, {"condor_id": cid})
    app_logger.log_info("condors", text)
    return cid


# ---------------------------------------------------------------- valuation
def _rows(ids):
    with db.begin() as conn:
        return {r.id: r for r in conn.execute(select(option_positions).where(option_positions.c.id.in_(ids)))}


def value(c, quotes=None):
    """Live view of one condor: open legs with bid/ask, cost to close now,
    P&L if closed now (USD, incl. realized legs and fees), credit collected."""
    quotes = quotes if quotes is not None else om.tickers(c.underlying)
    rows = _rows(c.position_ids or [])
    legs, cost, complete = {}, 0.0, True
    for name, leg in (c.legs or {}).items():
        r = rows.get(leg["position_id"])
        q = quotes.get(leg["symbol"]) or {}
        is_open = r is not None and r.status == "open" and r.contracts > 0
        legs[name] = {**leg, "open": is_open, "bid": q.get("bid"), "ask": q.get("ask"), "mark": q.get("mark"),
                      "contracts": r.contracts if r is not None else 0}
        if is_open:
            px = q.get("ask") if name.startswith("short") else q.get("bid")
            if px is None:
                complete = False
                continue
            cost += px if name.startswith("short") else -px
    scale = c.contract_value * c.lots
    realized = sum((r.realized_pnl or 0) - (r.fees or 0) for r in rows.values())
    unreal = 0.0
    for r in rows.values():
        if r.status != "open" or r.contracts <= 0:
            continue
        q = quotes.get(r.product_symbol) or {}
        px = q.get("bid") if r.side == "long" else q.get("ask")
        if px is None:
            complete = False
            continue
        unreal += (px - r.entry_price) * r.contracts * r.contract_value * (1 if r.side == "long" else -1)
    expiry = c.expiry if c.expiry.tzinfo else c.expiry.replace(tzinfo=timezone.utc)
    return {"legs": legs, "cost_to_close_per_coin": cost, "cost_to_close_usd": cost * scale,
            "pnl_if_closed_usd": realized + unreal, "credit_usd": c.credit_usd_total, "complete": complete,
            "hours_left": (expiry - datetime.now(timezone.utc)).total_seconds() / 3600,
            "open_legs": [n for n, l in legs.items() if l["open"]]}


# ---------------------------------------------------------------- rules
def _strikes(u, expiry_iso, kind):
    return sorted(p["strike"] for p in om.products() if p["underlying"] == u and p["expiry"] == expiry_iso
                  and p["option_type"] == kind)


def _symbol_at(u, expiry_iso, kind, strike):
    for p in om.products():
        if p["underlying"] == u and p["expiry"] == expiry_iso and p["option_type"] == kind and p["strike"] == strike:
            return p["symbol"]
    return None


def _roll_plan(c, side_to_roll, spot):
    """New spread for the untested side, as far from the price as the tested
    short strike is now, same wing width - or None if no better strike."""
    legs = c.legs
    p = om.product(legs["short_call"]["symbol"])
    expiry_iso = p["expiry"]
    if side_to_roll == "put":
        tested_gap = legs["short_call"]["strike"] - spot
        width = legs["short_put"]["strike"] - legs["long_put"]["strike"]
        cands = [k for k in _strikes(c.underlying, expiry_iso, "put") if k <= spot - tested_gap]
        if not cands:
            return None
        short = max(cands)
        if short <= legs["short_put"]["strike"]:
            return None                                   # not closer than now
        longs = [k for k in _strikes(c.underlying, expiry_iso, "put") if k <= short - width]
        if not longs:
            return None
        long_ = max(longs)
        kind, new = "put", {"short_put": short, "long_put": long_}
    else:
        tested_gap = spot - legs["short_put"]["strike"]
        width = legs["long_call"]["strike"] - legs["short_call"]["strike"]
        cands = [k for k in _strikes(c.underlying, expiry_iso, "call") if k >= spot + tested_gap]
        if not cands:
            return None
        short = min(cands)
        if short >= legs["short_call"]["strike"]:
            return None
        longs = [k for k in _strikes(c.underlying, expiry_iso, "call") if k >= short + width]
        if not longs:
            return None
        long_ = min(longs)
        kind, new = "call", {"short_call": short, "long_call": long_}
    out = {}
    for name, strike in new.items():
        sym = _symbol_at(c.underlying, expiry_iso, kind, strike)
        if sym is None:
            return None
        out[name] = {"symbol": sym, "strike": strike}
    return out


def evaluate(c, v, spot):
    """The adjustment the rules call for now: (action, side, reason, plan) or None."""
    credit = v["credit_usd"]
    pnl = v["pnl_if_closed_usd"]
    open_legs = v["open_legs"]
    if not open_legs:
        return None
    if v["hours_left"] <= TIME_EXIT.total_seconds() / 3600:
        return ("time_exit", None, f"{v['hours_left']:.1f} h to expiry - close all legs before settlement.",
                {"close": open_legs})
    if not v["complete"]:
        return None                                       # missing quotes: don't judge P&L
    if credit > 0 and pnl <= -STOP_LOSS_MULT * credit:
        return ("stop_loss", None, f"Loss if closed now ${-pnl:,.2f} >= {STOP_LOSS_MULT:g}x the credit "
                                   f"(${credit:,.2f}) - close all legs.", {"close": open_legs})
    if credit > 0 and pnl >= TAKE_PROFIT_FRAC * credit:
        return ("take_profit", None, f"Profit if closed now ${pnl:,.2f} >= {TAKE_PROFIT_FRAC:.0%} of the credit "
                                     f"(${credit:,.2f}) - take it.", {"close": open_legs})
    legs = c.legs
    put_open = all(n in open_legs for n in SIDES["put"])
    call_open = all(n in open_legs for n in SIDES["call"])
    if call_open and spot > legs["short_call"]["strike"]:
        return ("close_tested", "call", f"{c.underlying} {spot:g} is above the short call "
                                        f"{legs['short_call']['strike']:g} - close the call spread.",
                {"close": list(SIDES["call"])})
    if put_open and spot < legs["short_put"]["strike"]:
        return ("close_tested", "put", f"{c.underlying} {spot:g} is below the short put "
                                       f"{legs['short_put']['strike']:g} - close the put spread.",
                {"close": list(SIDES["put"])})
    rolled = c.rolled or {}
    if put_open and call_open:
        call_dist = legs["short_call"]["strike"] - c.spot_at_open
        put_dist = c.spot_at_open - legs["short_put"]["strike"]
        if call_dist > 0 and spot >= c.spot_at_open + ROLL_TRIGGER * call_dist and not rolled.get("put"):
            new = _roll_plan(c, "put", spot)
            if new:
                return ("roll_untested", "put",
                        f"{c.underlying} {spot:g} moved toward the short call {legs['short_call']['strike']:g} - "
                        f"roll the put spread up to {new['short_put']['strike']:g}/{new['long_put']['strike']:g} "
                        f"for extra credit.", {"close": list(SIDES["put"]), "open": new})
        if put_dist > 0 and spot <= c.spot_at_open - ROLL_TRIGGER * put_dist and not rolled.get("call"):
            new = _roll_plan(c, "call", spot)
            if new:
                return ("roll_untested", "call",
                        f"{c.underlying} {spot:g} moved toward the short put {legs['short_put']['strike']:g} - "
                        f"roll the call spread down to {new['short_call']['strike']:g}/{new['long_call']['strike']:g} "
                        f"for extra credit.", {"close": list(SIDES["call"]), "open": new})
    return None


def check(prices_for=None):
    """Monitor step: create / expire suggestions for every open condor."""
    with db.begin() as conn:
        condors = conn.execute(select(option_condors).where(option_condors.c.status == "open")).all()
    for c in condors:
        try:
            quotes = om.tickers(c.underlying)
            v = value(c, quotes)
            if not v["open_legs"]:
                with db.begin() as conn:
                    conn.execute(option_condors.update().where(option_condors.c.id == c.id).values(
                        status="closed", closed_at=db.now_utc(), note="All legs closed."))
                    conn.execute(option_condor_events.update().where(
                        option_condor_events.c.condor_id == c.id, option_condor_events.c.status == "pending")
                        .values(status="expired", result="Condor closed."))
                continue
            spot = (prices_for({c.watch_symbol}) if prices_for else {}).get(c.watch_symbol) or om.spot(c.underlying)
            want = evaluate(c, v, spot)
            created = None
            with db.begin() as conn:
                pending = conn.execute(select(option_condor_events).where(
                    option_condor_events.c.condor_id == c.id, option_condor_events.c.status == "pending")).all()
                for e in pending:
                    if not want or (e.action, e.side) != (want[0], want[1]):
                        conn.execute(option_condor_events.update().where(option_condor_events.c.id == e.id)
                                     .values(status="expired", result="No longer applies at the current price."))
                if want and not any((e.action, e.side) == (want[0], want[1]) for e in pending):
                    action, side, reason, plan = want
                    plan = {**plan, "pnl_if_closed_usd": round(v["pnl_if_closed_usd"], 2), "spot": spot,
                            "credit_usd": round(v["credit_usd"], 2)}
                    conn.execute(option_condor_events.insert().values(
                        condor_id=c.id, action=action, side=side, status="pending", reason=reason, plan=plan))
                    created = (action, reason)
            if created:     # logged outside the transaction (the log is its own write)
                rm.log_decision(f"{c.underlying}USD", "CONDOR_SUGGESTION", f"Condor #{c.id}: {created[1]}",
                                {"condor_id": c.id, "action": created[0]})
                app_logger.log_info("condors", f"Condor #{c.id} suggestion: {created[1]}")
        except Exception as e:
            app_logger.log_error("condors", f"Condor #{c.id} check failed: {e}", {"traceback": traceback.format_exc()})


# ---------------------------------------------------------------- actions
def _get(cid):
    with db.begin() as conn:
        c = conn.execute(select(option_condors).where(option_condors.c.id == cid)).first()
    if c is None:
        raise LookupError(f"Iron condor #{cid} not found")
    return c


def _close_legs(c, names, why):
    """Shorts are bought back first, then the longs sold (never naked)."""
    msgs = []
    for name in sorted(names, key=lambda n: 0 if n.startswith("short") else 1):
        leg = c.legs[name]
        r = _rows([leg["position_id"]]).get(leg["position_id"])
        if r is None or r.status != "open" or r.contracts <= 0:
            continue
        res = ot.close_position(leg["position_id"], "market", slippage_pct=ADJUST_SLIPPAGE_PCT, confirm=True)
        msgs.append(res["message"])
        r2 = _rows([leg["position_id"]]).get(leg["position_id"])
        if r2 is not None and r2.status == "open" and r2.contracts > 0:
            raise ot.OptionsError(f"{name} {leg['symbol']} did not fully close ({why}): {res['message']}")
    return msgs


def apply(cid, event_id, user=None):
    """Executes a pending suggestion after re-checking it at live prices."""
    c = _get(cid)
    if c.status != "open":
        raise ot.OptionsError(f"Condor #{cid} is {c.status}.")
    if c.mode != rm.get_mode():
        raise ot.OptionsError(f"Condor #{cid} is a {c.mode}-mode condor; switch to {c.mode} mode to adjust it.")
    with db.begin() as conn:
        e = conn.execute(select(option_condor_events).where(option_condor_events.c.id == event_id,
                                                            option_condor_events.c.condor_id == cid)).first()
    if e is None:
        raise LookupError(f"Suggestion #{event_id} not found")
    if e.status != "pending":
        raise ot.OptionsError(f"Suggestion #{event_id} is already {e.status}.")
    v = value(c)
    want = evaluate(c, v, om.spot(c.underlying))
    if not want or (want[0], want[1]) != (e.action, e.side):
        with db.begin() as conn:
            conn.execute(option_condor_events.update().where(option_condor_events.c.id == e.id).values(
                status="expired", result="No longer applies at the current price.", decided_at=db.now_utc()))
        raise ot.OptionsError("This adjustment no longer applies at the current price - nothing was traded.")
    plan = want[3]
    msgs, status, result = [], "applied", None
    try:
        msgs += _close_legs(c, plan["close"], e.action)
        if e.action == "roll_untested":
            new_legs = dict(c.legs)
            new_credit = 0.0
            ids = list(c.position_ids or [])
            for name in sorted(plan["open"], key=lambda n: 0 if n.startswith("long") else 1):   # protection first
                leg = plan["open"][name]
                action = "sell" if name.startswith("short") else "buy"
                res = ot.place_order(leg["symbol"], action, c.lots, "market", slippage_pct=ADJUST_SLIPPAGE_PCT,
                                     confirm=True, source="condor_adjust", note=f"condor #{cid} roll",
                                     mode=c.mode, skip_confirmation=True)
                if not res.get("fill") or res["fill"]["contracts"] < c.lots:
                    raise ot.OptionsError(f"Roll leg {name} {leg['symbol']} did not fully fill: {res['message']}")
                msgs.append(res["message"])
                new_legs[name] = {**leg, "position_id": res["position"]["id"]}
                ids.append(res["position"]["id"])
                new_credit += res["fill"]["price"] if action == "sell" else -res["fill"]["price"]
            # Credit collected = opening credit + each roll's new-spread credit; what it
            # cost to buy the old spread back is already in the legs' realized P&L.
            rolled = dict(c.rolled or {})
            rolled[e.side] = rolled.get(e.side, 0) + 1
            with db.begin() as conn:
                conn.execute(option_condors.update().where(option_condors.c.id == cid).values(
                    legs=new_legs, position_ids=ids, rolled=rolled,
                    credit_usd_total=c.credit_usd_total + new_credit * c.contract_value * c.lots))
    except Exception as ex:
        status, result = "failed", f"{ex}"
        app_logger.log_error("condors", f"Condor #{cid} {e.action} failed: {ex}",
                             {"done": msgs, "traceback": traceback.format_exc()})
    with db.begin() as conn:
        conn.execute(option_condor_events.update().where(option_condor_events.c.id == e.id).values(
            status=status, result=result or " | ".join(msgs), decided_at=db.now_utc(), decided_by=user))
    rm.log_decision(f"{c.underlying}USD", f"CONDOR_{e.action.upper()}",
                    f"Condor #{cid} {e.action}{'' if status == 'applied' else ' FAILED'}: {result or e.reason}",
                    {"condor_id": cid, "event_id": e.id, "orders": msgs})
    check()                                                # refresh status / next suggestion
    if status == "failed":
        raise ot.OptionsError(f"Adjustment failed part-way - check the legs: {result}. Done: {' | '.join(msgs) or 'nothing'}")
    return {"applied": True, "orders": msgs}


def dismiss(cid, event_id, user=None):
    with db.begin() as conn:
        done = conn.execute(option_condor_events.update().where(
            option_condor_events.c.id == event_id, option_condor_events.c.condor_id == cid,
            option_condor_events.c.status == "pending").values(
            status="dismissed", decided_at=db.now_utc(), decided_by=user, result="Dismissed by the user")).rowcount
    if not done:
        raise ot.OptionsError(f"Suggestion #{event_id} is not pending.")
    return {"dismissed": True}


def close_all(cid, user=None):
    c = _get(cid)
    if c.status != "open":
        raise ot.OptionsError(f"Condor #{cid} is {c.status}.")
    if c.mode != rm.get_mode():
        raise ot.OptionsError(f"Condor #{cid} is a {c.mode}-mode condor; switch to {c.mode} mode to close it.")
    msgs = _close_legs(c, list(c.legs), "manual close")
    rm.log_decision(f"{c.underlying}USD", "CONDOR_CLOSED", f"Condor #{cid} closed by {user or 'user'}",
                    {"condor_id": cid, "orders": msgs})
    check()
    return {"closed": True, "orders": msgs}


def view(c):
    v = value(c)
    with db.begin() as conn:
        events = conn.execute(select(option_condor_events).where(option_condor_events.c.condor_id == c.id)
                              .order_by(option_condor_events.c.id.desc()).limit(20)).all()
    return {
        "id": c.id, "mode": c.mode, "underlying": c.underlying, "expiry": db.iso(c.expiry), "lots": c.lots,
        "status": c.status, "spot_at_open": c.spot_at_open, "credit_usd": round(c.credit_usd_total, 2),
        "max_profit_usd": round(c.credit_usd_total, 2), "rolled": c.rolled,
        "profit_zone": [c.legs["short_put"]["strike"], c.legs["short_call"]["strike"]],
        "legs": v["legs"], "pnl_if_closed_usd": round(v["pnl_if_closed_usd"], 2),
        "cost_to_close_usd": round(v["cost_to_close_usd"], 2), "hours_left": round(v["hours_left"], 1),
        "spot": om.spot(c.underlying) if c.status == "open" else None,
        "rules": {"take_profit_pct_of_credit": TAKE_PROFIT_FRAC * 100, "stop_loss_x_credit": STOP_LOSS_MULT,
                  "time_exit_hours": TIME_EXIT.total_seconds() / 3600, "roll_trigger_pct": ROLL_TRIGGER * 100},
        "events": [{"id": e.id, "ts": db.iso(e.ts), "action": e.action, "side": e.side, "status": e.status,
                    "reason": e.reason, "plan": e.plan, "result": e.result} for e in events],
        "pending": [{"id": e.id, "action": e.action, "side": e.side, "reason": e.reason, "plan": e.plan}
                    for e in events if e.status == "pending"],
    }


def list_condors(include_closed=10):
    with db.begin() as conn:
        open_rows = conn.execute(select(option_condors).where(option_condors.c.status == "open")
                                 .order_by(option_condors.c.id.desc())).all()
        closed = conn.execute(select(option_condors).where(option_condors.c.status != "open")
                              .order_by(option_condors.c.id.desc()).limit(include_closed)).all()
    return {"open": [view(c) for c in open_rows], "closed": [view(c) for c in closed]}
