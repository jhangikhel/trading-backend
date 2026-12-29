"""
Ladder spreads - paper or live (Strategy control)
=================================================
Same-day credit spreads held to the 12:00 UTC (17:30 IST) expiry, in two parts (the rules and the backtest are in
ladder_spreads_bt.py):
  * 15:30 IST (10:00 UTC): Twin spreads' trend and counter spread on BTC and ETH, at half its size, with its default
    stop-loss (trade_controls.py, kind "ls") and its roll of the trend spread;
  * 15:30, 15:45, 16:00, 16:15 and 16:30 IST (10:00-11:00 UTC), BTC only: one call and one put spread each time (the
    late spreads), held to the settlement: no default stop, no roll.

Paper or live (the "mode" setting, Strategy control; going live needs the phrase SELL OPTIONS and a saved exchange API
key). Paper: no order is ever sent and the result is kept only in ls_trades. Live (live_options.py), as Twin spreads:
every leg is a real order on Delta Exchange (bought leg first; a leg that does not fill in full undoes the other: the
trade is "failed"), every exit (stops, close by hand, the roll) too, and the P&L and fees are those of the live
positions. The late spreads and Twin spreads often pick the same options: trades that hold an option on the same side
share it (each has its own position row); a spread that needs an option another trade holds on the opposite side is
skipped, and a roll into one is not made (the old spread is kept). Each trade keeps the mode it opened in.

Strikes are picked from the prices the backtest reads (the 5-minute candle that closes at the entry, read two minutes
later); the trade fills at the live bid (sold option) and ask (bought option). Settled at Delta's own settlement value
of each option (its rule from the index when that is still not published 30 minutes after expiry). Fees: Delta's option
fee + 18% GST on both legs at entry and on every leg closed before expiry, none at settlement.

Each entry is its own: a late entry with no usable price for RETRY_MIN minutes is skipped (a "skipped" row says why) and
the next one goes on. A spread is identified by its day, coin, rule, side and slot ("15:45", the time in India), so none
is taken twice. Runs in its own background thread (start()).
"""
import threading
import time
from datetime import datetime, timedelta, timezone

from sqlalchemy import insert, select, update

import app_logger
import daily_premium_bt as bt
import db
import iron_condor_paper as icp
import ladder_spreads_bt as lb
import live_options as lv
import option_capital
import options_market as om
import risk_manager as rm
import twin_spreads as ts
import twin_spreads_bt as tb
from db import ls_settings, ls_trades

STRATEGY = "ladder_spreads"
NAME = "Ladder spreads"
SETTINGS_ID = 1
ENTRY_HOUR, EXPIRY_HOUR, BAR = lb.ENTRY_HOUR, lb.EXPIRY_HOUR, lb.BAR
ENTRY_DELAY_S = ts.ENTRY_DELAY_S
# (a missing price or quote is tried again this many minutes, no new entry later than this) after the entry time
WAITS = {"trend": (ts.RETRY_MIN, ts.WINDOW_MIN), "counter": (ts.RETRY_MIN, ts.WINDOW_MIN), "late": (8, 12)}
WINDOW_MIN = WAITS["late"][1]
SETTLE_EVERY_S = 60      # one settlement look per trade per minute
CHECK_SECONDS = 15
LIVE = ("open",)
DONE = ("expired", "closed")

NotReady = ts.NotReady
open_legs = ts.open_legs
_utc, _hhmm, _candle_mark, _details = ts._utc, ts._hhmm, ts._candle_mark, ts._details

_thread = {"t": None}
_settle_try = {}         # {trade id: time of the last settlement look}
_settled = {}            # {option symbol: Delta's settlement value} - the day's spreads share strikes


# ---------------------------------------------------------------- settings
def _load():
    with db.begin() as conn:
        row = conn.execute(select(ls_settings.c.settings).where(ls_settings.c.id == SETTINGS_ID)).first()
    d = row.settings if row and isinstance(row.settings, dict) else {}
    saved_mode = d.get("mode")
    d = tb.upgrade_saved(d, lb.RULES_VERSION, lb.OLD_DEFAULTS)
    s = {k: d.get(k, v) for k, v in lb.DEFAULTS.items()}
    s["mode"] = saved_mode if saved_mode in lv.MODES else "paper"     # paper / live (Strategy control)
    return s, row is not None


def get_settings():
    return _load()[0]


def _write(s, exists, text):
    saved = {**s, "rules_version": lb.RULES_VERSION}
    with db.begin() as conn:
        if exists:
            conn.execute(update(ls_settings).where(ls_settings.c.id == SETTINGS_ID).values(
                settings=saved, updated_at=db.now_utc()))
        else:
            conn.execute(insert(ls_settings).values(id=SETTINGS_ID, settings=saved, updated_at=db.now_utc()))
    rm.log_decision("BTC/ETH", "LADDER_SPREADS_SETTINGS", f"{text}: {s}", s, strategy=STRATEGY)
    return s


def save_settings(updates):
    """The settings with these updates. mode: paper / live - going live needs phrase and a saved API key
    (live_options.check_mode: PermissionError / ValueError)."""
    cur, exists = _load()
    updates = dict(updates or {})
    phrase, mode = updates.pop("phrase", None), updates.pop("mode", None)
    s = lb.clean_settings(updates, {k: v for k, v in cur.items() if k != "mode"})
    s = {**s, "mode": lv.clean_mode(mode) if mode is not None else cur["mode"]}
    lv.check_mode(cur, s, phrase)
    return _write(s, exists, "Ladder spreads settings")


def reset_settings():
    """The tested defaults; on / off and paper / live stay as they are (Strategy control)."""
    cur, exists = _load()
    return _write({**lb.DEFAULTS, "enabled": cur["enabled"], "mode": cur["mode"]}, exists,
                  "Ladder spreads settings reset to the defaults")


# ---------------------------------------------------------------- the entries
def spreads_at(u, m, s):
    """[(rule, side or None, slot or None)] of coin u's entry m minutes after 00:00 UTC: the 15:30 spreads (their side is
    only known from the prices) and the late pair."""
    out = []
    if m == ENTRY_HOUR * 60 and u in s["coins"]:
        out += [(r, None, None) for r in lb.TWIN_RULES if s.get(r)]
    if s["late"] and u == lb.LATE_COIN and m in lb.SLOTS:
        out += [("late", side, lb.slot_name(m)) for side in ("call", "put")]
    return out


def entries(u, s):
    """The coin's entry times of a day (minutes after 00:00 UTC)."""
    return [m for m in lb.SLOTS if spreads_at(u, m, s)]


def next_entry(now=None, u=None, s=None):
    """The next entry (UTC) of coin u (default: of any coin); one whose window is still open counts. None: no coin
    or spread is switched on."""
    now = now or datetime.now(timezone.utc)
    s = s or get_settings()
    ms = sorted({m for x in ([u] if u else lb.COINS) for m in entries(x, s)})
    if not ms:
        return None
    day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    for d in (day, day + timedelta(days=1)):
        for m in ms:
            t = d + timedelta(minutes=m)
            if now < t + timedelta(minutes=WINDOW_MIN):
                return t


def _key(rule, side, slot):
    return (rule, side, slot) if rule == "late" else (rule, None, None)


def _name(u, rule, side, slot, tid=None):
    x = f"{slot} {side}" if rule == "late" else ""
    return f"{NAME} {u} {lb.RULE_NAMES.get(rule, rule)}{' ' + x if x else ''}{f' #{tid}' if tid else ''}"


def trade_name(t):
    """'Ladder spreads BTC Late spread 15:45 call #12'"""
    return _name(t.underlying, t.rule, t.side, t.slot, t.id)


def _capital(s, mode, day):
    """What the risk % of a spread expiring on `day` is taken of: capital_pct of the starting account plus this
    strategy's own results before that day (option_capital, as its backtest). NotReady when the live balance can't be
    read."""
    cap, info = option_capital.capital(s["capital_pct"], mode, ls_trades, day)
    if cap is None:
        raise NotReady(f"The live balance could not be read ({info['source']}).")
    return cap


def plan(u, now=None, entry=None):
    """The spreads of coin u's entry (default its next one) at live prices; before the entry an estimate from the latest
    perp candle and the live marks. Places nothing. {..., "trades": [{rule, side, slot, status ready/skip/retry,
    reason, legs, ...}]}"""
    if u not in lb.COINS:
        raise ValueError(f"Coin must be one of {', '.join(lb.COINS)}.")
    now = now or datetime.now(timezone.utc)
    s = get_settings()
    entry = entry or next_entry(now, u, s)
    if entry is None:
        raise ValueError(f"Ladder spreads has no spread switched on for {u}.")
    want = spreads_at(u, entry.hour * 60 + entry.minute, s)
    exp = entry.replace(hour=EXPIRY_HOUR, minute=0)
    day = exp.strftime("%Y-%m-%d")
    capital = _capital(s, s["mode"], day)
    at_entry = now >= entry
    te = int(entry.timestamp()) if at_entry else (int(now.timestamp()) - ENTRY_DELAY_S) // BAR * BAR
    texp = int(exp.timestamp())
    p = {"underlying": u, "entry_time": entry.isoformat(), "trade_day": day, "expiry": exp.isoformat(),
         "estimate": not at_entry, "prices_at": datetime.fromtimestamp(te, timezone.utc).isoformat(),
         "problems": [], "trades": [], "mode": s["mode"], "capital": capital}
    if not want:
        p["problems"].append("The spreads of this entry are switched off.")
        return p
    iso = next((e["expiry"] for e in om.expiries(u)
                if datetime.fromisoformat(e["expiry"].replace("Z", "+00:00")) == exp), None)
    if iso is None:
        p["problems"].append(f"The {exp:%d %b} {u} options are not listed yet.")
        return p
    closes = bt._candles(bt.PERP[u], te - lb.VOL_DAYS * 86400, te)
    if not closes.get(te - BAR):
        raise NotReady("The coin's 5-minute price at entry is not out yet.")
    ch = om.chain(u, iso)
    listed = {typ: {int(round(r["strike"])): r[side] for r in ch["rows"] if r.get(side)}
              for typ, side in (("C", "call"), ("P", "put"))}

    def price(typ, k):
        q = listed[typ].get(k)
        if not q:
            return None
        if at_entry:
            return _candle_mark(q["symbol"], te)
        m = q.get("mark")                       # an estimate before the entry: the live mark
        return float(m) if m and float(m) > 0 else None

    rows, checks = {}, {}

    def take(got, late):
        chk = got["checks"]
        if at_entry and chk and chk.get("atm") is None and any("at-the-money" in why for _, why in got["skips"]):
            raise NotReady("The options' 5-minute prices at entry are not out yet.")
        checks.update(chk)
        for x, why in got["skips"]:
            rule, side = ("late", "call" if x == "C" else "put") if late else (x, None)
            rows[(rule, side if late else None)] = {"side": side, "status": "skip", "reason": why}
        for pk in got["picks"]:
            side = "call" if pk["side"] == "C" else "put"
            rows[(pk["rule"], side if late else None)] = _price_row(u, s, pk, side, listed, chk, capital,
                                                                    s["mode"] == "live")

    if any(r != "late" for r, _, _ in want):
        take(tb.pick_entry(u, s, te, texp, closes, price), False)
    if any(r == "late" for r, _, _ in want):
        take(lb.pick_late(u, s, te, texp, closes, price), True)
    p["checks"] = checks
    for rule, side, slot in want:
        row = rows.get((rule, side))
        if row is not None:
            p["trades"].append({"rule": rule, "name": lb.RULE_NAMES[rule], "slot": slot, **row,
                                "risk_usd": tb.risk_for(lb.rule_view(s, rule), u, capital)})
    return p


def _price_row(u, s, pk, side, listed, chk, capital, live=False):
    """A picked spread at the live bid/ask: its legs, size and status."""
    typ, ks, kl = pk["side"], pk["short"]["strike"], pk["long"]["strike"]
    view = lb.rule_view(s, pk["rule"])
    qs, ql = listed[typ][ks], listed[typ][kl]
    bid, ask = qs.get("bid"), ql.get("ask")
    # what the backtest would have filled at (the mark less / plus Delta's usual half spread)
    ms, ml = pk["short"]["mark"], pk["long"]["mark"]
    model = tb.spread_numbers(u, chk["spot"], abs(kl - ks), ms - bt.half_spread(u, ms), ml + bt.half_spread(u, ml),
                              view, capital)
    row = {"side": side, "model": {k: model[k] for k in ("credit", "lots", "max_loss")}, "legs": [
        {"leg": f"long_{side}", "symbol": ql["symbol"], "strike": kl, "action": "buy", "price": ask,
         "mark": ml, "live_mark": ql.get("mark")},
        {"leg": f"short_{side}", "symbol": qs["symbol"], "strike": ks, "action": "sell", "price": bid,
         "mark": ms, "live_mark": qs.get("mark"), "delta": pk["short"]["delta"], "iv": pk["short"]["iv"]}]}
    if not bid or not ask:
        return {**row, "status": "retry", "reason": "No live bid/ask for one of the strikes."}
    n = tb.spread_numbers(u, chk["spot"], abs(kl - ks), bid, ask, view, capital)
    for lg in row["legs"]:
        lg["contracts"] = n["lots"]
    row.update(n)
    if n["credit"] <= 0:
        return {**row, "status": "skip", "reason": "The spread pays no credit at live prices."}
    if n["lots"] < 1:
        return {**row, "status": "skip", "reason": "The risk per trade is too small for one contract."}
    if live and ts._short_of_balance(n):
        return {**row, "status": "skip", "reason": ts._short_of_balance(n)}
    return {**row, "status": "ready"}


# ---------------------------------------------------------------- entry
def _insert(u, day, key, status, p, row=None, note=None, entry_t=None, extra=None, mode="paper"):
    rule, side, slot = key
    row = row or {}
    held = status in ("open", "opening")
    chk = p.get("checks") or {}
    det = {k: chk.get(k) for k in ("average_24h", "up", "sigma_3d", "realized_move", "atm", "atm_call", "atm_put")}
    det.update(prices_at=p.get("prices_at"), model=row.get("model"), width=row.get("width"), **(extra or {}))
    entry_t = entry_t or datetime.fromisoformat(p["entry_time"])
    with db.begin() as conn:
        r = conn.execute(insert(ls_trades).values(
            underlying=u, trade_day=day, rule=rule, side=row.get("side") or side, slot=slot, mode=mode, status=status,
            entry_hour=entry_t.hour, expiry=datetime.fromisoformat(p["expiry"]) if p.get("expiry") else None,
            lots=row.get("lots") if held else None, spot=chk.get("spot"),
            expected_move=chk.get("expected_move"), iv_rv=chk.get("iv_rv"),
            legs=row.get("legs") or None, credit=row.get("credit"),
            max_loss_usd=row.get("max_loss_usd") if held else None,
            max_profit_usd=row.get("max_profit_usd") if held else None,
            fees_usd=row.get("fees_usd") if held else None,
            capital_usd=p.get("capital"), risk_usd=row.get("risk_usd"), note=note, details=det,
            opened_at=db.now_utc(), closed_at=None if held else db.now_utc()))
        return r.inserted_primary_key[0]


def _taken(u, day):
    """The day's spreads already taken or skipped: {_key}."""
    c = ls_trades.c
    with db.begin() as conn:
        return {_key(r.rule, r.side, r.slot) for r in conn.execute(select(c.rule, c.side, c.slot).where(
            c.underlying == u, c.trade_day == day)).all()}


def _skip(u, day, key, p, row, why):
    tid = _insert(u, day, key, "skipped", p, row, why)
    rm.log_decision(u, "LADDER_SPREADS_SKIP", f"{_name(u, *key, tid)} skipped: {why}", {"trade_id": tid},
                    strategy=STRATEGY)


def _enter(u, now):
    """Take the coin's entries whose window is open now."""
    s = get_settings()
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    day = now.strftime("%Y-%m-%d")
    for m in entries(u, s):
        at = start + timedelta(minutes=m)
        if now < at + timedelta(seconds=ENTRY_DELAY_S):
            return
        want = [k for k in spreads_at(u, m, s) if now < at + timedelta(minutes=WAITS[k[0]][1])]
        if want:
            taken = _taken(u, day)
            want = [k for k in want if _key(*k) not in taken]
        if want:
            _enter_at(u, now, at, day, want)


def _enter_at(u, now, at, day, want):
    last_try = {k: now >= at + timedelta(minutes=WAITS[k[0]][0]) for k in want}
    try:
        p = plan(u, now, at)
    except Exception as e:      # a price not out yet, network: tried again on the next pass, then given up
        want = [k for k in want if last_try[k]]
        p = {"entry_time": at.isoformat(), "expiry": at.replace(hour=EXPIRY_HOUR, minute=0).isoformat(),
             "problems": [f"No usable prices: {e}"], "trades": []}
    rows = {(t["rule"], t["side"] if t["rule"] == "late" else None, t["slot"]): t for t in p["trades"]}
    for k in want:
        row = rows.get(k)
        if p["problems"] or row is None:
            _skip(u, day, k, p, None, " ".join(p["problems"]) or "No plan for this spread.")
        elif row["status"] == "ready":
            _open(u, day, k, p, row)
        elif row["status"] != "retry" or last_try[k]:
            _skip(u, day, k, p, row, row.get("reason") or "No usable prices.")


def _place(u, day, key, p, row, note=None, entry_t=None, extra=None):
    """Open the spread (row, status ready) in the plan's mode. Paper: booked at the plan's prices. Live: a row
    "opening", then the real orders (live_options.open_trade), then "open" with the legs as filled (row's legs,
    credit, max loss / profit set to them), or "skipped" / "failed". (trade id, None) or (trade id, why it was not
    opened)."""
    if p.get("mode") != "live":
        return _insert(u, day, key, "open", p, row, note, entry_t, extra), None
    tid = _insert(u, day, key, "opening", p, row, note, entry_t, extra, mode="live")
    legs, why = lv.open_trade(ls_trades, tid, u, {
        "legs": row["legs"], "lots": row["lots"], "credit": row["credit"], "entry_fees": row.get("fees_usd"),
        "max_loss_usd": row.get("max_loss_usd"), "max_profit_usd": row.get("max_profit_usd")},
        STRATEGY, _name(u, *key, tid))
    if why:
        return tid, why
    t = _get(tid)
    row.update(legs=legs, credit=t.credit, max_loss_usd=t.max_loss_usd, max_profit_usd=t.max_profit_usd)
    return tid, None


def _open(u, day, key, p, row, note=None):
    """Open the spread (row, status ready), paper or live (_place); (trade id, log text)."""
    tid, why = _place(u, day, key, p, row, note)
    name = f"{_name(u, *key, tid)} ({p.get('mode') or 'paper'})"
    if why:
        text = f"{name} not opened: {why}"
        rm.log_decision(u, "LADDER_SPREADS_SKIP", text, {"trade_id": tid, "trade_now": bool(note)}, strategy=STRATEGY)
        return tid, text
    lo, sh = sorted(row["legs"], key=lambda l: l["action"] != "buy")
    text = (f"{name}: sold {row['side']} {sh['strike']:g} @ {sh['price']}, bought "
            f"{lo['strike']:g} @ {lo['price']}, {row['lots']} contracts, max loss {row['max_loss_usd']:.2f} USD")
    rm.log_decision(u, "LADDER_SPREADS_OPEN", text,
                    {"trade_id": tid, "iv_rv": (p.get("checks") or {}).get("iv_rv"), "trade_now": bool(note)},
                    strategy=STRATEGY)
    return tid, text


def _entry_now(r, now, age):
    """Next trades -> Trade now (entry_now.py): the coin's next entry taken now, at the prices of now, with the entry's
    checks. The spreads that are ready open as that entry's trades, so its own time does not take them again; one that
    is not ready is left to it. (status, message, trade ids)."""
    import entry_now as en
    u, slot = r.underlying, en._utc(r.entry)
    s = get_settings()

    def no(why):
        return "skipped", f"{why}: nothing was opened.", None

    if not s["enabled"]:
        return no("Ladder spreads is off")
    if (r.mode or "paper") != s["mode"]:
        return no(f"Ladder spreads is now {s['mode']}, the request was for {r.mode or 'paper'}")
    if u not in lb.COINS or not entries(u, s):
        return no(f"Ladder spreads no longer trades {u}")
    start = next_entry(now, u, s)
    if slot != start:
        return no(f"The {slot:%d %b %H:%M} UTC entry is no longer the next one (now {start:%d %b %H:%M} UTC)")
    if now >= start:
        return "skipped", f"The {start:%H:%M} UTC entry's window is open: it is taken as scheduled.", None
    day = start.strftime("%Y-%m-%d")
    taken = _taken(u, day)
    want = [k for k in spreads_at(u, start.hour * 60 + start.minute, s) if _key(*k) not in taken]
    if not want:
        return no(f"The {start:%d %b %H:%M} UTC spreads on {u} were already taken (or are switched off)")
    try:
        p = plan(u, now, start)
    except Exception as e:      # a price not out yet, network: tried again on the next pass
        raise en.Retry(f"no usable prices ({e}).")
    if p["problems"]:
        return "skipped", "Not opened - " + " ".join(p["problems"]), None
    rows = {(t["rule"], t["side"] if t["rule"] == "late" else None, t["slot"]): t for t in p["trades"]}
    state = {k: (rows.get(k) or {}).get("status") for k in want}
    if age < en.WAIT_S and "retry" in state.values():
        raise en.Retry("no live bid/ask for one of the strikes.")
    left = [f"{lb.RULE_NAMES[k[0]]}{' ' + k[1] if k[1] else ''}: "
            f"{(rows.get(k) or {}).get('reason') or 'no plan for this spread.'}" for k in want if state[k] != "ready"]
    if "ready" not in state.values():
        return "skipped", "Not opened - " + " ".join(left), None
    who = f"by {r.requested_by}, " if r.requested_by else ""
    note = f"Trade now ({who}{now:%d %b %H:%M} UTC): the {start:%d %b %H:%M} UTC entry taken early."
    got = [_open(u, day, k, p, rows[k], note) for k in want if state[k] == "ready"]
    msg = f"{note} " + " ".join(text for _, text in got)
    if left:
        msg += f" Not opened (the {start:%H:%M} UTC entry still tries it): " + " ".join(left)
    ids = [tid for tid, _ in got]
    return lv.entry_status(ls_trades, ids), msg, ids


# ---------------------------------------------------------------- exit
def _book(t, status, values, settle_price, note, exit_spot=None, close_fees=0.0):
    """Close the trade: its open legs at values ({leg name: price per coin}; a leg closed earlier keeps its exit);
    books the P&L after fees (entry fees, those of legs closed before, and close_fees now). None when something else
    closed it first. exit_spot: the coin price of a close before expiry, kept on the legs closed now."""
    cv = bt.CONTRACT_VALUE[t.underlying]
    pnl, legs = 0.0, []
    for l in t.legs:
        if "exit_price" not in l:
            l = {**l, "exit_price": float(values[l["leg"]])}
            if exit_spot is not None:
                l["exit_spot"] = exit_spot
        x = float(l["exit_price"])
        pnl += (l["price"] - x if l["action"] == "sell" else x - l["price"]) * cv * t.lots
        legs.append(l)
    fees = float(t.fees_usd or 0.0) + close_fees
    result = pnl - fees
    if t.mode == "live":                 # as filled: the live positions' P&L and fees (Delta's settlement included)
        result, fees = lv.totals(legs)
    with db.begin() as conn:
        n = conn.execute(update(ls_trades).where(ls_trades.c.id == t.id, ls_trades.c.status.in_(LIVE)).values(
            status=status, legs=legs, pnl_usd=result, fees_usd=fees, settle_price=settle_price, note=note,
            closed_at=db.now_utc())).rowcount
    _settle_try.pop(t.id, None)
    if not n:
        return None
    rm.log_decision(t.underlying, "LADDER_SPREADS_DONE", f"{trade_name(t)} {status}: P&L {result:.2f} USD",
                    {"trade_id": t.id, "pnl": result}, strategy=STRATEGY)
    return result


def _settlement(symbol):
    if symbol not in _settled:
        try:
            v = icp.delta_settlement(symbol)
        except Exception:
            v = None
        if v is None:
            return None
        if len(_settled) > 500:
            _settled.clear()
        _settled[symbol] = v
    return _settled[symbol]


def _sync_live(t):
    """A live trade: its legs whose positions are no longer open (Delta's settlement, via options_trading.settle_expired,
    or closed on the Options page, by the kill switch or the liquidation guard) are booked at those positions' exit
    prices; all of them = the trade is done."""
    legs = open_legs(t)
    g = lv.gone(legs)
    if not g:
        return
    u = t.underlying
    vals = {n: x["price"] for n, x in g.items()}
    if len(g) < len(legs):
        new = [{**l, "exit_price": vals[l["leg"]]} if l["leg"] in g and "exit_price" not in l else l for l in t.legs]
        note = ((t.note + " ") if t.note else "") + f"{', '.join(sorted(g))} closed outside the strategy."
        with db.begin() as conn:
            conn.execute(update(ls_trades).where(ls_trades.c.id == t.id, ls_trades.c.status.in_(LIVE)).values(
                legs=new, fees_usd=lv.totals(new)[1], note=note))
    elif all(x["expired"] for x in g.values()):
        itm = next((l for l in legs if vals[l["leg"]] > 0), None)
        try:
            px = (icp.price_from_settled(itm["strike"], itm["leg"].split("_")[1], vals[itm["leg"]])
                  if itm is not None else icp.index_settlement(u, int(_utc(t.expiry).timestamp())))
        except Exception:
            px = None
        _book(t, "expired", vals, px,
              f"{u} settled at {px:,.2f} (Delta's settlement)" if px else f"{u} expired (Delta's settlement)")
    else:
        _book(t, "closed", vals, om.spot(u) or t.spot,
              "Closed outside the strategy (Options page, kill switch or liquidation guard).")


def _manage(t, now):
    """Settle an expired trade: Delta's own settlement value of each option; still not published SETTLE_WAIT_MIN after
    expiry, Delta's rule from its index. Live: from its positions (_sync_live)."""
    if t.mode == "live":
        return _sync_live(t)
    exp = _utc(t.expiry)
    if now < exp + timedelta(minutes=icp.SETTLE_DELAY_MIN) or time.time() - _settle_try.get(t.id, 0) < SETTLE_EVERY_S:
        return
    _settle_try[t.id] = time.time()
    u, texp = t.underlying, int(exp.timestamp())
    legs = open_legs(t)                  # a leg closed before expiry keeps its exit
    vals = {l["leg"]: _settlement(l["symbol"]) for l in legs}
    if legs and all(v is not None for v in vals.values()):
        itm = next((l for l in legs if vals[l["leg"]] > 0), None)
        try:
            px = (icp.price_from_settled(itm["strike"], itm["leg"].split("_")[1], vals[itm["leg"]])
                  if itm is not None else icp.index_settlement(u, texp))
        except Exception:
            px = None
        _book(t, "expired", vals, px,
              f"{u} settled at {px:,.2f} (Delta's settlement)" if px else f"{u} expired (Delta's settlement)")
        return
    if now < exp + timedelta(minutes=icp.SETTLE_WAIT_MIN):
        return
    px = icp.index_settlement(u, texp)
    if px is None:
        raise NotReady("Delta's settlement and its index are not available yet.")
    _book(t, "expired", {l["leg"]: ts._intrinsic(l, px) for l in legs}, px,
          f"{u} settled at {px:,.2f} (Delta's rule from its index; its own settlement was not published)")


def _get(trade_id):
    with db.begin() as conn:
        return conn.execute(select(ls_trades).where(ls_trades.c.id == trade_id)).first()


def _open_trade(trade_id):
    t = _get(trade_id)
    if t is None:
        raise LookupError("Trade not found.")
    if t.status not in LIVE:
        raise ValueError("The trade is not open.")
    if datetime.now(timezone.utc) >= _utc(t.expiry):
        raise ValueError("The option has expired; the trade settles by itself within a few minutes.")
    return t


def _close_fees(t, spot, exits):
    return sum(bt.fee(spot, x, t.underlying) for x in exits.values()) * bt.CONTRACT_VALUE[t.underlying] * t.lots


def _live_close(t, names, why, spot):
    """Live: real orders closing the legs `names` (live_options.close_legs, the sold leg first): {leg name: price}. When
    a leg could not be closed in full, the legs that were are saved with the trade and ValueError says what is still
    open."""
    got, err = lv.close_legs(t.legs, {n: None for n in names}, STRATEGY, f"{trade_name(t)}: {why}")
    done = {n: r["price"] for n, r in got.items() if r["full"]}
    if err:
        if done:
            legs = [{**l, "exit_price": float(done[l["leg"]]), "exit_spot": spot}
                    if l["leg"] in done and "exit_price" not in l else l for l in t.legs]
            with db.begin() as conn:
                conn.execute(update(ls_trades).where(ls_trades.c.id == t.id, ls_trades.c.status.in_(LIVE)).values(
                    legs=legs, fees_usd=lv.totals(legs)[1]))
        msg = f"{trade_name(t)} (live) {why}: could not close every leg - {err}"
        rm.log_decision(t.underlying, "LADDER_SPREADS_ERROR", msg, {"trade_id": t.id}, strategy=STRATEGY)
        app_logger.log_error(STRATEGY, msg)
        raise ValueError(msg)
    return done


def close_trade(trade_id, why="Closed by hand"):
    """Close an open trade, every leg still open. Paper: at the live bid/ask (the bought option at its bid, the sold one
    at its ask); closing costs Delta's fee on each leg closed. Live: real orders (_live_close)."""
    t = _open_trade(trade_id)
    if t.mode == "live":
        spot = om.spot(t.underlying) or t.spot
        pnl = _book(t, "closed", _live_close(t, {l["leg"] for l in open_legs(t)}, why, spot), spot, why,
                    exit_spot=spot)
        if pnl is None:
            raise ValueError("The trade is not open.")
        return {"ok": True, "message": f"{trade_name(t)} closed (live): P&L {pnl:.2f} USD"}
    exits = ts._live_exits(t)
    spot = om.spot(t.underlying) or t.spot
    pnl = _book(t, "closed", exits, spot, why, exit_spot=spot, close_fees=_close_fees(t, spot, exits))
    if pnl is None:
        raise ValueError("The trade is not open.")
    return {"ok": True, "message": f"{trade_name(t)} closed (paper): P&L {pnl:.2f} USD"}


def close_legs(trade_id, names, why="Closed by hand"):
    """Close some legs of an open trade (paper: at the live bid/ask; live: real orders); it stays open with
    the others (the trade controls' close one side / one leg). Naming every leg still open closes the trade."""
    t = _open_trade(trade_id)
    still = {l["leg"] for l in open_legs(t)}
    names = set(names) & still
    if not names:
        raise ValueError("Those legs are already closed.")
    if names == still:
        return close_trade(trade_id, why)
    spot = om.spot(t.underlying) or t.spot
    live = t.mode == "live"
    exits = _live_close(t, names, why, spot) if live else ts._live_exits(t, names)
    legs = [{**l, "exit_price": float(exits[l["leg"]]), "exit_spot": spot} if l["leg"] in exits else l for l in t.legs]
    text = ", ".join(f"{l['leg']} {l['strike']:g} @ {exits[l['leg']]:g}" for l in t.legs if l["leg"] in exits)
    note = ((t.note + " ") if t.note else "") + f"{why}: closed {text} at {t.underlying} {spot:,.2f}."
    with db.begin() as conn:
        n = conn.execute(update(ls_trades).where(ls_trades.c.id == t.id, ls_trades.c.status.in_(LIVE)).values(
            legs=legs, note=note,
            fees_usd=lv.totals(legs)[1] if live else float(t.fees_usd or 0.0) + _close_fees(t, spot, exits))).rowcount
    if n:
        rm.log_decision(t.underlying, "LADDER_SPREADS_ADJUST", f"{trade_name(t)}: {note}",
                        {"trade_id": t.id, "legs": sorted(exits)}, strategy=STRATEGY)
    return {"ok": bool(n), "message": f"{trade_name(t)}: closed {text} ({t.mode}); the other leg stays open"}


# ---------------------------------------------------------------- roll (the trend spread only, as Twin spreads')
def _save_roll(tid, st, live_only=True):
    """Keep the roll's state in the trade's details.roll (read again first: other writers keep their keys)."""
    with db.begin() as conn:
        r = conn.execute(select(ls_trades.c.details).where(ls_trades.c.id == tid)).first()
        det = dict(r.details) if r and isinstance(r.details, dict) else {}
        q = update(ls_trades).where(ls_trades.c.id == tid)
        if live_only:
            q = q.where(ls_trades.c.status.in_(LIVE))
        conn.execute(q.values(details={**det, "roll": st}))


def _roll_open(t, s, typ, hit):
    """Try the roll found at hit = {t: close, delta, spot}: ("rolled", new trade id, text), ("none", reason), or
    NotReady for a quote or price that may still come."""
    u, exp = t.underlying, _utc(t.expiry)
    tc, S, dl = int(hit["t"]), float(hit["spot"]), float(hit["delta"])
    iso = next((e["expiry"] for e in om.expiries(u)
                if datetime.fromisoformat(e["expiry"].replace("Z", "+00:00")) == exp), None)
    if iso is None:
        return "none", "The expiry is no longer listed."
    ch = om.chain(u, iso)
    listed = {tp: {int(round(r["strike"])): r[side] for r in ch["rows"] if r.get(side)}
              for tp, side in (("C", "call"), ("P", "put"))}

    def price(tp, k):
        q = listed[tp].get(k)
        return _candle_mark(q["symbol"], tc) if q else None

    live = t.mode == "live"
    if live and s["mode"] != "live":
        return "none", "Ladder spreads was switched to paper: no new live spread is opened."
    capital = _capital(s, t.mode, t.trade_day)
    old = next(l for l in t.legs if l["action"] == "sell")
    pk, why = tb.pick_roll(u, t.rule, typ, float(old["strike"]), S, (int(exp.timestamp()) - tc) / lb.YEAR, price, s)
    if pk is None:
        if "at-the-money" in why:
            raise NotReady("The options' 5-minute prices at the roll are not out yet.")
        return "none", why
    side = "call" if typ == "C" else "put"
    row = _price_row(u, s, {**pk, "rule": t.rule}, side, listed, {"spot": S}, capital, live)
    if row["status"] == "retry":
        raise NotReady(row["reason"])
    if row["status"] != "ready":
        return "none", row["reason"]
    if live:                             # asked before the old spread is closed, so it is kept when the new one can't open
        why = lv.roll_conflict(t, row["legs"], row["lots"], STRATEGY)
        if why:
            return "none", f"The new spread can't be opened: {why}"
    why = (f"Rolled: the sold {side}'s delta was {dl:.3f} at the {_hhmm(tc)} UTC close (roll at "
           f"{float(s['roll_delta']):g}); a new trend spread was sold closer to the price")
    try:
        close_trade(t.id, why)
    except ValueError as e:
        if "No seller" in str(e):
            raise NotReady(str(e))
        return "none", f"The trade could not be closed: {e}"
    t2 = _get(t.id)
    if t2 is None or t2.status != "closed" or t2.note != why:
        return "none", "The trade was closed by something else first."
    at = datetime.fromtimestamp(tc, timezone.utc)
    p = {"checks": {"spot": S, "expected_move": pk["expected_move"], "iv_rv": None, "atm": pk["atm"]},
         "prices_at": at.isoformat(), "expiry": exp.isoformat(), "capital": capital, "mode": t.mode}
    row["risk_usd"] = tb.risk_for(s, u, capital)
    nid, err = _place(u, str(t.trade_day), (t.rule, None, None), p, row,
                      f"Rolled from #{t.id} (its sold {side}'s delta {dl:.3f})", at,
                      {"roll_of": t.id, "rolled_at_delta": round(dl, 4)})
    name = f"{trade_name(t)} rolled ({t.mode}) at delta {dl:.3f} ({_hhmm(tc)} UTC close)"
    if err:
        return "rolled", nid, f"{name}: closed, but the new spread #{nid} was not opened - {err}"
    lo, sh = sorted(row["legs"], key=lambda l: l["action"] != "buy")
    return "rolled", nid, (f"{name} into #{nid}: sold "
                           f"{side} {sh['strike']:g} @ {sh['price']}, bought {lo['strike']:g} @ {lo['price']}, "
                           f"{row['lots']} contracts, max loss {row['max_loss_usd']:.2f} USD")


def _roll(t, now):
    """The trend spread's roll, as twin_spreads._roll: the sold option's delta at each 5-minute close from 11:00 to
    11:25 UTC, two minutes after it; at the first one at or under roll_delta, one try at a new spread. Its state is
    kept in details.roll {checked, deltas, missed, hit, status, reason, to}."""
    s = get_settings()
    lim = float(s.get("roll_delta") or 0)
    if lim <= 0 or t.rule not in tb.ROLL_RULES or t.expiry is None:
        return
    det = _details(t)
    st = dict(det.get("roll") or {})
    if det.get("roll_of") or st.get("status") in ("rolled", "none"):
        return
    exp = _utc(t.expiry)
    texp, nowt = int(exp.timestamp()), now.timestamp()
    times = list(tb.roll_times(texp - EXPIRY_HOUR * 3600))
    if nowt < times[0] + ENTRY_DELAY_S:
        return
    fill_by = texp - ts.ROLL_FILL_BY_MIN * 60

    def finish(status, reason, **kw):
        st.update(status=status, reason=reason, **kw)
        if status == "none":
            st.pop("hit", None)
        _save_roll(t.id, st, live_only=status != "rolled")
        if status == "none" and st.get("deltas"):
            rm.log_decision(t.underlying, "LADDER_SPREADS_ROLL", f"{trade_name(t)}: no roll - {reason}",
                            {"trade_id": t.id, "roll": st}, strategy=STRATEGY)

    legs = t.legs or []
    short = next((l for l in legs if l["action"] == "sell"), None)
    long_ = next((l for l in legs if l["action"] == "buy"), None)
    if short is None or long_ is None or len(open_legs(t)) != len(legs):
        return finish("none", "A leg was closed before the roll.")
    typ = "C" if short["leg"].endswith("call") else "P"
    hit = st.get("hit")
    if hit is None:
        checked, before = int(st.get("checked") or 0), dict(st)
        for tc in times:
            if tc <= checked:
                continue
            if nowt < tc + ENTRY_DELAY_S:
                break
            got = ts._roll_delta(t, typ, short, long_, tc, texp)
            if got is None or got[1] is None:
                if nowt < min(tc + BAR + ENTRY_DELAY_S, fill_by):
                    if st != before:
                        _save_roll(t.id, st)
                    raise NotReady(f"The {_hhmm(tc)} UTC prices for the roll check are not out yet.")
                st["missed"] = st.get("missed", []) + [_hhmm(tc)]     # as the backtest: that close is not looked at
            else:
                S, dl = got
                st["deltas"] = {**st.get("deltas", {}), _hhmm(tc): round(dl, 4)}
                if dl <= lim:
                    hit = {"t": tc, "delta": dl, "spot": S}
            checked = st["checked"] = tc
            if hit:
                st["hit"] = hit
                break
        if hit is None:
            if checked >= times[-1]:
                return finish("none", f"The sold option's delta stayed above {lim:g} from {_hhmm(times[0])} to "
                                      f"{_hhmm(times[-1])} UTC.")
            if st != before:
                _save_roll(t.id, st)
            return
        _save_roll(t.id, st)
    if nowt >= fill_by:
        return finish("none", f"No fill before {_hhmm(fill_by)} UTC (Delta's settlement average starts).")
    try:
        got = _roll_open(t, s, typ, hit)
    except NotReady as e:
        st["retry"] = str(e)
        _save_roll(t.id, st)
        raise
    if got[0] == "none":
        return finish("none", got[1])
    _, nid, text = got
    st.pop("retry", None)
    finish("rolled", None, to=nid, at=datetime.fromtimestamp(int(hit["t"]), timezone.utc).isoformat(),
           delta=round(float(hit["delta"]), 4))
    rm.log_decision(t.underlying, "LADDER_SPREADS_ROLL", text, {"trade_id": t.id, "new_trade_id": nid, "roll": st},
                    strategy=STRATEGY)


# ---------------------------------------------------------------- loop / view
def run_pass(now=None):
    now = now or datetime.now(timezone.utc)
    with db.begin() as conn:
        rows = conn.execute(select(ls_trades).where(ls_trades.c.status.in_(LIVE))).all()
    on = get_settings()["enabled"]
    jobs = [(_manage, t, t.underlying) for t in rows]          # also when switched off: an open trade must still settle
    jobs += [(_roll, t, t.underlying) for t in rows] if on else []
    jobs += [(_enter, u, u) for u in lb.COINS] if on else []
    for fn, x, u in jobs:                                      # one coin's error must not stop the other
        try:
            fn(x, now)
        except NotReady:
            pass
        except Exception as e:
            app_logger.log_error(STRATEGY, f"Ladder spreads {u}: {e}", {"step": fn.__name__})
    try:                                                       # Next trades -> Trade now (entry_now.py)
        import entry_now as en
        en.process({"ls": _entry_now}, now)
    except Exception as e:
        app_logger.log_error(STRATEGY, f"Ladder spreads Trade now: {e}")


def _loop():
    while True:
        try:
            run_pass()
        except Exception as e:
            try:
                app_logger.log_error(STRATEGY, f"Ladder spreads pass failed: {e!r}")
            except Exception:
                pass
        time.sleep(CHECK_SECONDS)


def start():
    """Start the strategy's own background thread (once)."""
    if running():
        return False
    _thread["t"] = threading.Thread(target=_loop, name="ladder-spreads", daemon=True)
    _thread["t"].start()
    return True


def running():
    return _thread["t"] is not None and _thread["t"].is_alive()


def info():
    s = get_settings()
    with db.begin() as conn:
        rows = conn.execute(select(ls_trades).where(ls_trades.c.status.in_(LIVE + DONE)).order_by(ls_trades.c.id)).all()
    done = [r for r in rows if r.status in DONE]
    pnls = [r.pnl_usd or 0.0 for r in done]
    wins = sum(1 for x in pnls if x > 0)
    # the results in % of the capital the first of these trades was sized from
    first = next((r for r in done if r.capital_usd), None)
    nxt = next_entry(s=s)
    return {
        "settings": s, "defaults": lb.DEFAULTS, "limits": lb.LIMITS, "mode": s["mode"],
        "coins": list(lb.COINS), "late_coin": lb.LATE_COIN,
        "rules": [{"rule": r, "name": lb.RULE_NAMES[r]} for r in lb.RULES],
        "entry_hour_utc": ENTRY_HOUR, "expiry_hour_utc": EXPIRY_HOUR, "next_entry": nxt.isoformat() if nxt else None,
        "slots": [{"slot": lb.slot_name(m), "utc": f"{m // 60:02d}:{m % 60:02d}"} for m in lb.SLOTS],
        "roll_window_utc": [f"{x // 3600:02d}:{x % 3600 // 60:02d}" for x in (lb.ROLL_FIRST, lb.ROLL_LAST)],
        "running": running(),
        "open_trades": [{"id": r.id, "underlying": r.underlying, "rule": r.rule, "side": r.side, "slot": r.slot,
                         "lots": r.lots, "spot": r.spot, "credit": r.credit, "legs": r.legs,
                         "expiry": db.iso(r.expiry), "max_loss_usd": r.max_loss_usd,
                         "max_profit_usd": r.max_profit_usd, "opened_at": db.iso(r.opened_at),
                         "roll_of": _details(r).get("roll_of")} for r in rows if r.status in LIVE],
        "stats": {"trades": len(pnls), "wins": wins, "pnl": round(sum(pnls), 2),
                  "win_rate": round(100 * wins / len(pnls), 1) if pnls else None,
                  "return_pct": round(100 * sum(pnls) / first.capital_usd, 1) if first is not None else None},
    }
