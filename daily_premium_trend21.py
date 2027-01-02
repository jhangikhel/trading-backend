"""
Daily Premium - 21:30 IST trend spread with a stop (paper or live)
==================================================================
One trade per coin (BTC, ETH) each evening, next to the same-day strategy
(daily_premium.py) and the overnight ETH trade (daily_premium_overnight.py):
  * 16:00 UTC (21:30 IST), on the option that expires the next day at
    12:00 UTC (17:30 IST).
  * Trend: price above its 24-hour average (perp 5-minute closes) = sell a put
    spread, otherwise sell a call spread.
  * Expected move from the at-the-money straddle: (call + put) / 0.8. Short
    strike the first one at least 1 x the move away, long strike the first one
    at least another 1.5 x the move further out (from 23 Dec 2026; before that
    0.65 x / 1 x, and 1 x / 1 x until 22 Dec 2026).
  * Take profit: closed when the profit if closed now reaches 70% of the credit
    (from 29 Dec 2026; 50% before. On $200, 2024 / 2025 / the last 12 months: return
    35% / 27% / 42% against 21% / 17% / 26%, largest drop 12.6% / 12.2% / 11.8%
    against 14.3% / 10.6% / 12.1%, about a fifth more stops).
  * Stop: when the open loss reaches 2 x the credit, the sold option is bought
    back and half of the bought option is sold; the other half is held to expiry
    (status "stop_hedge" until then, "stop_loss" once settled). Both are checked
    once per 5-minute candle, as in the test. Otherwise held to expiry.
  * Risk 10% of the strategy capital per trade, no $ cap (the test below used 30%:
    more profit, three times the drop).
  * Saturday size (setting saturday_x, 1.5 by default, 1 = off): on an option that
    expires on a Saturday (UTC) the risk-based contracts are multiplied by it, before
    the caps. Prices move less from Friday evening to Saturday. From $1,000, 2025 / the last
    12 months: profit $273 / $376 -> $314 / $579, largest drop 12.9% / 14.1% -> 13.2% / 13.0%;
    2024, not used to pick it: about 22% more profit with a smaller drop.
  * 2x after 3 losses (loss_double, setting double_after_losses, off by
    default): when a coin's last 3 trades in this mode all lost, its next 2
    trades take 2x the contracts (BTC and ETH apart), then 1x again; the caps
    (max loss per trade, max contracts) are kept.

Rules = the variant ("tr", 1.0, 1.5, None, None, 0.5, 2.0) at hour -8 of
research/dp_condor_fly.py. In the test at 30% risk, compounding from $1,000 with no
cap: win rate 84% (2025) / 86% (2026), return +90% / +161%, largest drop 31% / 28%
(closing the whole spread at the stop: +70% / +152%, drop 27% / 26%).

Paper or live (the "mode" setting, Strategy control; going live needs the
phrase SELL OPTIONS and a saved exchange API key). The trade is kept in
dp_trades (strategy="trend2130"). Paper: fills are the live bid/ask, no order is
sent. Live (live_options.py): both legs are real orders (bought leg first; one
that does not fill in full undoes the other - the trade is "failed"), never on
an option that already has an open live position; sized from the live balance;
the take profit, the stop (the sold option bought back, half of the bought one
sold) and every close are real orders, and the P&L and fees are the live
positions' (the half held after the stop counts at zero until Delta settles
it). Delta settles the options (options_trading.settle_expired); a leg closed
outside the strategy (Options page, kill switch, liquidation guard) is booked
at that position's exit price and the rest held to expiry. A trade keeps the
mode it opened in.
"""
from datetime import datetime, timedelta, timezone

from sqlalchemy import insert, select, update

import app_logger
import daily_premium_bt as bt
import db
import live_options as lv
import loss_double as ld
import options_market as om
import risk_manager as rm
from daily_premium_overnight import NotReady, _capital
from db import dp_settings, dp_trades

STRATEGY = "trend2130"
COINS = ("BTC", "ETH")
ENTRY_HOUR = 16          # UTC = 21:30 IST
EXPIRY_HOUR = 12
WINDOW_MIN = 30
RETRY_MIN = 20           # keep trying this long when a quote is missing
SETTLE_DELAY_MIN = 6     # let the last 5-minute candle finish
K, W, STOP_X, TP_X = 1.0, 1.5, 2.0, 0.7   # short strike, width (x expected move); stop, take profit (x credit)
KEEP = 0.5               # share of the bought option held to expiry after the stop
SETTINGS_ID = 3          # dp_settings row (1 = same-day strategy, 2 = overnight ETH trade)
DEFAULTS = {"enabled": True, "risk_pct": 10.0, "max_loss_usd": None, "max_lots": 1000,
            "saturday_x": 1.5,   # x the contracts on options expiring on a Saturday; 1 = off
            "mode": "paper",     # paper / live (Strategy control)
            "double_after_losses": False}   # 2x after 3 losses (loss_double), per coin: off by default
DOUBLE_V = 2             # stored with the settings; older ones (2x on by default, 2026-12-28) take 2x off once
SIZE_RULES = 2           # 2: sized as a % of the capital only (risk_pct 10, no $ cap)
SOURCE = lv.SOURCES["trend2130"]   # the live orders' source
DONE = ("expired", "take_profit", "stop_loss", "closed")
LIVE = ("open", "stop_hedge")   # stop_hedge = stopped, part of the bought option still held to expiry

_checked = {}            # {trade id: 5-minute candle of the last stop check}


# ---------------------------------------------------------------- settings
def _load():
    with db.begin() as conn:
        row = conn.execute(select(dp_settings.c.settings).where(dp_settings.c.id == SETTINGS_ID)).first()
    d = row.settings if row and isinstance(row.settings, dict) else {}
    if int(d.get("size_rules") or 1) < SIZE_RULES:      # older saved sizes take the new % defaults, once
        d = {k: v for k, v in d.items() if k not in ("risk_pct", "max_loss_usd")}
    s = {k: d.get(k, v) for k, v in DEFAULTS.items()}
    if d.get("double_v") != DOUBLE_V:   # saved while 2x was on by default: switched off once
        s["double_after_losses"] = DEFAULTS["double_after_losses"]
    if s["mode"] not in lv.MODES:
        s["mode"] = "paper"
    return s, row is not None


def get_settings():
    return _load()[0]


def save_settings(updates):
    """mode: paper / live - going live needs updates["phrase"] and a saved API key (live_options.check_mode)."""
    s, exists = _load()
    cur = dict(s)
    if updates.get("mode") is not None:
        s["mode"] = lv.clean_mode(updates["mode"])
    if updates.get("enabled") is not None:
        s["enabled"] = bool(updates["enabled"])
    if updates.get("risk_pct") is not None:
        v = float(updates["risk_pct"])
        if not 0.5 <= v <= 50:
            raise ValueError("Risk per trade must be between 0.5% and 50%.")
        s["risk_pct"] = v
    if "max_loss_usd" in updates:
        v = updates["max_loss_usd"]
        if v is not None and float(v) < 10:
            raise ValueError("Max loss per trade must be at least $10 (or empty for no limit).")
        s["max_loss_usd"] = None if v is None else float(v)
    if updates.get("saturday_x") is not None:
        v = float(updates["saturday_x"])
        if not 1 <= v <= 3:
            raise ValueError("Saturday size must be between 1 (off) and 3.")
        s["saturday_x"] = v
    if updates.get("double_after_losses") is not None:
        s["double_after_losses"] = bool(updates["double_after_losses"])
    lv.check_mode(cur, s, updates.get("phrase"))
    with db.begin() as conn:
        if exists:
            conn.execute(update(dp_settings).where(dp_settings.c.id == SETTINGS_ID).values(
                settings={**s, "double_v": DOUBLE_V, "size_rules": SIZE_RULES}, updated_at=db.now_utc()))
        else:
            conn.execute(insert(dp_settings).values(id=SETTINGS_ID, settings={**s, "double_v": DOUBLE_V, "size_rules": SIZE_RULES}, updated_at=db.now_utc()))
    rm.log_decision("BTC/ETH", "DAILY_PREMIUM_SETTINGS", f"21:30 trend spread settings: {s}", s, strategy="daily_premium")
    return s


# ---------------------------------------------------------------- the rules
def next_entry(now=None):
    now = now or datetime.now(timezone.utc)
    t = now.replace(hour=ENTRY_HOUR, minute=0, second=0, microsecond=0)
    return t if now < t + timedelta(minutes=WINDOW_MIN) else t + timedelta(days=1)


def trend(u, now):
    """(price, average of the 24 hours before the current candle) from the perp's 5-minute closes."""
    bar = int(now.timestamp()) // bt.BAR * bt.BAR
    closes = bt._candles(bt.PERP[u], bar - 86400, bar + bt.BAR)
    before = [v for t, v in closes.items() if bar - 86400 <= t < bar]
    if len(before) < 144:
        raise NotReady("Not enough price history for the 24-hour average.")
    px = closes.get(bar) or closes[max(closes)]
    return px, sum(before) / len(before)


def pick(u, spot, avg, calls, puts):
    """({type, short, long, em}, None) from {strike: mark} of calls and puts, or (None, reason)."""
    both = set(calls) & set(puts)
    atm = min(both, key=lambda k: abs(k - spot)) if both else None
    if atm is None or abs(atm - spot) > 0.02 * spot:
        return None, "No at-the-money options have a price."
    em = (calls[atm] + puts[atm]) / 0.8
    typ, dr, marks = ("put", -1, puts) if spot > avg else ("call", 1, calls)
    beyond = lambda x: min((k for k in marks if (k - x) * dr >= 0), key=lambda k: abs(k - x), default=None)
    short = beyond(spot + dr * K * em)
    long = beyond(short + dr * max(bt.STEP[u], W * em)) if short is not None else None
    if long is None:
        return None, "The strikes for this distance are not listed."
    return {"type": typ, "short": short, "long": long, "em": em}, None


def open_loss(u, legs, credit, spot0, marks, spot):
    """Loss per coin (after spread and fees, as in the test) when closing at these marks. legs: dp_trades legs."""
    cost = fees = 0.0
    for l in legs:
        m = marks[l["symbol"]]
        h = bt.half_spread(u, m)
        cost += m + h if l["action"] == "sell" else -max(m - h, 0.0)
        fees += bt.fee(spot0, l["price"], u) + bt.fee(spot, m, u)
    return cost + fees - credit


# ---------------------------------------------------------------- the plan
def _lots_cap(s):
    return int(s["max_lots"])


def size_up(s, day):
    """x the risk-based contracts of a trade whose option expires on `day` (datetime): saturday_x on a Saturday, else 1."""
    return float(s.get("saturday_x") or 1) if day.weekday() == 5 else 1.0


def double_now(u, s):
    """2x after 3 losses (loss_double): True when coin u's next trade takes 2x the contracts, from the coin's
    earlier trades in the settings' mode (a trade still held after its stop, stop_hedge, is not settled yet)."""
    if not s.get("double_after_losses"):
        return False
    T = dp_trades
    with db.begin() as conn:
        rows = conn.execute(select(T.c.lots, T.c.status, T.c.pnl_usd, T.c.loss_double).where(
            T.c.strategy == STRATEGY, T.c.underlying == u, T.c.mode == (s.get("mode") or "paper"),
            T.c.entry_hour == ENTRY_HOUR, T.c.lots >= 1, T.c.status.in_(DONE + LIVE + ("opening",)))
            .order_by(T.c.opened_at.desc(), T.c.id.desc()).limit(20)).all()
    return ld.next_doubled(ld.live_history(rows[::-1], DONE))


def plan(u, now=None):
    """The next (or current) evening's trade at live prices. Places nothing. 2x after 3 losses (double_now): 2x
    the risk-based contracts before the caps (loss_double, lots_1x and double_note in the plan)."""
    if u not in COINS:
        raise ValueError(f"Coin must be one of {', '.join(COINS)}.")
    now = now or datetime.now(timezone.utc)
    entry = next_entry(now)
    exp = (entry + timedelta(days=1)).replace(hour=EXPIRY_HOUR)
    s = get_settings()
    p = {"underlying": u, "entry_time": entry.isoformat(), "trade_day": exp.strftime("%Y-%m-%d"),
         "expiry": exp.isoformat(), "estimate": now < entry, "problems": [], "legs": [], "mode": s["mode"]}
    iso = next((e["expiry"] for e in om.expiries(u)
                if datetime.fromisoformat(e["expiry"].replace("Z", "+00:00")) == exp), None)
    if iso is None:
        p["problems"].append(f"The next day's {u} options are not listed yet.")
        return p
    px, avg = trend(u, now)
    ch = om.chain(u, iso)
    spot = ch["spot"] or px
    side = {t: {r["strike"]: r[t] for r in ch["rows"] if r[t] and r[t].get("mark")} for t in ("call", "put")}
    got, why = pick(u, spot, avg, *({k: q["mark"] for k, q in side[t].items()} for t in ("call", "put")))
    p.update(spot=spot, average=avg)
    if got is None:
        p["problems"].append(why)
        return p
    typ, k1, k2 = got["type"], got["short"], got["long"]
    p.update(expected_move=got["em"], side=typ)
    bid, ask = side[typ][k1].get("bid"), side[typ][k2].get("ask")
    if not bid or not ask:
        raise NotReady("No live bid/ask for one of the strikes.")
    cv = bt.CONTRACT_VALUE[u]
    credit, width = bid - ask, abs(k2 - k1)
    fee1 = bt.fee(spot, bid, u) + bt.fee(spot, ask, u)
    if credit <= 0 or width <= credit - fee1:
        p["problems"].append("No usable credit at live prices.")
        return p
    loss1 = (width - credit + fee1) * cv
    capital = p["capital"] = _capital(s["mode"], p["trade_day"], STRATEGY)       # stored with the trade (capital_usd)
    if capital is None:
        raise NotReady("The live balance could not be read.")
    up = size_up(s, exp)
    lots_1x = int(int(capital * float(s["risk_pct"]) / 100 / loss1) * up)
    if up != 1:
        p["size_note"] = f"Saturday expiry: {up:g}x the contracts."
    double = double_now(u, s)
    lots = lots_1x * ld.FACTOR if double else lots_1x
    cap = _lots_cap(s)
    if s["max_loss_usd"]:
        cap = min(cap, int(float(s["max_loss_usd"]) / loss1))
    lots, lots_1x = max(0, min(lots, cap)), max(0, min(lots_1x, cap))
    if lots < 1:
        p["problems"].append("The capital is too small for one contract.")
    elif double:
        p.update(loss_double=True, lots_1x=lots_1x, double_note=ld.lots_note(lots, lots_1x))
    p.update(lots=lots, credit=credit, width=width, entry_fees=fee1 * cv * lots, max_loss_usd=loss1 * lots,
             max_profit_usd=(credit - fee1) * cv * lots, stop_loss_usd=STOP_X * credit * cv * lots,
             take_profit_usd=TP_X * credit * cv * lots,
             legs=[{"leg": f"long_{typ}", "symbol": side[typ][k2]["symbol"], "strike": k2, "action": "buy",
                    "contracts": lots, "price": ask},
                   {"leg": f"short_{typ}", "symbol": side[typ][k1]["symbol"], "strike": k1, "action": "sell",
                    "contracts": lots, "price": bid}])
    return p


# ---------------------------------------------------------------- entry
def _insert(u, day, status, p, note=None, mode="paper"):
    with db.begin() as conn:
        r = conn.execute(insert(dp_trades).values(
            underlying=u, trade_day=day, entry_hour=ENTRY_HOUR, mode=mode, status=status, strategy=STRATEGY,
            expiry=datetime.fromisoformat(p["expiry"]) if p.get("expiry") else None,
            lots=p.get("lots"), spot=p.get("spot"), expected_move=p.get("expected_move"),
            legs=p.get("legs") or None, credit=p.get("credit"), max_loss_usd=p.get("max_loss_usd"),
            max_profit_usd=p.get("max_profit_usd"), fees_usd=p.get("entry_fees"), capital_usd=p.get("capital"),
            note=" ".join(x for x in (note, p.get("size_note"), p.get("double_note")) if x) or None, opened_at=db.now_utc(),
            closed_at=None if status in ("open", "opening") else db.now_utc(),
            loss_double=True if p.get("loss_double") else None))
        return r.inserted_primary_key[0]


def _enter(u, now):
    start = now.replace(hour=ENTRY_HOUR, minute=0, second=0, microsecond=0)
    if not start <= now < start + timedelta(minutes=WINDOW_MIN):
        return
    day = (now + timedelta(days=1)).strftime("%Y-%m-%d")
    with db.begin() as conn:
        if conn.execute(select(dp_trades.c.id).where(dp_trades.c.strategy == STRATEGY, dp_trades.c.underlying == u,
                                                     dp_trades.c.trade_day == day)).first():
            return
    try:
        p = plan(u, now)
    except Exception as e:     # missing quote, network: try again on the next pass, then give up for tonight
        if now < start + timedelta(minutes=RETRY_MIN):
            return
        p = {"problems": [f"No usable prices: {e}"]}
    if p["problems"]:
        note = " ".join(p["problems"])
        tid = _insert(u, day, "skipped", {k: p.get(k) for k in ("expiry", "spot", "expected_move")}, note)
        rm.log_decision(u, "DAILY_PREMIUM_SKIP", f"21:30 {u} trend spread #{tid} skipped: {note}", None,
                        strategy="daily_premium")
        return
    _open(u, day, p, now)


def _open(u, day, p, now, note=None):
    """Open the plan p (no problems) as the coin's trade of `day`. Paper: booked at the plan's prices. Live: a row
    "opening", then the real orders (live_options.open_trade): "open" with the legs as filled, or "skipped" /
    "failed" with the reason in its note. (trade id, log text)."""
    mode = p.get("mode") or "paper"
    if mode == "live":
        tid = _insert(u, day, "opening", p, note, mode="live")
        legs, why = lv.open_trade(dp_trades, tid, u, p, SOURCE, f"21:30 {u} trend spread #{tid}")
        if why:
            text = f"21:30 {u} trend spread #{tid} (live) not opened: {why}"
            rm.log_decision(u, "DAILY_PREMIUM_SKIP", text, {"trade_id": tid, "trade_now": bool(note)},
                            strategy="daily_premium")
            return tid, text
        with db.begin() as conn:
            t = conn.execute(select(dp_trades).where(dp_trades.c.id == tid)).first()
        p = {**p, "legs": legs, "max_loss_usd": t.max_loss_usd}
    else:
        tid = _insert(u, day, "open", p, note)
    _checked[tid] = int(now.timestamp()) // bt.BAR      # first stop check on the next candle
    lo, sh = p["legs"]
    text = (f"21:30 {u} trend spread #{tid} ({mode}): sold {p['side']} {sh['strike']:g} @ {sh['price']}, bought "
            f"{lo['strike']:g} @ {lo['price']}, {p['lots']} contracts, max loss {p['max_loss_usd']:.2f} USD")
    rm.log_decision(u, "DAILY_PREMIUM_OPEN", text, {"trade_id": tid, "capital": p.get("capital"),
                                                    "trade_now": bool(note)}, strategy="daily_premium")
    return tid, text


def _entry_now(r, now, age):
    """Next trades -> Trade now (entry_now.py): the coin's next 16:00 UTC entry taken now, at the prices of now (the
    preview's), with the entry's checks; booked as that entry's trade, so it is not taken again at its time.
    (status, message, trade ids)."""
    import entry_now as en
    u, slot = r.underlying, en._utc(r.entry)
    s = get_settings()
    if not s["enabled"]:
        return "skipped", "DP Trend 21:30 is off: nothing was opened.", None
    if (r.mode or "paper") != s["mode"]:
        return "skipped", (f"DP Trend 21:30 is now {s['mode']}, the request was for {r.mode or 'paper'}: nothing "
                           f"was opened."), None
    if u not in COINS:
        return "skipped", f"DP Trend 21:30 does not trade {u}: nothing was opened.", None
    start = next_entry(now)
    if slot != start:
        return "skipped", (f"The {slot:%d %b %H:%M} UTC entry is no longer the next one (now {start:%d %b %H:%M} "
                           f"UTC): nothing was opened."), None
    if now >= start:
        return "skipped", f"The {start:%H:%M} UTC entry's window is open: it is taken as scheduled.", None
    day = (start + timedelta(days=1)).strftime("%Y-%m-%d")
    with db.begin() as conn:
        seen = conn.execute(select(dp_trades.c.id).where(dp_trades.c.strategy == STRATEGY, dp_trades.c.underlying == u,
                                                         dp_trades.c.trade_day == day)).first()
    if seen is not None:
        return "skipped", f"The {start:%d %b} entry on {u} was already taken (#{seen.id}): nothing was opened.", None
    try:
        p = plan(u, now)
    except Exception as e:     # missing quote, network: tried again on the next pass
        raise en.Retry(f"no usable prices ({e}).")
    if p["problems"]:
        return "skipped", "Not opened - " + " ".join(p["problems"]), None
    if p.get("trade_day") != day:
        return "skipped", f"The plan is for {p.get('trade_day')}, not {day}: nothing was opened.", None
    who = f"by {r.requested_by}, " if r.requested_by else ""
    note = f"Trade now ({who}{now:%d %b %H:%M} UTC): the {start:%d %b %H:%M} UTC entry taken early."
    tid, text = _open(u, day, p, now, note)
    return lv.entry_status(dp_trades, [tid]), f"{note} {text}", [tid]


# ---------------------------------------------------------------- exit
def _utc(d):
    return d.replace(tzinfo=timezone.utc) if d.tzinfo is None else d


def _left(l, lots):
    """Contracts of a leg not closed yet."""
    return lots - sum(n for n, _, _ in l.get("exits") or [])


def _finish(t, status, spot, exits, note=None, keep=None):
    """Close what is left of each leg at exits ({leg name: price}), except keep ({leg name: contracts}), which stays
    open (status "stop_hedge" until it is settled). Books P&L and fees of the entry and of every exit.
    Each leg records its exits as [[contracts, price, spot], ...]; exit_price is their average once the leg is closed."""
    keep = keep or {}
    u, lots = t.underlying, t.lots
    cv = bt.CONTRACT_VALUE[u]
    pnl = fees = held = 0.0
    legs = []
    for l in t.legs:
        parts = [list(x) for x in l.get("exits") or []]
        left = _left(l, lots)
        n = left - keep.get(l["leg"], 0)
        if n > 0:
            parts.append([n, float(exits[l["leg"]]), spot])
        fees += bt.fee(t.spot, l["price"], u) * cv * lots
        for k, x, s in parts:
            pnl += (l["price"] - x if l["action"] == "sell" else x - l["price"]) * cv * k
            fees += bt.fee(s, x, u) * cv * k
        still = left - max(n, 0)
        held += still * l["price"] * cv * (1 if l["action"] == "buy" else -1)   # premium of what is still open
        nl = {**l, "exits": parts}
        if still == 0:
            nl["exit_price"] = sum(k * x for k, x, _ in parts) / lots
        legs.append(nl)
    result = pnl - fees - held          # held options counted at zero until they are settled
    if t.mode == "live":                # as filled: the live positions' P&L and fees, less what is still held
        pnl, fees = lv.totals(legs)
        result = pnl - held
    with db.begin() as conn:
        n = conn.execute(update(dp_trades).where(dp_trades.c.id == t.id, dp_trades.c.status.in_(LIVE)).values(
            status=status, legs=legs, pnl_usd=result, fees_usd=fees, note=note,
            closed_at=None if status == "stop_hedge" else db.now_utc())).rowcount
    _checked.pop(t.id, None)
    if n:
        what = "stopped, part of the bought option held to expiry" if status == "stop_hedge" else status
        rm.log_decision(u, "DAILY_PREMIUM_DONE", f"21:30 {u} trend spread #{t.id} {what}: P&L {result:.2f} USD",
                        {"trade_id": t.id, "pnl": result}, strategy="daily_premium")
    return result


def settle_price(u, expiry):
    """Average price of the last 30 minutes before expiry."""
    t = int(expiry.timestamp())
    px = [v for k, v in bt._candles(bt.PERP[u], t - 1800, t).items() if t - 1800 <= k < t]
    if len(px) < 4:
        raise NotReady("Settlement prices are not available yet.")
    return sum(px) / len(px)


def _live_exits(t):
    """{leg name: live price to close at}; ValueError when the sold option has no seller."""
    q = om.tickers(t.underlying)
    exits = {}
    for l in t.legs:
        if _left(l, t.lots) <= 0:
            continue
        x = (q.get(l["symbol"]) or {}).get("ask" if l["action"] == "sell" else "bid")
        if l["action"] == "sell" and not x:
            raise ValueError("No seller for the sold option right now - try again in a minute.")
        exits[l["leg"]] = x or 0.0
    return exits


def _exits_now(t, why, keep=None):
    """{leg name: price} to close what is left of each leg, except keep ({leg name: contracts held}). Paper: the live
    bid/ask (_live_exits). Live: real orders (live_options.close_legs, the sold leg first); when one could not be
    closed in full, what was closed is saved with the trade (its exits) and ValueError says what is still open."""
    if t.mode != "live":
        return _live_exits(t)
    keep = keep or {}
    want = {l["leg"]: _left(l, t.lots) - keep.get(l["leg"], 0) for l in t.legs}
    want = {n: k for n, k in want.items() if k > 0}
    if not want:
        return {}
    got, err = lv.close_legs(t.legs, want, SOURCE, f"21:30 {t.underlying} trend spread #{t.id}: {why}")
    if err:
        spot = om.spot(t.underlying) or t.spot
        legs = []
        for l in t.legs:
            r = got.get(l["leg"])
            if r and r["contracts"]:
                parts = [list(x) for x in l.get("exits") or []] + [[int(r["contracts"]), float(r["price"]), spot]]
                l = {**l, "exits": parts}
                if _left(l, t.lots) <= 0:
                    l["exit_price"] = sum(k * x for k, x, _ in parts) / t.lots
            legs.append(l)
        with db.begin() as conn:
            conn.execute(update(dp_trades).where(dp_trades.c.id == t.id, dp_trades.c.status.in_(LIVE)).values(
                legs=legs, fees_usd=lv.totals(legs)[1]))
        msg = f"21:30 {t.underlying} trend spread #{t.id} (live) {why}: could not close every leg - {err}"
        rm.log_decision(t.underlying, "DAILY_PREMIUM_ERROR", msg, {"trade_id": t.id}, strategy="daily_premium")
        app_logger.log_error("daily_premium", msg)
        raise ValueError(msg)
    return {n: r["price"] for n, r in got.items()}


def _sync_live(t):
    """A live trade: its legs whose positions are no longer open (Delta's settlement, via
    options_trading.settle_expired, or closed on the Options page, by the kill switch or the liquidation guard)
    are booked at those positions' exit prices: all of them = the trade is done; some = the rest is held to
    expiry (stop_hedge, as closing one leg by hand). The trade as it is now, or None when it changed."""
    legs = [l for l in t.legs if _left(l, t.lots) > 0]
    g = lv.gone(legs)
    if not g:
        return t
    u = t.underlying
    spot = om.spot(u) or t.spot
    prices = {n: x["price"] for n, x in g.items()}
    before = f"{t.note} " if t.note and t.status == "stop_hedge" else ""
    if len(g) == len(legs):
        expired = all(x["expired"] for x in g.values())
        status = "stop_loss" if t.status == "stop_hedge" else "expired" if expired else "closed"
        _finish(t, status, spot, prices, before + (f"{u} settled (Delta's settlement)" if expired else
                "Closed outside the strategy (Options page, kill switch or liquidation guard)."))
        return None
    keep = {l["leg"]: _left(l, t.lots) for l in legs if l["leg"] not in g}
    _finish(t, "stop_hedge", spot, prices, ((t.note + " ") if t.note else "") +
            f"{', '.join(sorted(g))} closed outside the strategy; the rest is held to expiry.", keep=keep)
    return None


def _manage(t, now):
    """Settle an expired trade, or check the take profit and the stop of a running one. Live: first booked from its
    positions (_sync_live); after expiry Delta settles it."""
    u, exp = t.underlying, _utc(t.expiry)
    if t.mode == "live":
        t = _sync_live(t)
        if t is None or now >= exp:
            return
    if now >= exp:
        if now < exp + timedelta(minutes=SETTLE_DELAY_MIN):
            return
        px = settle_price(u, exp)
        hedge = t.status == "stop_hedge"
        _finish(t, "stop_loss" if hedge else "expired", px,
                {l["leg"]: max((px - l["strike"]) * (1 if l["leg"].endswith("call") else -1), 0.0) for l in t.legs},
                (f"{t.note} " if hedge and t.note else "") + f"{u} settled at {px:,.2f}")
        return
    if t.status == "stop_hedge":
        return                        # the rest of the bought option is held to expiry
    bar = int(now.timestamp()) // bt.BAR
    if _checked.get(t.id) == bar:
        return
    q = om.tickers(u)
    marks = {l["symbol"]: (q.get(l["symbol"]) or {}).get("mark") for l in t.legs}
    if any(m is None for m in marks.values()):
        return                        # tried again on the next pass
    spot = om.spot(u)
    loss = open_loss(u, t.legs, t.credit, t.spot, marks, spot)
    if -loss >= TP_X * t.credit:
        why = f"Take profit: the profit reached {TP_X:.0%} of the credit received"
        _finish(t, "take_profit", spot, _exits_now(t, why), why)
    elif loss >= STOP_X * t.credit:
        long = next(l for l in t.legs if l["action"] == "buy")
        kept = round(t.lots * KEEP)
        keep = {long["leg"]: kept}
        why = (f"Stop-loss: the open loss reached {STOP_X:g} x the credit received; sold option bought back, "
               f"{t.lots - kept} of {t.lots} bought options sold, {kept} held to expiry")
        _finish(t, "stop_hedge" if kept else "stop_loss", spot, _exits_now(t, why, keep), why, keep=keep)
    _checked[t.id] = bar


def close_trade(t, why="manual"):
    """Close an open trade (paper: at the live bid/ask; live: real orders). t = its dp_trades row."""
    if datetime.now(timezone.utc) >= _utc(t.expiry):
        raise ValueError("The option has expired; the trade settles by itself within a few minutes.")
    pnl = _finish(t, "closed", om.spot(t.underlying) or t.spot, _exits_now(t, why), why)
    return {"ok": True, "message": f"21:30 {t.underlying} trend spread #{t.id} closed ({t.mode or 'paper'}): "
                                   f"P&L {pnl:.2f} USD"}


# ---------------------------------------------------------------- loop / view
def run_pass(now=None):
    now = now or datetime.now(timezone.utc)
    with db.begin() as conn:
        rows = conn.execute(select(dp_trades).where(dp_trades.c.strategy == STRATEGY, dp_trades.c.status.in_(LIVE))).all()
    on = get_settings()["enabled"]
    jobs = [(_manage, t, t.underlying) for t in rows]          # also when switched off: an open trade must still finish
    jobs += [(_enter, u, u) for u in COINS] if on else []
    for fn, x, u in jobs:                                      # one coin's error must not stop the other
        try:
            fn(x, now)
        except Exception as e:
            app_logger.log_error("daily_premium", f"21:30 {u} trend spread: {e}", {"step": fn.__name__})
    import entry_now as en                                     # Next trades -> Trade now
    en.process({"trend2130": _entry_now}, now)


def info():
    with db.begin() as conn:
        rows = conn.execute(select(dp_trades).where(dp_trades.c.strategy == STRATEGY)).all()
    pnls = [r.pnl_usd or 0 for r in rows if r.status in DONE]
    wins = sum(1 for x in pnls if x > 0)
    s = get_settings()
    return {"settings": s, "mode": s["mode"], "rules": {"short_x_move": K, "width_x_move": W,
            "take_profit_pct_of_credit": TP_X * 100, "stop_loss_x_credit": STOP_X, "kept_after_stop": KEEP}, "coins": list(COINS), "next_entry": next_entry().isoformat(),
            "open_trades": [{"id": r.id, "underlying": r.underlying, "status": r.status, "note": r.note,
                             "held": {l["leg"]: _left(l, r.lots) for l in r.legs} if r.status == "stop_hedge" else None,
                             "lots": r.lots, "spot": r.spot, "credit": r.credit, "loss_double": bool(r.loss_double),
                             "legs": r.legs, "max_loss_usd": r.max_loss_usd, "max_profit_usd": r.max_profit_usd,
                             "stop_loss_usd": STOP_X * r.credit * bt.CONTRACT_VALUE[r.underlying] * r.lots,
                             "take_profit_usd": TP_X * r.credit * bt.CONTRACT_VALUE[r.underlying] * r.lots}
                            for r in rows if r.status in LIVE],
            "stats": {"trades": len(pnls), "wins": wins, "pnl": round(sum(pnls), 2),
                      "win_rate": round(100 * wins / len(pnls), 1) if pnls else None}}
