"""
Twin spreads - paper or live (Strategy control)
===============================================
Two same-day credit spreads per coin (BTC, ETH) at 10:00 UTC (15:30 IST), held to the 12:00 UTC (17:30 IST)
expiry unless a stop closes them first or the trend spread is rolled: the Trend spread (sells the side the price is moving away from, sold delta 0.20, width 0.5 x the
expected move) and the Counter spread (the other side, sold delta 0.35, width 1.5 x). Both are skipped when
IV/RV is under 0.65. Max loss per trade a % of the strategy capital, per coin (BTC 6.3%, ETH 1.1%), at most max_lots contracts. The rules,
and the backtest, are in twin_spreads_bt.py.

Strikes are picked from the same prices the backtest reads: the perp's close and each option's mark of the
5-minute candle that closes at 10:00 UTC (read two minutes later, when Delta has them). The trade fills at the
live bid (sold option) and ask (bought option); settled at Delta's own settlement value of each option
(Delta's rule from its index when that is still not published 30 minutes after expiry). Fees: Delta's
option fee + 18% GST on both legs at entry and on every leg closed before expiry, none at settlement (as
Daily premium).

Stops: the trade controls (trade_controls.py, kind "ts") as Daily premium's: the default stop-loss (the farther
of the option chain's stop and the sold strike +/- default_sl_atr x ATR(14) of 1-hour candles, as the backtest),
stop / target / trailing stop on the coin price, close one side or one leg (close_legs: the trade stays open with
the other leg), the loss e-mail and the AI levels. They close at the live bid/ask.

Roll (roll_delta, trend spread only, as the backtest): the sold option's |delta| at each 5-minute close from 11:00
to 11:25 UTC (16:30-16:55 IST), read two minutes after the close from the same prices the backtest reads (the
option's mark and the coin's mark price of that candle). At the first close at or under roll_delta the trade is
closed at the live bid/ask (note "Rolled: ...", status closed) and a new trend spread opened on the same side: its
strikes picked from that close's marks (twin_spreads_bt.pick_roll: the trend delta and width rules, the sold strike
closer to the price), filled at the live bid / ask, sized by the same risk. The new trade has its own row
(details.roll_of = the old trade; the old one's details.roll.to = the new one), gets the default stop like any open
trade and is never rolled again. One try: no new spread from that close's prices (no strike closer to the money, no
credit, under one contract) = no roll and the trade is held. Quotes or prices not out yet are tried again on the
next passes up to 11:30 UTC, when Delta's settlement average starts. The closes looked at and each delta are kept
in details.roll. Not when the strategy is switched off or a leg was closed by hand.

Paper or live (the "mode" setting, Strategy control; going live needs the phrase SELL OPTIONS and a saved
exchange API key). Paper: no order is ever sent, nothing is written to the option positions, and the result is
kept only in ts_trades, so it never nets with another strategy's legs. Its settled results are listed in the paper
balance, which every option strategy sizes from (capital_pct of it); Daily premium's daily loss limit does
not count them. Live (live_options.py): every leg is a real order on Delta Exchange (bought leg first; a leg that
does not fill in full undoes the other: the trade is "failed"), at most its own Max contracts (max_lots)
per leg, never on an option that already has an open live position - except one a Ladder spreads trade holds on the
same side (live_options.py: each trade keeps its own position row); every exit (stops, close by hand, the roll)
is a real order too, and the P&L and fees are those of the live positions. Delta settles expired options itself
(options_trading.settle_expired); a leg whose position was closed outside the strategy (Options page, kill switch,
liquidation guard) is booked at that position's exit price. Each trade keeps the mode it opened in; the roll's new
spread opens in the old trade's mode (a live roll only while the strategy is still live).
Runs in its own background thread (start()), apart from the shared monitor loop.
"""
import threading
import time
from datetime import datetime, timedelta, timezone

from sqlalchemy import insert, select, update

import app_logger
import daily_premium_bt as bt
import db
import iron_condor_paper as icp
import live_options as lv
import option_capital
import options_market as om
import risk_manager as rm
import twin_spreads_bt as tb
from db import ts_settings, ts_trades

STRATEGY = "twin_spreads"
SETTINGS_ID = 1
ENTRY_HOUR, EXPIRY_HOUR, BAR = tb.ENTRY_HOUR, tb.EXPIRY_HOUR, tb.BAR
ENTRY_DELAY_S = 120      # the 10:00 candle is read two minutes after it closed (Delta fills it in)
WINDOW_MIN = 30          # no new entry later than this after 10:00 UTC
RETRY_MIN = 20           # a missing price or quote is tried again this long, then the trade is skipped
SETTLE_DELAY_MIN = icp.SETTLE_DELAY_MIN
SETTLE_WAIT_MIN = icp.SETTLE_WAIT_MIN
SETTLE_EVERY_S = 60      # one settlement look per trade per minute
ROLL_FILL_BY_MIN = 30    # no roll fills in the last 30 minutes (Delta's settlement average of the index)
CHECK_SECONDS = 15
LIVE = ("open",)
DONE = ("expired", "closed")

_thread = {"t": None}
_settle_try = {}         # {trade id: time of the last settlement look}
_marks = {}              # {(symbol, entry time): mark} - the candle prices already read
_marks_lock = threading.Lock()


class NotReady(Exception):
    """A price is not out yet - tried again on the next pass."""


# ---------------------------------------------------------------- settings
def _load():
    with db.begin() as conn:
        row = conn.execute(select(ts_settings.c.settings).where(ts_settings.c.id == SETTINGS_ID)).first()
    d = row.settings if row and isinstance(row.settings, dict) else {}
    d = tb.upgrade_saved(d)
    s = {k: d.get(k, v) for k, v in tb.DEFAULTS.items()}
    s["mode"] = d.get("mode") if d.get("mode") in lv.MODES else "paper"     # paper / live (Strategy control)
    return s, row is not None


def get_settings():
    return _load()[0]


def _write(s, exists):
    s = {**s, "rules_version": tb.RULES_VERSION}
    with db.begin() as conn:
        if exists:
            conn.execute(update(ts_settings).where(ts_settings.c.id == SETTINGS_ID).values(
                settings=s, updated_at=db.now_utc()))
        else:
            conn.execute(insert(ts_settings).values(id=SETTINGS_ID, settings=s, updated_at=db.now_utc()))


def save_settings(updates):
    """The settings with these updates. mode: paper / live - going live needs phrase and a saved API key
    (live_options.check_mode: PermissionError / ValueError)."""
    cur, exists = _load()
    updates = dict(updates or {})
    phrase = updates.pop("phrase", None)
    mode = updates.pop("mode", None)
    s = tb.clean_settings(updates, cur)
    s["mode"] = lv.clean_mode(mode) if mode is not None else cur.get("mode", "paper")
    lv.check_mode(cur, s, phrase)
    _write(s, exists)
    rm.log_decision("BTC/ETH", "TWIN_SPREADS_SETTINGS", f"Twin spreads settings: {s}", s, strategy=STRATEGY)
    return s


def reset_settings():
    """The tested defaults; on / off and paper / live stay as they are (Strategy control)."""
    cur, exists = _load()
    s = {**tb.DEFAULTS, "enabled": cur["enabled"], "mode": cur.get("mode", "paper")}
    _write(s, exists)
    rm.log_decision("BTC/ETH", "TWIN_SPREADS_SETTINGS", f"Twin spreads settings reset to the defaults: {s}", s,
                    strategy=STRATEGY)
    return s


# ---------------------------------------------------------------- the plan
def _utc(d):
    return d.replace(tzinfo=timezone.utc) if d.tzinfo is None else d


def next_entry(now=None):
    """10:00 UTC today while today's entry window is open, else tomorrow's."""
    now = now or datetime.now(timezone.utc)
    t = now.replace(hour=ENTRY_HOUR, minute=0, second=0, microsecond=0)
    return t if now < t + timedelta(minutes=WINDOW_MIN) else t + timedelta(days=1)


def _candle_mark(symbol, te):
    """The option's mark at te (the close of the 5-minute MARK candle that ends at te); None without one."""
    key = (symbol, te)
    with _marks_lock:
        if key in _marks:
            return _marks[key]
    got = bt._candles("MARK:" + symbol, te - 2 * BAR, te).get(te - BAR)
    v = float(got) if got and got > 0 else None
    if v is not None or time.time() > te + BAR:      # a missing price is only kept once it should be out
        with _marks_lock:
            if len(_marks) > 5000:
                _marks.clear()
            _marks[key] = v
    return v


def plan(u, now=None):
    """The day's two trades at live prices (or, before 10:00 UTC, an estimate from the latest perp candle and the live marks).
    Places nothing. {..., "trades": [{rule, status ready/skip/retry, reason, legs, ...}]}"""
    if u not in tb.COINS:
        raise ValueError(f"Coin must be one of {', '.join(tb.COINS)}.")
    now = now or datetime.now(timezone.utc)
    s = get_settings()
    entry = next_entry(now)
    exp = entry.replace(hour=EXPIRY_HOUR)
    capital = _capital(s, s["mode"], exp.strftime("%Y-%m-%d"))
    at_entry = now >= entry
    te = int(entry.timestamp()) if at_entry else (int(now.timestamp()) - ENTRY_DELAY_S) // BAR * BAR
    texp = int(exp.timestamp())
    p = {"underlying": u, "entry_time": entry.isoformat(), "trade_day": exp.strftime("%Y-%m-%d"),
         "expiry": exp.isoformat(), "estimate": not at_entry,
         "prices_at": datetime.fromtimestamp(te, timezone.utc).isoformat(), "problems": [], "trades": [],
         "mode": s["mode"]}
    rules = [r for r in tb.RULES if s.get(r)]
    iso = next((e["expiry"] for e in om.expiries(u)
                if datetime.fromisoformat(e["expiry"].replace("Z", "+00:00")) == exp), None)
    if iso is None:
        p["problems"].append(f"The {exp:%d %b} {u} options are not listed yet.")
        return p
    closes = bt._candles(bt.PERP[u], te - tb.VOL_DAYS * 86400, te)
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
        m = q.get("mark")                       # an estimate before 10:00 UTC: the live mark
        return float(m) if m and float(m) > 0 else None

    got = tb.pick_entry(u, s, te, texp, closes, price)
    chk = got["checks"]
    if at_entry and chk and chk.get("atm") is None and any("at-the-money" in why for _, why in got["skips"]):
        raise NotReady("The options' 5-minute prices at entry are not out yet.")
    p["checks"] = chk
    for r, why in got["skips"]:
        p["trades"].append({"rule": r, "name": tb.RULE_NAMES[r], "status": "skip", "reason": why})
    for pk in got["picks"]:
        r, typ = pk["rule"], pk["side"]
        ks, kl = pk["short"]["strike"], pk["long"]["strike"]
        side = "call" if typ == "C" else "put"
        qs, ql = listed[typ][ks], listed[typ][kl]
        row = {"rule": r, "name": tb.RULE_NAMES[r], "side": side}
        bid, ask = qs.get("bid"), ql.get("ask")
        # what the backtest would have filled at (the mark less / plus Delta's usual half spread)
        ms, mlg = pk["short"]["mark"], pk["long"]["mark"]
        model = tb.spread_numbers(u, chk["spot"], abs(kl - ks), ms - bt.half_spread(u, ms),
                                  mlg + bt.half_spread(u, mlg), s, capital)
        row["model"] = {"credit": model["credit"], "lots": model["lots"], "max_loss": model["max_loss"]}
        row["legs"] = [
            {"leg": f"long_{side}", "symbol": ql["symbol"], "strike": kl, "action": "buy", "price": ask,
             "mark": mlg, "live_mark": ql.get("mark")},
            {"leg": f"short_{side}", "symbol": qs["symbol"], "strike": ks, "action": "sell", "price": bid,
             "mark": ms, "live_mark": qs.get("mark"), "delta": pk["short"]["delta"], "iv": pk["short"]["iv"]},
        ]
        if not bid or not ask:
            row.update(status="retry", reason="No live bid/ask for one of the strikes.")
            p["trades"].append(row)
            continue
        n = tb.spread_numbers(u, chk["spot"], abs(kl - ks), bid, ask, s, capital)
        for lg in row["legs"]:
            lg["contracts"] = n["lots"]
        row.update(n)
        if n["credit"] <= 0:
            row.update(status="skip", reason="The spread pays no credit at live prices.")
        elif n["lots"] < 1:
            row.update(status="skip", reason="The risk per trade is too small for one contract.")
        elif s["mode"] == "live" and _short_of_balance(n):
            row.update(status="skip", reason=_short_of_balance(n))
        else:
            row["status"] = "ready"
        p["trades"].append(row)
    order = {r: i for i, r in enumerate(tb.RULES)}
    p["trades"].sort(key=lambda x: order[x["rule"]])
    p["capital"] = capital
    p["risk_usd"] = tb.risk_for(s, u, capital)              # this coin's risk per spread
    if not rules:
        p["problems"].append("Both spreads are switched off.")
    return p


def _capital(s, mode, day):
    """What the risk % of a spread expiring on `day` is taken of: capital_pct of the starting account plus this
    strategy's own results before that day, as its backtest and the other option strategies (option_capital).
    NotReady when the live balance can't be read."""
    cap, info = option_capital.capital(s["capital_pct"], mode, ts_trades, day)
    if cap is None:
        raise NotReady(f"The live balance could not be read ({info['source']}).")
    return cap


def _short_of_balance(n):
    """Live: why the account can't carry the spread (its most loss over the live balance), or None (also when the
    balance can't be read: Delta refuses the order then)."""
    bal, _ = lv.live_balance()
    if bal is not None and n["max_loss_usd"] > bal:
        return f"Live: the spread can lose {n['max_loss_usd']:.2f} USD, more than the live balance ({bal:.2f} USD)."
    return None


# ---------------------------------------------------------------- entry
def _insert(u, day, rule, status, p, row=None, note=None, entry_hour=ENTRY_HOUR, extra=None, mode="paper"):
    row = row or {}
    held = status in ("open", "opening")
    chk = p.get("checks") or {}
    details = {k: chk.get(k) for k in ("average_24h", "up", "sigma_3d", "realized_move", "atm", "atm_call", "atm_put")}
    details.update(prices_at=p.get("prices_at"), model=row.get("model"), width=row.get("width"), **(extra or {}))
    with db.begin() as conn:
        r = conn.execute(insert(ts_trades).values(
            underlying=u, trade_day=day, rule=rule, side=row.get("side"), mode=mode, status=status,
            entry_hour=entry_hour, expiry=datetime.fromisoformat(p["expiry"]) if p.get("expiry") else None,
            lots=row.get("lots") if held else None, spot=chk.get("spot"),
            expected_move=chk.get("expected_move"), iv_rv=chk.get("iv_rv"),
            legs=row.get("legs") or None, credit=row.get("credit"),
            max_loss_usd=row.get("max_loss_usd") if held else None,
            max_profit_usd=row.get("max_profit_usd") if held else None,
            fees_usd=row.get("fees_usd") if held else None,
            capital_usd=p.get("capital"), risk_usd=p.get("risk_usd"), note=note, details=details,
            opened_at=db.now_utc(), closed_at=None if held else db.now_utc()))
        return r.inserted_primary_key[0]


def _done_rules(u, day):
    with db.begin() as conn:
        return {r.rule for r in conn.execute(select(ts_trades.c.rule).where(
            ts_trades.c.underlying == u, ts_trades.c.trade_day == day)).all()}


def _enter(u, now):
    s = get_settings()
    if u not in s["coins"]:
        return
    start = now.replace(hour=ENTRY_HOUR, minute=0, second=0, microsecond=0)
    if not start + timedelta(seconds=ENTRY_DELAY_S) <= now < start + timedelta(minutes=WINDOW_MIN):
        return
    day = now.strftime("%Y-%m-%d")
    want = [r for r in tb.RULES if s.get(r) and r not in _done_rules(u, day)]
    if not want:
        return
    late = now >= start + timedelta(minutes=RETRY_MIN)
    try:
        p = plan(u, now)
    except Exception as e:      # a price not out yet, network: tried again on the next pass, then given up for today
        if not late:
            return
        p = {"expiry": start.replace(hour=EXPIRY_HOUR).isoformat(), "problems": [f"No usable prices: {e}"],
             "trades": []}
    rows = {t["rule"]: t for t in p.get("trades") or []}
    for r in want:
        row = rows.get(r)
        if row is None or p["problems"]:
            why = " ".join(p["problems"]) or "No plan for this spread."
            tid = _insert(u, day, r, "skipped", p, None, why)
            rm.log_decision(u, "TWIN_SPREADS_SKIP", f"Twin spreads {u} {tb.RULE_NAMES[r]} #{tid} skipped: {why}",
                            {"trade_id": tid}, strategy=STRATEGY)
            continue
        if row["status"] == "retry" and not late:
            continue
        if row["status"] != "ready":
            why = row.get("reason") or "No usable prices."
            tid = _insert(u, day, r, "skipped", p, row, why)
            rm.log_decision(u, "TWIN_SPREADS_SKIP", f"Twin spreads {u} {tb.RULE_NAMES[r]} #{tid} skipped: {why}",
                            {"trade_id": tid}, strategy=STRATEGY)
            continue
        _open(u, day, r, p, row)


def _place(u, day, r, p, row, note=None, entry_hour=ENTRY_HOUR, extra=None):
    """Open spread r (row, status ready) in the plan's mode. Paper: booked at the plan's prices. Live: a trade
    row "opening", then the real orders (live_options.open_trade), then "open" with the legs as filled (row's
    legs, credit, max loss / profit set to them), or "skipped" / "failed". (trade id, None) or (trade id, why it
    was not opened)."""
    if p.get("mode") != "live":
        return _insert(u, day, r, "open", p, row, note, entry_hour, extra), None
    tid = _insert(u, day, r, "opening", p, row, note, entry_hour, extra, mode="live")
    legs, why = lv.open_trade(ts_trades, tid, u, {
        "legs": row["legs"], "lots": row["lots"], "credit": row["credit"], "entry_fees": row.get("fees_usd"),
        "max_loss_usd": row.get("max_loss_usd"), "max_profit_usd": row.get("max_profit_usd")},
        STRATEGY, f"Twin spreads {u} {tb.RULE_NAMES[r]} #{tid}")
    if why:
        return tid, why
    with db.begin() as conn:
        t = conn.execute(select(ts_trades).where(ts_trades.c.id == tid)).first()
    row.update(legs=legs, credit=t.credit, max_loss_usd=t.max_loss_usd, max_profit_usd=t.max_profit_usd)
    return tid, None


def _open(u, day, r, p, row, note=None):
    """Open spread r of the plan p (status ready): paper or live (_place); (trade id, log text)."""
    tid, why = _place(u, day, r, p, row, note)
    name = f"Twin spreads {u} {tb.RULE_NAMES[r]} #{tid} ({p.get('mode') or 'paper'})"
    if why:
        text = f"{name} not opened: {why}"
        rm.log_decision(u, "TWIN_SPREADS_SKIP", text, {"trade_id": tid, "trade_now": bool(note)}, strategy=STRATEGY)
        return tid, text
    lo, sh = sorted(row["legs"], key=lambda l: l["action"] != "buy")
    text = (f"{name}: sold {row['side']} {sh['strike']:g} "
            f"@ {sh['price']}, bought {lo['strike']:g} @ {lo['price']}, {row['lots']} contracts, "
            f"max loss {row['max_loss_usd']:.2f} USD")
    rm.log_decision(u, "TWIN_SPREADS_OPEN", text,
                    {"trade_id": tid, "iv_rv": (p.get("checks") or {}).get("iv_rv"), "trade_now": bool(note)},
                    strategy=STRATEGY)
    return tid, text


def _entry_now(r, now, age):
    """Next trades -> Trade now (entry_now.py): the coin's next 10:00 UTC entry taken now, at the prices of now (the
    preview's: the latest perp candle and the live marks), with the entry's checks. The spreads that are ready open as
    that entry's trades (its trade day), so 10:00 does not take them again; a spread that is not ready opens nothing
    and is left to the 10:00 entry. (status, message, trade ids)."""
    import entry_now as en
    u, slot = r.underlying, en._utc(r.entry)
    s = get_settings()
    if not s["enabled"]:
        return "skipped", "Twin spreads is off: nothing was opened.", None
    if (r.mode or "paper") != s["mode"]:
        return "skipped", (f"Twin spreads is now {s['mode']}, the request was for {r.mode or 'paper'}: nothing "
                           f"was opened."), None
    if u not in s["coins"] or u not in tb.COINS:
        return "skipped", f"Twin spreads no longer trades {u}: nothing was opened.", None
    start = next_entry(now)
    if slot != start:
        return "skipped", (f"The {slot:%d %b %H:%M} UTC entry is no longer the next one (now {start:%d %b %H:%M} "
                           f"UTC): nothing was opened."), None
    if now >= start:
        return "skipped", f"The {start:%H:%M} UTC entry's window is open: it is taken as scheduled.", None
    day = start.strftime("%Y-%m-%d")
    want = [x for x in tb.RULES if s.get(x) and x not in _done_rules(u, day)]
    if not want:
        return "skipped", f"The {start:%d %b} spreads on {u} were already taken (or are switched off): nothing was opened.", None
    try:
        p = plan(u, now)
    except Exception as e:      # a price not out yet, network: tried again on the next pass
        raise en.Retry(f"no usable prices ({e}).")
    if p["problems"]:
        return "skipped", "Not opened - " + " ".join(p["problems"]), None
    if p.get("trade_day") != day:
        return "skipped", f"The plan is for {p.get('trade_day')}, not {day}: nothing was opened.", None
    rows = {t["rule"]: t for t in p.get("trades") or []}
    if age < en.WAIT_S and any((rows.get(x) or {}).get("status") == "retry" for x in want):
        raise en.Retry("no live bid/ask for one of the strikes.")
    ready = [x for x in want if (rows.get(x) or {}).get("status") == "ready"]
    left = [f"{tb.RULE_NAMES[x]}: {(rows.get(x) or {}).get('reason') or 'no plan for this spread.'}"
            for x in want if x not in ready]
    if not ready:
        return "skipped", "Not opened - " + " ".join(left), None
    who = f"by {r.requested_by}, " if r.requested_by else ""
    note = f"Trade now ({who}{now:%d %b %H:%M} UTC): the {start:%d %b %H:%M} UTC entry taken early."
    ids, texts = [], []
    for x in ready:
        tid, text = _open(u, day, x, p, rows[x], note)
        ids.append(tid)
        texts.append(text)
    msg = f"{note} " + " ".join(texts)
    if left:
        msg += f" Not opened (the {start:%H:%M} UTC entry still tries it): " + " ".join(left)
    with db.begin() as conn:
        got = {x.status for x in conn.execute(select(ts_trades.c.status).where(ts_trades.c.id.in_(ids))).all()}
    if "open" in got:
        return "done", msg, ids
    return ("failed" if "failed" in got else "skipped"), msg, ids


# ---------------------------------------------------------------- exit
def open_legs(t):
    """The legs not closed yet (a leg closed before expiry has its exit_price)."""
    return [l for l in t.legs or [] if "exit_price" not in l]


def _book(t, status, values, settle_price, note, exit_spot=None):
    """Close the trade: its open legs at values ({leg name: price per coin}; a leg closed earlier keeps its exit);
    books the P&L after fees_usd (the entry fees and those of legs closed before expiry). exit_spot: the coin
    price of a close before expiry, kept on the legs closed now."""
    cv = bt.CONTRACT_VALUE[t.underlying]
    pnl = 0.0
    legs = []
    for l in t.legs:
        if "exit_price" not in l:
            l = {**l, "exit_price": float(values[l["leg"]])}
            if exit_spot is not None:
                l["exit_spot"] = exit_spot
        x = float(l["exit_price"])
        pnl += (l["price"] - x if l["action"] == "sell" else x - l["price"]) * cv * t.lots
        legs.append(l)
    fees = float(t.fees_usd or 0.0)
    result = pnl - fees
    if t.mode == "live":                 # as filled: the live positions' P&L and fees (Delta's settlement included)
        result, fees = lv.totals(legs)
    with db.begin() as conn:
        n = conn.execute(update(ts_trades).where(ts_trades.c.id == t.id, ts_trades.c.status.in_(LIVE)).values(
            status=status, legs=legs, pnl_usd=result, fees_usd=fees, settle_price=settle_price, note=note,
            closed_at=db.now_utc())).rowcount
    _settle_try.pop(t.id, None)
    if n:
        rm.log_decision(t.underlying, "TWIN_SPREADS_DONE",
                        f"Twin spreads {t.underlying} {tb.RULE_NAMES.get(t.rule, t.rule)} #{t.id} {status}: "
                        f"P&L {result:.2f} USD", {"trade_id": t.id, "pnl": result}, strategy=STRATEGY)
    return result


def _intrinsic(l, px):
    return max((px - l["strike"]) * (1 if l["leg"].endswith("call") else -1), 0.0)


def _sync_live(t):
    """A live trade: its legs whose positions are no longer open (Delta's settlement, via
    options_trading.settle_expired, or closed on the Options page, by the kill switch or the liquidation guard)
    are booked at those positions' exit prices; all of them = the trade is done."""
    legs = open_legs(t)
    g = lv.gone(legs)
    if not g:
        return
    u = t.underlying
    if len(g) == len(legs):
        if all(x["expired"] for x in g.values()):
            itm = next((l for l in legs if g[l["leg"]]["price"] > 0), None)
            try:
                px = (icp.price_from_settled(itm["strike"], itm["leg"].split("_")[1], g[itm["leg"]]["price"])
                      if itm is not None else icp.index_settlement(u, int(_utc(t.expiry).timestamp())))
            except Exception:
                px = None
            note = f"{u} settled at {px:,.2f} (Delta's settlement)" if px else f"{u} expired (Delta's settlement)"
            _book(t, "expired", {n: x["price"] for n, x in g.items()}, px, note)
        else:
            spot = om.spot(u) or t.spot
            _book(t, "closed", {n: x["price"] for n, x in g.items()}, spot,
                  "Closed outside the strategy (Options page, kill switch or liquidation guard).")
        return
    new = [{**l, "exit_price": g[l["leg"]]["price"]} if l["leg"] in g and "exit_price" not in l else l
           for l in t.legs]
    note = ((t.note + " ") if t.note else "") + f"{', '.join(sorted(g))} closed outside the strategy."
    with db.begin() as conn:
        conn.execute(update(ts_trades).where(ts_trades.c.id == t.id, ts_trades.c.status.in_(LIVE)).values(
            legs=new, fees_usd=lv.totals(new)[1], note=note))


def _manage(t, now):
    """Settle an expired trade: Delta's own settlement value of each option; still not published
    SETTLE_WAIT_MIN after expiry, Delta's rule from its index. Live: from its positions (_sync_live)."""
    if t.mode == "live":
        return _sync_live(t)
    exp = _utc(t.expiry)
    if now < exp + timedelta(minutes=SETTLE_DELAY_MIN):
        return
    if time.time() - _settle_try.get(t.id, 0) < SETTLE_EVERY_S:
        return
    _settle_try[t.id] = time.time()
    u = t.underlying
    legs = open_legs(t)                  # a leg closed before expiry keeps its exit
    try:
        vals = {l["leg"]: icp.delta_settlement(l["symbol"]) for l in legs}
    except Exception:
        vals = {l["leg"]: None for l in legs}
    if legs and all(v is not None for v in vals.values()):
        itm = next((l for l in legs if vals[l["leg"]] > 0), None)
        if itm is not None:
            px = icp.price_from_settled(itm["strike"], itm["leg"].split("_")[1], vals[itm["leg"]])
        else:
            try:
                px = icp.index_settlement(u, int(exp.timestamp()))
            except Exception:
                px = None
        note = f"{u} settled at {px:,.2f} (Delta's settlement)" if px else f"{u} expired (Delta's settlement)"
        _book(t, "expired", vals, px, note)
        return
    if now < exp + timedelta(minutes=SETTLE_WAIT_MIN):
        return
    px = icp.index_settlement(u, int(exp.timestamp()))
    if px is None:
        raise NotReady("Delta's settlement and its index are not available yet.")
    _book(t, "expired", {l["leg"]: _intrinsic(l, px) for l in legs}, px,
          f"{u} settled at {px:,.2f} (Delta's rule from its index; its own settlement was not published)")


def _live_exits(t, names=None):
    """{leg name: live price to close at} of the open legs (or of names among them); ValueError when the sold
    option has no seller."""
    q = om.tickers(t.underlying)
    exits = {}
    for l in open_legs(t):
        if names is not None and l["leg"] not in names:
            continue
        x = (q.get(l["symbol"]) or {}).get("ask" if l["action"] == "sell" else "bid")
        if l["action"] == "sell" and not x:
            raise ValueError("No seller for the sold option right now - try again in a minute.")
        exits[l["leg"]] = x or 0.0
    return exits


def _open_trade(trade_id):
    with db.begin() as conn:
        t = conn.execute(select(ts_trades).where(ts_trades.c.id == trade_id)).first()
    if t is None:
        raise LookupError("Trade not found.")
    if t.status not in LIVE:
        raise ValueError("The trade is not open.")
    if datetime.now(timezone.utc) >= _utc(t.expiry):
        raise ValueError("The option has expired; the trade settles by itself within a few minutes.")
    return t


def _live_close(t, names, why, spot):
    """Live: real orders closing the legs `names` (live_options.close_legs, the sold leg first): {leg name: price}.
    When a leg could not be closed in full, the legs that were are saved with the trade and ValueError says what
    is still open."""
    got, err = lv.close_legs(t.legs, {n: None for n in names}, STRATEGY,
                             f"Twin spreads {t.underlying} #{t.id}: {why}")
    done = {n: r["price"] for n, r in got.items() if r["full"]}
    if err:
        if done:
            legs = [{**l, "exit_price": float(done[l["leg"]]), "exit_spot": spot}
                    if l["leg"] in done and "exit_price" not in l else l for l in t.legs]
            with db.begin() as conn:
                conn.execute(update(ts_trades).where(ts_trades.c.id == t.id, ts_trades.c.status.in_(LIVE)).values(
                    legs=legs, fees_usd=lv.totals(legs)[1]))
        msg = (f"Twin spreads {t.underlying} {tb.RULE_NAMES.get(t.rule, t.rule)} #{t.id} (live) {why}: could not "
               f"close every leg - {err}")
        rm.log_decision(t.underlying, "TWIN_SPREADS_ERROR", msg, {"trade_id": t.id}, strategy=STRATEGY)
        app_logger.log_error(STRATEGY, msg)
        raise ValueError(msg)
    return done


def close_trade(trade_id, why="Closed by hand"):
    """Close an open trade, every leg still open. Paper: at the live bid/ask (the bought option at its bid, the
    sold one at its ask); closing costs Delta's fee on each leg closed. Live: real orders (_live_close)."""
    t = _open_trade(trade_id)
    if t.mode == "live":
        spot = om.spot(t.underlying) or t.spot
        pnl = _book(t, "closed", _live_close(t, {l["leg"] for l in open_legs(t)}, why, spot), spot, why,
                    exit_spot=spot)
        return {"ok": True, "message": f"Twin spreads {t.underlying} {tb.RULE_NAMES.get(t.rule, t.rule)} #{t.id} "
                                       f"closed (live): P&L {pnl:.2f} USD"}
    exits = _live_exits(t)
    spot = om.spot(t.underlying) or t.spot
    cv = bt.CONTRACT_VALUE[t.underlying]
    close_fees = sum(bt.fee(spot, x, t.underlying) for x in exits.values()) * cv * t.lots
    with db.begin() as conn:
        conn.execute(update(ts_trades).where(ts_trades.c.id == t.id).values(
            fees_usd=float(t.fees_usd or 0.0) + close_fees))
        t = conn.execute(select(ts_trades).where(ts_trades.c.id == trade_id)).first()
    pnl = _book(t, "closed", exits, spot, why, exit_spot=spot)
    return {"ok": True, "message": f"Twin spreads {t.underlying} {tb.RULE_NAMES.get(t.rule, t.rule)} #{t.id} "
                                   f"closed (paper): P&L {pnl:.2f} USD"}


def close_legs(trade_id, names, why="Closed by hand"):
    """Close some legs of an open trade (paper: at the live bid/ask, each leg closed costs Delta's fee; live: real
    orders); the trade stays open with the others (the trade controls' close one side / one leg). Naming every
    leg still open closes the trade (close_trade)."""
    t = _open_trade(trade_id)
    still = {l["leg"] for l in open_legs(t)}
    names = set(names) & still
    if not names:
        raise ValueError("Those legs are already closed.")
    if names == still:
        return close_trade(trade_id, why)
    spot = om.spot(t.underlying) or t.spot
    exits = _live_close(t, names, why, spot) if t.mode == "live" else _live_exits(t, names)
    legs = [{**l, "exit_price": float(exits[l["leg"]]), "exit_spot": spot} if l["leg"] in exits else l
            for l in t.legs]
    if t.mode == "live":
        fees = lv.totals(legs)[1]
    else:
        cv = bt.CONTRACT_VALUE[t.underlying]
        fees = float(t.fees_usd or 0.0) + sum(bt.fee(spot, x, t.underlying) for x in exits.values()) * cv * t.lots
    text = ", ".join(f"{l['leg']} {l['strike']:g} @ {exits[l['leg']]:g}" for l in t.legs if l["leg"] in exits)
    note = ((t.note + " ") if t.note else "") + f"{why}: closed {text} at {t.underlying} {spot:,.2f}."
    with db.begin() as conn:
        n = conn.execute(update(ts_trades).where(ts_trades.c.id == t.id, ts_trades.c.status.in_(LIVE)).values(
            legs=legs, fees_usd=fees, note=note)).rowcount
    name = f"Twin spreads {t.underlying} {tb.RULE_NAMES.get(t.rule, t.rule)} #{t.id}"
    if n:
        rm.log_decision(t.underlying, "TWIN_SPREADS_ADJUST", f"{name}: {note}", {"trade_id": t.id, "legs": sorted(exits)},
                        strategy=STRATEGY)
    return {"ok": bool(n), "message": f"{name}: closed {text} ({t.mode}); the other leg stays open"}


# ---------------------------------------------------------------- roll
def _details(t):
    return dict(t.details) if isinstance(t.details, dict) else {}


def _save_roll(tid, st, live_only=True):
    """Keep the roll's state in the trade's details.roll (read again first: other writers keep their keys)."""
    with db.begin() as conn:
        r = conn.execute(select(ts_trades.c.details).where(ts_trades.c.id == tid)).first()
        det = dict(r.details) if r and isinstance(r.details, dict) else {}
        q = update(ts_trades).where(ts_trades.c.id == tid)
        if live_only:
            q = q.where(ts_trades.c.status.in_(LIVE))
        conn.execute(q.values(details={**det, "roll": st}))


def _hhmm(t):
    return datetime.fromtimestamp(t, timezone.utc).strftime("%H:%M")


def _roll_delta(t, typ, short, long_, tc, texp):
    """(coin mark price, sold option's |delta|) at the close tc, from the same candles the backtest reads (the
    coin's MARK price and both legs' marks of the candle closing at tc); None while one of them is missing."""
    got = bt._candles("MARK:" + bt.PERP[t.underlying], tc - 2 * BAR, tc).get(tc - BAR)
    ms, ml = _candle_mark(short["symbol"], tc), _candle_mark(long_["symbol"], tc)
    if not got or got <= 0 or ms is None or ml is None:
        return None
    S = float(got)
    return S, tb.sold_delta(typ, S, float(short["strike"]), (texp - tc) / tb.YEAR, ms)


def _roll_open(t, s, typ, hit):
    """Try the roll found at hit = {t: close, delta, spot}: ("rolled", new trade id, text), ("none", reason), or
    NotReady for a quote or price that may still come."""
    u = t.underlying
    exp = _utc(t.expiry)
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

    if t.mode == "live" and s.get("mode") != "live":
        return "none", "Twin spreads was switched to paper: no new live spread is opened."
    capital = _capital(s, t.mode, t.trade_day)
    old_short = next(l for l in t.legs if l["action"] == "sell")
    pk, why = tb.pick_roll(u, t.rule, typ, float(old_short["strike"]), S, (int(exp.timestamp()) - tc) / tb.YEAR,
                           price, s)
    if pk is None:
        if "at-the-money" in why:
            raise NotReady("The options' 5-minute prices at the roll are not out yet.")
        return "none", why
    ks, kl = pk["short"]["strike"], pk["long"]["strike"]
    qs, ql = listed[typ][ks], listed[typ][kl]
    bid, ask = qs.get("bid"), ql.get("ask")
    if not bid or not ask:
        raise NotReady("No live bid/ask for one of the new strikes.")
    width = abs(kl - ks)
    n = tb.spread_numbers(u, S, width, bid, ask, s, capital)
    if n["credit"] <= 0:
        return "none", "The new spread pays no credit at live prices."
    if n["lots"] < 1:
        return "none", "The risk per trade is too small for one contract."
    if t.mode == "live" and _short_of_balance(n):
        return "none", _short_of_balance(n)
    if t.mode == "live":                 # asked before the old spread is closed, so it is kept when the new one can't open
        why = lv.roll_conflict(t, [{"symbol": ql["symbol"], "action": "buy"}, {"symbol": qs["symbol"], "action": "sell"}],
                               n["lots"], STRATEGY)
        if why:
            return "none", f"The new spread can't be opened: {why}"
    ms, mlg = pk["short"]["mark"], pk["long"]["mark"]
    model = tb.spread_numbers(u, S, width, ms - bt.half_spread(u, ms), mlg + bt.half_spread(u, mlg), s, capital)
    side = "call" if typ == "C" else "put"
    why = (f"Rolled: the sold {side}'s delta was {dl:.3f} at the {_hhmm(tc)} UTC close (roll at "
           f"{float(s['roll_delta']):g}); a new trend spread was sold closer to the price")
    try:
        close_trade(t.id, why)
    except ValueError as e:
        if "No seller" in str(e):
            raise NotReady(str(e))
        return "none", f"The trade could not be closed: {e}"
    with db.begin() as conn:
        t2 = conn.execute(select(ts_trades).where(ts_trades.c.id == t.id)).first()
    if t2 is None or t2.status != "closed" or t2.note != why:
        return "none", "The trade was closed by something else first."
    row = {"side": side, "model": {"credit": model["credit"], "lots": model["lots"], "max_loss": model["max_loss"]},
           **n,
           "legs": [{"leg": f"long_{side}", "symbol": ql["symbol"], "strike": kl, "action": "buy", "price": ask,
                     "mark": mlg, "live_mark": ql.get("mark"), "contracts": n["lots"]},
                    {"leg": f"short_{side}", "symbol": qs["symbol"], "strike": ks, "action": "sell", "price": bid,
                     "mark": ms, "live_mark": qs.get("mark"), "delta": pk["short"]["delta"], "iv": pk["short"]["iv"],
                     "contracts": n["lots"]}]}
    p = {"checks": {"spot": S, "expected_move": pk["expected_move"], "iv_rv": None, "atm": pk["atm"]},
         "prices_at": datetime.fromtimestamp(tc, timezone.utc).isoformat(), "expiry": exp.isoformat(),
         "capital": capital, "risk_usd": tb.risk_for(s, u, capital), "mode": t.mode}
    day = t.trade_day if isinstance(t.trade_day, str) else str(t.trade_day)
    nid, err = _place(u, day, t.rule, p, row, f"Rolled from #{t.id} (its sold {side}'s delta {dl:.3f})",
                      entry_hour=datetime.fromtimestamp(tc, timezone.utc).hour,
                      extra={"roll_of": t.id, "rolled_at_delta": round(dl, 4)})
    name = f"Twin spreads {u} {tb.RULE_NAMES.get(t.rule, t.rule)} #{t.id} rolled ({t.mode}) at delta {dl:.3f}"
    if err:
        return "rolled", nid, f"{name} ({_hhmm(tc)} UTC close): closed, but the new spread #{nid} was not opened - {err}"
    sh = next(l for l in row["legs"] if l["action"] == "sell")
    lg = next(l for l in row["legs"] if l["action"] == "buy")
    text = (f"{name} ({_hhmm(tc)} UTC close) into #{nid}: sold {side} {ks:g} @ {sh['price']}, bought {kl:g} @ "
            f"{lg['price']}, {n['lots']} contracts, max loss {row['max_loss_usd']:.2f} USD")
    return "rolled", nid, text


def _roll(t, now):
    """The trend spread's roll (roll_delta; see the module notes): the sold option's delta at each 5-minute close
    from 11:00 to 11:25 UTC, two minutes after it; at the first one at or under roll_delta, one try at a new
    spread (_roll_open). Its state is kept in details.roll {checked, deltas, missed, hit, status, reason, to}."""
    s = get_settings()
    lim = float(s.get("roll_delta") or 0)
    if lim <= 0 or t.rule not in tb.ROLL_RULES or t.expiry is None:
        return
    det = _details(t)
    st = dict(det.get("roll") or {})
    if det.get("roll_of") or st.get("status") in ("rolled", "none"):
        return
    exp = _utc(t.expiry)
    texp = int(exp.timestamp())
    times = list(tb.roll_times(int(exp.replace(hour=0, minute=0, second=0, microsecond=0).timestamp())))
    nowt = now.timestamp()
    if nowt < times[0] + ENTRY_DELAY_S:
        return
    fill_by = texp - ROLL_FILL_BY_MIN * 60
    u = t.underlying

    def finish(status, reason, **kw):
        st.update(status=status, reason=reason, **kw)
        st.pop("hit", None) if status == "none" else None
        _save_roll(t.id, st, live_only=status != "rolled")
        if status == "none" and st.get("deltas"):
            rm.log_decision(u, "TWIN_SPREADS_ROLL", f"Twin spreads {u} {tb.RULE_NAMES.get(t.rule, t.rule)} #{t.id}: "
                            f"no roll - {reason}", {"trade_id": t.id, "roll": st}, strategy=STRATEGY)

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
            got = _roll_delta(t, typ, short, long_, tc, texp)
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
    rm.log_decision(u, "TWIN_SPREADS_ROLL", text, {"trade_id": t.id, "new_trade_id": nid, "roll": st},
                    strategy=STRATEGY)


# ---------------------------------------------------------------- loop / view
def run_pass(now=None):
    now = now or datetime.now(timezone.utc)
    with db.begin() as conn:
        rows = conn.execute(select(ts_trades).where(ts_trades.c.status.in_(LIVE))).all()
    on = get_settings()["enabled"]
    jobs = [(_manage, t, t.underlying) for t in rows]          # also when switched off: an open trade must still settle
    jobs += [(_roll, t, t.underlying) for t in rows] if on else []   # after the settlement look; the trend spread only
    jobs += [(_enter, u, u) for u in tb.COINS] if on else []
    for fn, x, u in jobs:                                      # one coin's error must not stop the other
        try:
            fn(x, now)
        except NotReady:
            pass
        except Exception as e:
            app_logger.log_error("twin_spreads", f"Twin spreads {u}: {e}", {"step": fn.__name__})
    try:                                                       # Next trades -> Trade now (entry_now.py)
        import entry_now as en
        en.process({"ts": _entry_now}, now)
    except Exception as e:
        app_logger.log_error("twin_spreads", f"Twin spreads Trade now: {e}")


def _loop():
    while True:
        try:
            run_pass()
        except Exception as e:
            try:
                app_logger.log_error("twin_spreads", f"Twin spreads pass failed: {e!r}")
            except Exception:
                pass
        time.sleep(CHECK_SECONDS)


def start():
    """Start the strategy's own background thread (once)."""
    if _thread["t"] is not None and _thread["t"].is_alive():
        return False
    t = threading.Thread(target=_loop, name="twin-spreads", daemon=True)
    _thread["t"] = t
    t.start()
    return True


def running():
    return _thread["t"] is not None and _thread["t"].is_alive()


def info():
    s = get_settings()
    with db.begin() as conn:
        rows = conn.execute(select(ts_trades).where(ts_trades.c.status.in_(LIVE + DONE))).all()
    done = [r for r in rows if r.status in DONE]
    pnls = [r.pnl_usd or 0.0 for r in done]
    wins = sum(1 for x in pnls if x > 0)
    # the results in % of the capital the first of these trades was sized from
    first = min((r for r in done if r.capital_usd), key=lambda r: r.id, default=None)
    return {
        "settings": s, "defaults": tb.DEFAULTS, "limits": tb.LIMITS, "mode": s["mode"], "coins": list(tb.COINS),
        "rules": [{"rule": r, "name": tb.RULE_NAMES[r]} for r in tb.RULES],
        "entry_hour_utc": ENTRY_HOUR, "expiry_hour_utc": EXPIRY_HOUR, "next_entry": next_entry().isoformat(),
        "roll_window_utc": [f"{tb.ROLL_FIRST // 3600:02d}:{tb.ROLL_FIRST % 3600 // 60:02d}",
                            f"{tb.ROLL_LAST // 3600:02d}:{tb.ROLL_LAST % 3600 // 60:02d}"],
        "running": running(),
        "open_trades": [{"id": r.id, "underlying": r.underlying, "rule": r.rule, "side": r.side, "lots": r.lots,
                         "spot": r.spot, "credit": r.credit, "legs": r.legs, "expiry": db.iso(r.expiry),
                         "max_loss_usd": r.max_loss_usd, "max_profit_usd": r.max_profit_usd,
                         "opened_at": db.iso(r.opened_at), "roll_of": _details(r).get("roll_of")}
                        for r in sorted(rows, key=lambda x: x.id) if r.status in LIVE],
        "stats": {"trades": len(pnls), "wins": wins, "pnl": round(sum(pnls), 2),
                  "win_rate": round(100 * wins / len(pnls), 1) if pnls else None,
                  "return_pct": round(100 * sum(pnls) / first.capital_usd, 1) if first is not None else None},
    }
