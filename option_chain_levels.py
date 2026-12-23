"""
Option-chain levels for an open Daily Premium / Iron condor / Gold condor trade
================================================================================
Reads the option chain of the trade's own expiry (Delta public data, options_market) and suggests
stop-loss / target levels on the coin price - the same boxes as the trade's Levels (trade_controls):

  - expected move = (ATM call + ATM put mark) / 0.8: one standard deviation to expiry, as the Iron condor
    backtest measures it;
  - support = the strike below the price with the most put open interest (the put wall), resistance = the
    strike above it with the most call open interest (the call wall); only strikes within WALL_RANGE
    expected moves of the price count, far strikes say little about this expiry;
  - put/call ratio of the open interest, and max pain (the strike where option buyers get the least at expiry);
  - stop-loss on each side the trade can lose (a sold option still open on that side): just past the wall
    (BUFFER expected moves beyond it) or the trade's break-even on that side, whichever is nearer the price;
  - target only for a one-sided spread: just before the wall on the side the trade gains (a put spread gains
    on a rise, so its target is resistance less the buffer). Condors and butterflies win by the price staying
    in range, so they get stop-losses only.

Nothing is saved here: the page applies the levels with PUT /trade-controls/{kind}/{id}/rules, which keeps
the trade's trailing stop.
"""
from datetime import datetime, timezone

import options_market as om
import trade_controls as tc

EM_FACTOR = 0.8        # ATM straddle = 0.8 x one standard deviation move (as iron_condor_bt)
WALL_RANGE = 3.0       # walls: strikes within this many expected moves of the price
BUFFER = 0.1           # "just past / just before" a wall: this share of the expected move
TABLE_ROWS = 25        # strikes shown in the open-interest table, nearest the price


def _type(leg):
    """'call' / 'put' of a trade leg (name short_put, long_call...; symbol C-... / P-...)."""
    name = (leg.get("leg") or "").lower()
    if "put" in name or str(leg.get("symbol") or "").startswith("P-"):
        return "put"
    return "call"


def _px(q):
    """Mark of a chain quote, else the bid/ask mid, else None."""
    if not q:
        return None
    if q.get("mark") is not None:
        return q["mark"]
    b, a = q.get("bid"), q.get("ask")
    return (b + a) / 2 if b is not None and a is not None else None


def _oi(q):
    return float((q or {}).get("oi") or 0.0)


def max_pain(rows):
    """The strike where the calls and puts still open pay their holders the least at expiry (None: no OI)."""
    calls = [(r["strike"], _oi(r.get("call"))) for r in rows]
    puts = [(r["strike"], _oi(r.get("put"))) for r in rows]
    if not any(n for _, n in calls + puts):
        return None
    def paid(k):
        return sum(n * max(k - s, 0.0) for s, n in calls) + sum(n * max(s - k, 0.0) for s, n in puts)
    return min((r["strike"] for r in rows), key=paid)


def _fmt(v):
    return f"{v:,.2f}"


def analyse(rows, spot, legs, open_names, credit):
    """Levels and the chain figures behind them (pure: no exchange or database).

    rows: om.chain rows [{strike, call: {oi, mark, bid, ask, iv}, put: {...}}]; spot: coin price now;
    legs: the trade's legs [{leg, action, strike, symbol}]; open_names: names of the legs still open;
    credit: net premium per coin received at entry (break-evens)."""
    if not spot:
        raise tc.ControlError("No coin price right now - try again in a moment.")
    rows = sorted((r for r in rows if r.get("strike") is not None), key=lambda r: r["strike"])
    if not rows:
        raise tc.ControlError("The option chain of this expiry is empty.")

    atm = min(rows, key=lambda r: abs(r["strike"] - spot))
    c_atm, p_atm = _px(atm.get("call")), _px(atm.get("put"))
    em = (c_atm + p_atm) / EM_FACTOR if c_atm is not None and p_atm is not None else None
    ivs = [x for x in ((atm.get("call") or {}).get("iv"), (atm.get("put") or {}).get("iv")) if x]
    atm_iv = sum(ivs) / len(ivs) if ivs else None
    near = (lambda k: abs(k - spot) <= WALL_RANGE * em) if em else (lambda k: True)
    buf = BUFFER * em if em else 0.0

    above = [r for r in rows if r["strike"] > spot and near(r["strike"]) and _oi(r.get("call")) > 0]
    below = [r for r in rows if r["strike"] < spot and near(r["strike"]) and _oi(r.get("put")) > 0]
    call_wall = max(above, key=lambda r: _oi(r.get("call")))["strike"] if above else None
    put_wall = max(below, key=lambda r: _oi(r.get("put")))["strike"] if below else None
    call_oi = sum(_oi(r.get("call")) for r in rows)
    put_oi = sum(_oi(r.get("put")) for r in rows)

    # The sold strikes: break-evens from the entry credit; the sides the trade can still lose.
    sold = {_type(l): l["strike"] for l in legs if l.get("action") == "sell" and l.get("strike") is not None}
    sold_open = {_type(l) for l in legs if l.get("action") == "sell" and l.get("leg") in open_names}
    sides = {_type(l) for l in legs}
    cr = float(credit or 0.0)
    be_up = sold["call"] + cr if "call" in sold else None
    be_down = sold["put"] - cr if "put" in sold else None

    levels, why, missing = {}, [], []

    def stop(key, label, cands, nearest):
        """Set the stop-loss `key` at the candidate nearest the price; cands: [(level, text, short name)]."""
        if not cands:
            return False
        v, text, _ = nearest(cands, key=lambda c: c[0])
        levels[key] = round(v, 2)
        other = [c for c in cands if c[0] != v]
        why.append(f"{label} {_fmt(v)}: {text}"
                   + (f"; {other[0][2]} ({_fmt(other[0][0])}) is further from the price." if other else "."))
        return True

    if "call" in sold_open:
        cands = []
        if call_wall is not None:
            cands.append((call_wall + buf, f"just past the call wall at {_fmt(call_wall)}, the strike with the most "
                                           f"call open interest above the price", "past the call wall"))
        if be_up is not None and be_up > spot:
            cands.append((be_up, f"the trade's upper break-even (sold call {_fmt(sold['call'])} + credit {cr:g})",
                          "the upper break-even"))
        if not stop("sl_above", "Stop-loss above", cands, min):
            missing.append("Stop-loss above: no call open interest above the price and the price is already past "
                           "the upper break-even.")
    if "put" in sold_open:
        cands = []
        if put_wall is not None:
            cands.append((put_wall - buf, f"just past the put wall at {_fmt(put_wall)}, the strike with the most "
                                          f"put open interest below the price", "past the put wall"))
        if be_down is not None and be_down < spot:
            cands.append((be_down, f"the trade's lower break-even (sold put {_fmt(sold['put'])} - credit {cr:g})",
                          "the lower break-even"))
        if not stop("sl_below", "Stop-loss below", cands, max):
            missing.append("Stop-loss below: no put open interest below the price and the price is already past "
                           "the lower break-even.")
    if not sold_open:
        missing.append("No sold option is open any more: the trade can only gain, so it needs no stop-loss.")

    if sides == {"put"}:          # put credit spread: a rise helps, take the profit before resistance
        if call_wall is not None and call_wall - buf > spot:
            levels["tp_above"] = round(call_wall - buf, 2)
            why.append(f"Target above {_fmt(call_wall - buf)}: just before the call wall at {_fmt(call_wall)}, "
                       f"where a rise is most likely to stall.")
        else:
            missing.append("Target above: no call wall far enough above the price.")
    elif sides == {"call"}:       # call credit spread: a fall helps, take the profit before support
        if put_wall is not None and put_wall + buf < spot:
            levels["tp_below"] = round(put_wall + buf, 2)
            why.append(f"Target below {_fmt(put_wall + buf)}: just before the put wall at {_fmt(put_wall)}, "
                       f"where a fall is most likely to stall.")
        else:
            missing.append("Target below: no put wall far enough below the price.")
    else:
        missing.append("No target: a condor or butterfly wins by the price staying between its sold strikes, "
                       "so it only gets stop-losses.")

    trade_strikes = {l["strike"] for l in legs if l.get("strike") is not None}
    shown = sorted(sorted(rows, key=lambda r: abs(r["strike"] - spot))[:TABLE_ROWS], key=lambda r: r["strike"])
    table = [{"strike": r["strike"], "call_oi": _oi(r.get("call")), "put_oi": _oi(r.get("put")),
              "call_mark": _px(r.get("call")), "put_mark": _px(r.get("put")),
              "call_iv": (r.get("call") or {}).get("iv"), "put_iv": (r.get("put") or {}).get("iv"),
              "trade": r["strike"] in trade_strikes} for r in shown]

    return {
        "spot": spot, "atm_strike": atm["strike"], "atm_iv": atm_iv, "expected_move": em,
        "straddle": (c_atm + p_atm) if em else None, "buffer": buf,
        "call_wall": call_wall, "put_wall": put_wall, "max_pain": max_pain(rows),
        "call_oi": call_oi, "put_oi": put_oi, "pcr": put_oi / call_oi if call_oi else None,
        "break_even_up": be_up, "break_even_down": be_down, "credit": cr or None,
        "shape": "call spread" if sides == {"call"} else "put spread" if sides == {"put"} else "condor / butterfly",
        "levels": levels, "reasons": why, "missing": missing, "strikes": table,
    }


def _expiry_key(t):
    """The chain's expiry id (settlement time) of the trade's options."""
    for l in t.legs or []:
        if l.get("symbol"):
            try:
                return om.product(l["symbol"])["expiry"]
            except om.OptionsDataError:
                pass
    if t.expiry is not None:
        want = tc._utc(t.expiry)
        for e in om.expiries(t.underlying):
            if om._parse_time(e["expiry"]) == want:
                return e["expiry"]
    raise tc.ControlError(f"No live {t.underlying} options for the expiry of trade #{t.id} - it may have expired.")


def chain_levels(kind, tid):
    """The option-chain analysis and suggested coin-price levels of an open trade (nothing is saved)."""
    t = tc._trade(kind, tid)
    tc._require_live(kind, t)
    expiry = _expiry_key(t)
    ch = om.chain(t.underlying, expiry)
    open_names = {l["leg"] for l in tc._open_legs_now(kind, t)}
    out = analyse(ch["rows"], ch["spot"], t.legs or [], open_names, t.credit)
    r = tc._row(kind, tid)
    rules = (r.rules if r else None) or {}
    out.update(kind=kind, trade_id=tid, underlying=t.underlying, expiry=expiry, hours_left=ch["hours_left"],
               current={k: rules.get(k) for k in (*tc.LEVEL_KEYS, "trail_usd", "trail_dir")},
               at=datetime.now(timezone.utc).isoformat())
    return out
