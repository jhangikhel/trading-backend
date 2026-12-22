"""
Iron Condor section - evening iron condor / iron butterfly (PAPER ONLY)
=======================================================================
One trade per coin (BTC, ETH) a day, on Delta's daily option:
  * Entry at entry_hour_utc (default 16:00 UTC = 21:30 IST). An evening entry
    (13-17 UTC) takes the option that expires the next day at 12:00 UTC (17:30
    IST) and is held overnight; a daytime entry (0-10 UTC) takes the same day's.
  * Expected move (EM) from the at-the-money straddle: (call + put) / 0.8.
  * structure "ic" (iron condor): short call k x EM above the price, short put
    k x EM below; wings w x EM further out.
    structure "fly" (iron butterfly): both shorts at the at-the-money strike,
    wings w x EM out.
  * Adjustment "close" (the tested side): iron condor - when the price comes
    within trigger x EM of a short strike, that side's spread is bought back and
    the other side kept; butterfly - when the price moves trigger x EM away from
    the centre strike, the side it moved toward is bought back. Not in the last
    hour before expiry. "none" = never.
  * Take profit when the profit if closed now reaches tp x the credit; optional
    stop when the loss reaches sl x the credit. Checked once per 5-minute candle,
    as in the backtest (iron_condor_bt.py). Otherwise settled at expiry on the
    average price of the last 30 minutes.
  * Size: max loss at entry (widest wing - credit + fees) = risk_pct of the
    strategy capital (capital_pct of the paper account), never more than
    max_loss_usd.

Defaults = "study version B" of research/dp_condor_fly.py: 21:30 IST, ic, k 0.8,
w 1.0, close the tested side at 0.25 x EM, take profit 70%, no stop.

Trades are kept in ic_trades. Fills are the live bid/ask; no order is ever sent
to the exchange and the result is not part of the account P&L.
"""
import threading
import time
import traceback
from datetime import datetime, timedelta, timezone

from sqlalchemy import insert, select, update

import app_logger
import daily_premium_bt as bt
import db
import options_market as om
import risk_manager as rm
from db import ic_settings, ic_trades

COINS = ("BTC", "ETH")
EXPIRY_HOUR = 12
ENTRY_HOURS = tuple(range(0, 11)) + tuple(range(13, 18))   # UTC; 13-17 take the next day's option
WINDOW_MIN = 30
RETRY_MIN = 20           # keep trying this long when a quote is missing
SETTLE_DELAY_MIN = 6     # let the last 5-minute candle finish
LAST_HOUR = 3600         # no adjustment this close to expiry
CHECK_SECONDS = 15
DEFAULTS = {"enabled": False, "coins": ["BTC", "ETH"], "structure": "ic", "entry_hour_utc": 16,
            "k": 0.8, "w": 1.0, "adjust": "close", "trigger": 0.25, "tp": 0.7, "sl": None,
            "risk_pct": 10.0, "max_loss_usd": 400.0, "capital_pct": 20.0, "max_lots": 1000}
LIMITS = {"k": (0.2, 3.0), "w": (0.25, 4.0), "trigger": (0.0, 3.0), "tp": (0.1, 0.95), "sl": (0.25, 10.0),
          "risk_pct": (0.5, 50.0), "capital_pct": (1.0, 100.0), "max_lots": (1, 10000)}
DONE = ("expired", "take_profit", "stop_loss", "closed")
STRUCTURES = {"ic": "Iron condor", "fly": "Iron butterfly"}

_checked = {}            # {trade id: 5-minute candle of the last check}
_lock = threading.Lock()
_last = {"at": 0.0, "error": None, "checked_at": None}


class NotReady(Exception):
    """A price is missing right now - worth trying again in a few seconds."""


# ---------------------------------------------------------------- settings
def _load():
    with db.begin() as conn:
        row = conn.execute(select(ic_settings.c.settings).where(ic_settings.c.id == 1)).first()
    d = row.settings if row and isinstance(row.settings, dict) else {}
    return {k: d.get(k, v) for k, v in DEFAULTS.items()}, row is not None


def get_settings():
    return _load()[0]


def clean_settings(updates, base):
    """base + the valid updates; ValueError on a bad value. Shared with the backtest."""
    s = dict(base)
    for k, v in (updates or {}).items():
        if k not in DEFAULTS:
            continue
        if k in ("sl", "max_loss_usd") and v in (None, "", 0):
            s[k] = None
            continue
        if v is None:
            continue
        if k in LIMITS:
            lo, hi = LIMITS[k]
            v = float(v)
            if not lo <= v <= hi:
                raise ValueError(f"{k} must be between {lo:g} and {hi:g}.")
            v = int(v) if k == "max_lots" else v
        elif k == "max_loss_usd":
            v = float(v)
            if v < 10:
                raise ValueError("Max loss per trade must be at least $10 (or empty for no limit).")
        elif k == "entry_hour_utc":
            v = int(v)
            if v not in ENTRY_HOURS:
                raise ValueError("Entry time must be 05:30-15:30 IST (same-day option) or 18:30-22:30 IST (next day's).")
        elif k == "structure":
            if v not in STRUCTURES:
                raise ValueError("Structure must be ic (iron condor) or fly (iron butterfly).")
        elif k == "adjust":
            if v not in ("none", "close"):
                raise ValueError("Adjustment must be none or close.")
        elif k == "coins":
            v = [u for u in COINS if u in v]
            if not v:
                raise ValueError("Choose at least one of BTC, ETH.")
        elif k == "enabled":
            v = bool(v)
        s[k] = v
    return s


def save_settings(updates):
    cur, exists = _load()
    s = clean_settings(updates, cur)
    with db.begin() as conn:
        if exists:
            conn.execute(update(ic_settings).where(ic_settings.c.id == 1).values(settings=s, updated_at=db.now_utc()))
        else:
            conn.execute(insert(ic_settings).values(id=1, settings=s, updated_at=db.now_utc()))
    changed = {k: s[k] for k in s if s[k] != cur.get(k)}
    if changed:
        rm.log_decision("BTC/ETH", "IRON_CONDOR_SETTINGS", f"Iron condor settings changed: {changed}", changed,
                        strategy="iron_condor")
    return s


def reset_settings():
    """Back to the tested defaults; On/Off is kept."""
    return save_settings({**DEFAULTS, "enabled": get_settings()["enabled"]})


# ---------------------------------------------------------------- the rules
def expiry_for(entry):
    """The option an entry at this time trades: same day 12:00 UTC, or the next day's for an evening entry."""
    exp = entry.replace(hour=EXPIRY_HOUR, minute=0, second=0, microsecond=0)
    return exp if entry.hour < EXPIRY_HOUR else exp + timedelta(days=1)


def next_entry(s=None, now=None):
    s = s or get_settings()
    now = now or datetime.now(timezone.utc)
    t = now.replace(hour=int(s["entry_hour_utc"]), minute=0, second=0, microsecond=0)
    return t if now < t + timedelta(minutes=WINDOW_MIN) else t + timedelta(days=1)


def pick(u, s, spot, calls, puts):
    """({structure, em, atm, sides: [(typ, short, long)]}, None) from {strike: mark} of calls and puts, or (None, reason).
    typ is "call" / "put"; strikes are the first listed at or beyond each target, as in the backtest."""
    both = set(calls) & set(puts)
    atm = min(both, key=lambda k: abs(k - spot)) if both else None
    if atm is None or abs(atm - spot) > 0.02 * spot:
        return None, "No at-the-money options have a price."
    em = (calls[atm] + puts[atm]) / 0.8
    k, w = float(s["k"]), float(s["w"])
    sides = []
    for typ, dr, marks in (("call", 1, calls), ("put", -1, puts)):
        beyond = lambda x: min((q for q in marks if (q - x) * dr >= 0), key=lambda q: abs(q - x), default=None)
        short = atm if s["structure"] == "fly" else beyond(spot + dr * k * em)
        long = beyond(short + dr * max(bt.STEP[u], w * em)) if short is not None else None
        if short is None or long is None or long == short:
            return None, "The strikes for this distance are not listed."
        sides.append((typ, short, long))
    return {"structure": s["structure"], "em": em, "atm": atm, "sides": sides}, None


def tested_side(structure, legs, spot, em, trigger):
    """The side ("call" / "put") to close now, or None. legs: the trade's legs still open."""
    shorts = {l["leg"].split("_")[1]: l["strike"] for l in legs if l["action"] == "sell" and "exit_price" not in l}
    if len(shorts) < 2:
        return None
    if structure == "fly":
        c = shorts["call"]
        if abs(spot - c) < trigger * em:
            return None
        return "call" if spot > c else "put"
    if spot >= shorts["call"] - trigger * em:
        return "call"
    if spot <= shorts["put"] + trigger * em:
        return "put"
    return None


def pnl_now(t, marks, spot):
    """P&L per coin if every open leg were closed at these marks (after half the spread and fees, as in the test)."""
    u = t.underlying
    pnl = 0.0
    for l in t.legs:
        sell = l["action"] == "sell"
        pnl -= bt.fee(t.spot, l["price"])
        if "exit_price" in l:
            x, s = l["exit_price"], l.get("exit_spot") or spot
        else:
            m = marks[l["symbol"]]
            h = bt.half_spread(u, m)
            x, s = (m + h) if sell else max(m - h, 0.0), spot
        pnl += (l["price"] - x) if sell else (x - l["price"])
        pnl -= bt.fee(s, x)
    return pnl


# ---------------------------------------------------------------- the plan
def _capital(s):
    import daily_premium as dp
    eq = dp.account_equity("paper")[0] or 0
    return eq * float(s["capital_pct"]) / 100


def _lots_cap(s):
    return min(int(s["max_lots"]), int(rm.get_config().get("max_option_contracts", 10)))


def plan(u, now=None, s=None):
    """The next (or current) trade at live prices. Places nothing."""
    if u not in COINS:
        raise ValueError(f"Coin must be one of {', '.join(COINS)}.")
    s = s or get_settings()
    now = now or datetime.now(timezone.utc)
    entry = next_entry(s, now)
    exp = expiry_for(entry)
    p = {"underlying": u, "structure": s["structure"], "entry_time": entry.isoformat(),
         "trade_day": exp.strftime("%Y-%m-%d"), "expiry": exp.isoformat(), "estimate": now < entry,
         "problems": [], "legs": []}
    iso = next((e["expiry"] for e in om.expiries(u)
                if datetime.fromisoformat(e["expiry"].replace("Z", "+00:00")) == exp), None)
    if iso is None:
        p["problems"].append(f"The {exp:%d %b} {u} options are not listed yet.")
        return p
    ch = om.chain(u, iso)
    spot = ch["spot"] or om.spot(u)
    book = {t: {r["strike"]: r[t] for r in ch["rows"] if r[t] and r[t].get("mark")} for t in ("call", "put")}
    got, why = pick(u, s, spot, *({k: q["mark"] for k, q in book[t].items()} for t in ("call", "put")))
    p["spot"] = spot
    if got is None:
        p["problems"].append(why)
        return p
    p.update(expected_move=got["em"], atm=got["atm"])
    legs, credit, fee1, width = [], 0.0, 0.0, 0.0
    for typ, k1, k2 in got["sides"]:
        bid, ask = book[typ][k1].get("bid"), book[typ][k2].get("ask")
        if not bid or not ask:
            raise NotReady("No live bid/ask for one of the strikes.")
        credit += bid - ask
        fee1 += bt.fee(spot, bid) + bt.fee(spot, ask)
        width = max(width, abs(k2 - k1))
        legs += [{"leg": f"long_{typ}", "symbol": book[typ][k2]["symbol"], "strike": k2, "action": "buy", "price": ask},
                 {"leg": f"short_{typ}", "symbol": book[typ][k1]["symbol"], "strike": k1, "action": "sell", "price": bid}]
    cv = bt.CONTRACT_VALUE[u]
    if credit <= 0 or width <= credit - fee1:
        p["problems"].append("No usable credit at live prices.")
        return p
    loss1 = (width - credit + fee1) * cv
    budget = _capital(s) * float(s["risk_pct"]) / 100
    if s["max_loss_usd"]:
        budget = min(budget, float(s["max_loss_usd"]))
    lots = max(0, min(_lots_cap(s), int(budget / loss1)))
    if lots < 1:
        p["problems"].append("The capital is too small for one contract.")
    for l in legs:
        l["contracts"] = lots
    p.update(lots=lots, credit=credit, width=width, entry_fees=fee1 * cv * lots, max_loss_usd=loss1 * lots,
             max_profit_usd=(credit - fee1) * cv * lots, take_profit_usd=float(s["tp"]) * credit * cv * lots,
             stop_loss_usd=float(s["sl"]) * credit * cv * lots if s["sl"] else None,
             adjust_at=_adjust_levels(s, legs, got["em"]), legs=legs)
    return p


def _adjust_levels(s, legs, em):
    """{side: price at which that side is closed} for the adjustment, or None."""
    if s["adjust"] != "close":
        return None
    sh = {l["leg"].split("_")[1]: l["strike"] for l in legs if l["action"] == "sell"}
    trig = float(s["trigger"]) * em
    if s["structure"] == "fly":
        return {"call": sh["call"] + trig, "put": sh["put"] - trig}
    return {"call": sh["call"] - trig, "put": sh["put"] + trig}


# ---------------------------------------------------------------- entry
def _insert(u, day, status, p, s, note=None):
    with db.begin() as conn:
        r = conn.execute(insert(ic_trades).values(
            underlying=u, trade_day=day, entry_hour=int(s["entry_hour_utc"]), structure=s["structure"], mode="paper",
            status=status, expiry=datetime.fromisoformat(p["expiry"]) if p.get("expiry") else None,
            lots=p.get("lots"), spot=p.get("spot"), expected_move=p.get("expected_move"),
            legs=p.get("legs") or None, credit=p.get("credit"), max_loss_usd=p.get("max_loss_usd"),
            max_profit_usd=p.get("max_profit_usd"), fees_usd=p.get("entry_fees"), adjustments=0, note=note,
            opened_at=db.now_utc(), closed_at=None if status == "open" else db.now_utc()))
        return r.inserted_primary_key[0]


def _enter(u, now, s):
    start = now.replace(hour=int(s["entry_hour_utc"]), minute=0, second=0, microsecond=0)
    if not start <= now < start + timedelta(minutes=WINDOW_MIN):
        return
    day = expiry_for(start).strftime("%Y-%m-%d")
    with db.begin() as conn:
        if conn.execute(select(ic_trades.c.id).where(ic_trades.c.underlying == u, ic_trades.c.trade_day == day)).first():
            return
    try:
        p = plan(u, now, s)
    except Exception as e:     # missing quote, network: try again on the next pass, then give up for today
        if now < start + timedelta(minutes=RETRY_MIN):
            return
        p = {"problems": [f"No usable prices: {e}"], "expiry": expiry_for(start).isoformat()}
    if p["problems"]:
        note = " ".join(p["problems"])
        tid = _insert(u, day, "skipped", {k: p.get(k) for k in ("expiry", "spot", "expected_move")}, s, note)
        rm.log_decision(u, "IRON_CONDOR_SKIP", f"Iron condor {u} #{tid} skipped: {note}", None, strategy="iron_condor")
        return
    tid = _insert(u, day, "open", p, s)
    _checked[tid] = int(now.timestamp()) // bt.BAR      # first check on the next candle
    legs = ", ".join(f"{l['action']} {l['strike']:g}{'C' if l['leg'].endswith('call') else 'P'} @ {l['price']:,.2f}"
                     for l in p["legs"])
    rm.log_decision(u, "IRON_CONDOR_OPEN",
                    f"{STRUCTURES[s['structure']]} {u} #{tid} (paper): {legs}; {p['lots']} contracts, "
                    f"max loss {p['max_loss_usd']:.2f} USD", {"trade_id": tid}, strategy="iron_condor")


# ---------------------------------------------------------------- exit
def _utc(d):
    return d.replace(tzinfo=timezone.utc) if d.tzinfo is None else d


def _exit_prices(t, names):
    """{leg name: live price to close at}; ValueError when a sold option has no seller."""
    q = om.tickers(t.underlying)
    out = {}
    for l in t.legs:
        if l["leg"] not in names:
            continue
        x = (q.get(l["symbol"]) or {}).get("ask" if l["action"] == "sell" else "bid")
        if l["action"] == "sell" and not x:
            raise ValueError("No seller for a sold option right now - try again in a minute.")
        out[l["leg"]] = x or 0.0
    return out


def _open_legs(t):
    return [l for l in t.legs if "exit_price" not in l]


def _book(t, prices, spot):
    """Legs with these exits added, P&L and fees in USD (P&L counts open legs at zero value)."""
    cv, lots = bt.CONTRACT_VALUE[t.underlying], t.lots
    legs, pnl, fees = [], 0.0, 0.0
    for l in t.legs:
        if l["leg"] in prices and "exit_price" not in l:
            l = {**l, "exit_price": float(prices[l["leg"]]), "exit_spot": spot}
        legs.append(l)
        fees += bt.fee(t.spot, l["price"]) * cv * lots
        sgn = 1 if l["action"] == "sell" else -1
        if "exit_price" in l:
            pnl += sgn * (l["price"] - l["exit_price"]) * cv * lots
            fees += bt.fee(l["exit_spot"], l["exit_price"]) * cv * lots
        else:
            pnl += sgn * l["price"] * cv * lots
    return legs, pnl - fees, fees


def _adjust(t, side, spot):
    names = {f"short_{side}", f"long_{side}"}
    legs, pnl, fees = _book(t, _exit_prices(t, names), spot)
    sh = next(l for l in t.legs if l["leg"] == f"short_{side}")
    note = ((t.note + " ") if t.note else "") + (
        f"{side.capitalize()} side bought back at {t.underlying} {spot:,.2f} (short strike {sh['strike']:g}).")
    with db.begin() as conn:
        n = conn.execute(update(ic_trades).where(ic_trades.c.id == t.id, ic_trades.c.status == "open").values(
            legs=legs, fees_usd=fees, adjustments=(t.adjustments or 0) + 1, note=note)).rowcount
    if n:
        rm.log_decision(t.underlying, "IRON_CONDOR_ADJUST", f"Iron condor {t.underlying} #{t.id}: {note}",
                        {"trade_id": t.id, "side": side}, strategy="iron_condor")


def _finish(t, status, spot, prices, why):
    legs, pnl, fees = _book(t, prices, spot)
    note = ((t.note + " ") if t.note else "") + why
    with db.begin() as conn:
        n = conn.execute(update(ic_trades).where(ic_trades.c.id == t.id, ic_trades.c.status == "open").values(
            status=status, legs=legs, pnl_usd=pnl, fees_usd=fees, note=note, closed_at=db.now_utc())).rowcount
    _checked.pop(t.id, None)
    if n:
        rm.log_decision(t.underlying, "IRON_CONDOR_DONE", f"Iron condor {t.underlying} #{t.id} {status}: P&L {pnl:.2f} USD",
                        {"trade_id": t.id, "pnl": pnl}, strategy="iron_condor")
    return pnl


def settle_price(u, expiry):
    """Average price of the last 30 minutes before expiry."""
    t = int(expiry.timestamp())
    px = [v for k, v in bt._candles(bt.PERP[u], t - 1800, t).items() if t - 1800 <= k < t]
    if len(px) < 4:
        raise NotReady("Settlement prices are not available yet.")
    return sum(px) / len(px)


def _manage(t, now, s):
    """Settle an expired trade, or check take profit, stop and adjustment of a running one."""
    u, exp = t.underlying, _utc(t.expiry)
    if now >= exp:
        if now < exp + timedelta(minutes=SETTLE_DELAY_MIN):
            return
        px = settle_price(u, exp)
        _finish(t, "expired", px, {l["leg"]: max((px - l["strike"]) * (1 if l["leg"].endswith("call") else -1), 0.0)
                                   for l in _open_legs(t)}, f"{u} settled at {px:,.2f}.")
        return
    bar = int(now.timestamp()) // bt.BAR
    if _checked.get(t.id) == bar:
        return
    q = om.tickers(u)
    marks = {l["symbol"]: (q.get(l["symbol"]) or {}).get("mark") for l in _open_legs(t)}
    if any(m is None for m in marks.values()):
        return                        # tried again on the next pass
    spot = om.spot(u)
    pnl = pnl_now(t, marks, spot)
    tp, sl = float(s["tp"] or 0), float(s["sl"] or 0)
    open_names = {l["leg"] for l in _open_legs(t)}
    if tp and pnl >= tp * t.credit:
        _finish(t, "take_profit", spot, _exit_prices(t, open_names), f"Take profit: the profit reached {tp:.0%} of the credit.")
    elif sl and pnl <= -sl * t.credit:
        _finish(t, "stop_loss", spot, _exit_prices(t, open_names), f"Stop-loss: the loss reached {sl:g} x the credit.")
    elif s["adjust"] == "close" and (exp - now).total_seconds() > LAST_HOUR:
        side = tested_side(t.structure or "ic", t.legs, spot, t.expected_move, float(s["trigger"]))
        if side:
            _adjust(t, side, spot)
    _checked[t.id] = bar


def close_trade(tid, why="Closed by hand."):
    """Close an open paper trade at the live bid/ask."""
    with db.begin() as conn:
        t = conn.execute(select(ic_trades).where(ic_trades.c.id == tid)).first()
    if t is None:
        raise LookupError(f"Iron condor trade #{tid} not found")
    if t.status != "open":
        raise ValueError(f"Trade #{tid} is {t.status}")
    if datetime.now(timezone.utc) >= _utc(t.expiry):
        raise ValueError("The options have expired; the trade settles by itself within a few minutes.")
    pnl = _finish(t, "closed", om.spot(t.underlying) or t.spot, _exit_prices(t, {l["leg"] for l in _open_legs(t)}), why)
    return {"ok": True, "message": f"Iron condor {t.underlying} #{tid} closed (paper): P&L {pnl:.2f} USD"}


# ---------------------------------------------------------------- loop / view
def run_pass(now=None):
    now = now or datetime.now(timezone.utc)
    s = get_settings()
    with db.begin() as conn:
        rows = conn.execute(select(ic_trades).where(ic_trades.c.status == "open")).all()
    jobs = [(_manage, t, t.underlying) for t in rows]           # also when switched off: an open trade must still finish
    jobs += [(_enter, u, u) for u in s["coins"]] if s["enabled"] else []
    for fn, x, u in jobs:                                       # one coin's error must not stop the other
        try:
            fn(x, now, s)
        except NotReady:
            pass
        except Exception as e:
            app_logger.log_error("iron_condor", f"Iron condor {u}: {e}", {"step": fn.__name__,
                                                                         "traceback": traceback.format_exc()})


def monitor_pass(prices_for=None):
    """Called from the price-monitor loop (api.py adds it to price_triggers.EXTRA_PASSES)."""
    if time.time() - _last["at"] < CHECK_SECONDS or not _lock.acquire(blocking=False):
        return
    try:
        _last["at"] = time.time()
        run_pass()
        _last.update(error=None, checked_at=db.iso(db.now_utc()))
    except Exception as e:
        _last["error"] = str(e)
        app_logger.log_error("iron_condor", f"Iron condor pass failed: {e}", {"traceback": traceback.format_exc()})
    finally:
        _lock.release()


def trade_view(r):
    d = dict(r._mapping)
    for k in ("expiry", "opened_at", "closed_at"):
        d[k] = db.iso(d[k])
    return d


def status():
    s = get_settings()
    with db.begin() as conn:
        rows = conn.execute(select(ic_trades).where(ic_trades.c.status.in_(DONE + ("open",)))).all()
    pnls = [r.pnl_usd or 0 for r in rows if r.status in DONE]
    wins = sum(1 for x in pnls if x > 0)
    cv = bt.CONTRACT_VALUE
    opens = []
    for r in rows:
        if r.status != "open":
            continue
        d = trade_view(r)
        d.update(take_profit_usd=float(s["tp"]) * r.credit * cv[r.underlying] * r.lots,
                 stop_loss_usd=float(s["sl"]) * r.credit * cv[r.underlying] * r.lots if s["sl"] else None,
                 adjust_at=_adjust_levels({**s, "structure": r.structure or "ic"}, r.legs, r.expected_move)
                 if r.adjustments == 0 else None)
        opens.append(d)
    return {"settings": s, "defaults": DEFAULTS, "mode": "paper", "coins": list(COINS),
            "next_entry": next_entry(s).isoformat(), "last_check": _last.get("checked_at"),
            "last_error": _last.get("error"), "open_trades": opens,
            "stats": {"trades": len(pnls), "wins": wins, "pnl": round(sum(pnls), 2),
                      "win_rate": round(100 * wins / len(pnls), 1) if pnls else None}}
