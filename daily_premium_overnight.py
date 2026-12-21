"""
Daily Premium - overnight ETH call spread (PAPER ONLY)
======================================================
One extra trade a day next to the same-day strategy (daily_premium.py):
  * 17:00 UTC (22:30 IST): sell an ETH call spread on the option that expires
    the next day at 12:00 UTC (17:30 IST), about 19 hours later.
  * Expected move: the last 3 days' realized volatility and the price at
    13:00 UTC, scaled to the time left. Short strike nearest spot + 0.5 x the
    expected move, long strike nearest spot + 1.5 x.
  * Only on "cheap" evenings: the credit (as a share of the expected move)
    must be below the median of the last 60 evenings that qualified. Every
    qualifying evening is remembered, also when no trade is made.
  * Held to expiry - no stop, no take profit (the tests showed both cost more
    than they save). The maximum loss is fixed by the bought strike.

The trade is kept only in dp_trades (strategy="overnight"): options_trading
nets positions by symbol, and tomorrow's same-day trades use the same expiry,
so shared strikes would be merged. Fills are the live bid/ask; no order is
ever sent to the exchange and the result is not part of the account P&L.
"""
import statistics
from datetime import datetime, timedelta, timezone

from sqlalchemy import insert, select, update

import daily_premium_bt as bt
import db
import options_market as om
import risk_manager as rm
from db import dp_settings, dp_trades

STRATEGY = "overnight"
U = "ETH"
ENTRY_HOUR = 17          # UTC = 22:30 IST
VOL_HOUR = 13            # volatility and price for the expected move are taken here
WINDOW_MIN = 30
RETRY_MIN = 20           # keep trying this long when a quote is missing
EXPIRY_HOUR = 12
SETTLE_DELAY_MIN = 6     # let the last 5-minute candle finish
SHORT_AT, LONG_AT = 0.5, 1.5
Z_WINDOW, Z_MIN = 60, 11
SETTINGS_ID = 2          # dp_settings row (1 = the same-day strategy)
DEFAULTS = {"enabled": False, "risk_pct": 10.0, "max_loss_usd": None, "max_lots": 500}

# credit / expected move of the last qualifying evenings in the backtest
SEED_Z = [
    ("2026-10-08", 0.1766), ("2026-10-10", 0.0352), ("2026-10-11", 0.0627), ("2026-10-12", 0.0996),
    ("2026-10-13", 0.2009), ("2026-10-14", 0.1469), ("2026-10-15", 0.1957), ("2026-10-16", 0.0834),
    ("2026-10-17", 0.0436), ("2026-10-18", 0.0460), ("2026-10-20", 0.1367), ("2026-10-21", 0.1007),
    ("2026-10-22", 0.0991), ("2026-10-23", 0.1965), ("2026-10-24", 0.0607), ("2026-10-26", 0.1524),
    ("2026-10-27", 0.1743), ("2026-10-28", 0.0817), ("2026-10-29", 0.1267), ("2026-10-30", 0.1149),
    ("2026-10-31", 0.0966), ("2026-11-02", 0.1014), ("2026-11-03", 0.1946), ("2026-11-04", 0.2412),
    ("2026-11-05", 0.1318), ("2026-11-07", 0.0410), ("2026-11-09", 0.0800), ("2026-11-10", 0.1376),
    ("2026-11-12", 0.0906), ("2026-11-13", 0.2379), ("2026-11-14", 0.0756), ("2026-11-16", 0.1796),
    ("2026-11-17", 0.0811), ("2026-11-18", 0.0810), ("2026-11-19", 0.1168), ("2026-11-20", 0.1310),
    ("2026-11-22", 0.0862), ("2026-11-23", 0.0672), ("2026-11-24", 0.0731), ("2026-11-25", 0.1249),
    ("2026-11-26", 0.0864), ("2026-11-27", 0.0938), ("2026-11-29", 0.0652), ("2026-11-30", 0.2124),
    ("2026-12-01", 0.1633), ("2026-12-02", 0.1736), ("2026-12-04", 0.0970), ("2026-12-05", 0.1475),
    ("2026-12-06", 0.1167), ("2026-12-07", 0.0983), ("2026-12-08", 0.0319), ("2026-12-09", 0.1143),
    ("2026-12-10", 0.1502), ("2026-12-11", 0.1794), ("2026-12-13", 0.0336), ("2026-12-14", 0.2648),
    ("2026-12-15", 0.1118), ("2026-12-16", 0.2174), ("2026-12-18", 0.1214), ("2026-12-19", 0.1587),
]


class NotReady(Exception):
    """A price is missing right now - worth trying again in a few seconds."""


# ---------------------------------------------------------------- settings
def _load():
    with db.begin() as conn:
        row = conn.execute(select(dp_settings.c.settings).where(dp_settings.c.id == SETTINGS_ID)).first()
    d = row.settings if row and isinstance(row.settings, dict) else {}
    s = {k: d.get(k, v) for k, v in DEFAULTS.items()}
    return s, [tuple(x) for x in (d.get("z") or SEED_Z)], row is not None


def _store(s, z, exists):
    data = {**s, "z": [list(x) for x in z[-200:]]}
    with db.begin() as conn:
        if exists:
            conn.execute(update(dp_settings).where(dp_settings.c.id == SETTINGS_ID).values(
                settings=data, updated_at=db.now_utc()))
        else:
            conn.execute(insert(dp_settings).values(id=SETTINGS_ID, settings=data, updated_at=db.now_utc()))


def get_settings():
    return _load()[0]


def save_settings(updates):
    s, z, exists = _load()
    if updates.get("enabled") is not None:
        s["enabled"] = bool(updates["enabled"])
    if updates.get("risk_pct") is not None:
        v = float(updates["risk_pct"])
        if not 0.5 <= v <= 20:
            raise ValueError("Risk per trade must be between 0.5% and 20%.")
        s["risk_pct"] = v
    if "max_loss_usd" in updates:
        v = updates["max_loss_usd"]
        if v is not None and float(v) < 10:
            raise ValueError("Max loss per trade must be at least $10 (or empty for no limit).")
        s["max_loss_usd"] = None if v is None else float(v)
    _store(s, z, exists)
    rm.log_decision(U, "DAILY_PREMIUM_SETTINGS", f"Overnight ETH call spread settings: {s}", s, strategy="daily_premium")
    return s


def _record_z(day, z):
    s, hist, exists = _load()
    if not any(d == day for d, _ in hist):
        _store(s, sorted(hist + [(day, round(z, 6))]), exists)


# ---------------------------------------------------------------- the plan
def _capital():
    import daily_premium as dp
    eq = dp.account_equity("paper")[0] or 0
    return eq * float(dp.get_settings().get("capital_pct", 50)) / 100


def _lots_cap(s):
    return min(int(s["max_lots"]), int(rm.get_config().get("max_option_contracts", 10)))


def next_entry(now=None):
    now = now or datetime.now(timezone.utc)
    t = now.replace(hour=ENTRY_HOUR, minute=0, second=0, microsecond=0)
    return t if now < t + timedelta(minutes=WINDOW_MIN) else t + timedelta(days=1)


def expected_move(entry):
    """Expected move from the 13:00 UTC price and 3-day volatility to expiry."""
    te = int(entry.replace(hour=VOL_HOUR).timestamp())
    closes = bt._candles(bt.PERP[U], te - bt.VOL_DAYS * 86400, te)
    px = [closes[t] for t in sorted(closes) if t < te]
    if len(px) < 100:
        raise NotReady("Not enough price history for the expected move.")
    hours = 24 - VOL_HOUR + EXPIRY_HOUR
    left = 24 - ENTRY_HOUR + EXPIRY_HOUR
    return bt.expected_move(px[-1], bt.realized_sigma(px), hours) * (left / hours) ** 0.5


def pick(spot, em, marks):
    """(short, long) call strikes from {strike: mark}, or (None, reason)."""
    if len(marks) < 3:
        return None, "Fewer than 3 call strikes have a price."
    a, b = spot + SHORT_AT * em, spot + LONG_AT * em
    k1, k2 = min(marks, key=lambda k: abs(k - a)), min(marks, key=lambda k: abs(k - b))
    if abs(k1 - a) > 0.3 * em or abs(k2 - b) > 0.3 * em or k2 <= k1:
        return None, "No listed strike is close enough to the planned ones."
    return (k1, k2), None


def premium_z(marks, k1, k2, em):
    """Credit by the backtest's price model / expected move (None = outside the credit limits)."""
    a, b = marks[k1], marks[k2]
    op = a - bt.half_spread(U, a) - b - bt.half_spread(U, b)
    w = k2 - k1
    return None if op <= 0.03 * w or op >= 0.8 * w else op / em


def plan(now=None):
    """The next (or current) evening's trade at live prices. Places nothing."""
    now = now or datetime.now(timezone.utc)
    entry = next_entry(now)
    exp = (entry + timedelta(days=1)).replace(hour=EXPIRY_HOUR)
    day = exp.strftime("%Y-%m-%d")
    s, hist, _ = _load()
    p = {"underlying": U, "entry_time": entry.isoformat(), "trade_day": day, "expiry": exp.isoformat(),
         "z": None, "median_z": None, "problems": [], "legs": []}
    iso = next((e["expiry"] for e in om.expiries(U)
                if datetime.fromisoformat(e["expiry"].replace("Z", "+00:00")) == exp), None)
    if iso is None:
        p["problems"].append("The next day's ETH options are not listed yet.")
        return p
    # before 13:00 UTC the figures of that time don't exist yet: use the latest ones as an estimate
    p["estimate"] = now < entry
    em = expected_move(entry)
    ch = om.chain(U, iso)
    spot = ch["spot"]
    if not spot:
        raise NotReady("No ETH price.")
    p.update(spot=spot, expected_move=em)
    calls = {r["strike"]: r["call"] for r in ch["rows"] if r["call"] and r["call"].get("mark")}
    marks = {k: c["mark"] for k, c in calls.items()}
    ks, why = pick(spot, em, marks)
    if ks is None:
        p["problems"].append(why)
        return p
    k1, k2 = ks
    z = premium_z(marks, k1, k2, em)
    if z is None:
        p["problems"].append("The credit is too small or too large for the distance between the strikes.")
        return p
    before = [v for d, v in hist if d < day][-Z_WINDOW:]
    med = statistics.median(before) if len(before) >= Z_MIN else None
    p.update(z=z, median_z=med)
    if med is None or not z < med:
        p["problems"].append(f"Options are not cheap tonight: credit is {100 * z:.1f}% of the expected move, "
                             f"needs to be below {100 * (med or 0):.1f}%.")
    bid, ask = calls[k1].get("bid"), calls[k2].get("ask")
    if not bid or not ask:
        raise NotReady("No live bid/ask for one of the strikes.")
    cv = bt.CONTRACT_VALUE[U]
    credit, width = bid - ask, k2 - k1
    if credit <= 0:
        p["problems"].append("No credit at live prices.")
        return p
    fee1 = bt.fee(spot, bid) + bt.fee(spot, ask)
    loss1 = (width - credit + fee1) * cv
    budget = _capital() * float(s["risk_pct"]) / 100
    if s["max_loss_usd"]:
        budget = min(budget, float(s["max_loss_usd"]))
    lots = max(0, min(_lots_cap(s), int(budget / loss1)))
    if lots < 1:
        p["problems"].append("The capital is too small for one contract.")
    p.update(lots=lots, credit=credit, width=width, entry_fees=fee1 * cv * lots,
             max_loss_usd=loss1 * lots, max_profit_usd=(credit - fee1) * cv * lots,
             legs=[{"leg": "long_call", "symbol": calls[k2]["symbol"], "strike": k2, "action": "buy",
                    "contracts": lots, "price": ask},
                   {"leg": "short_call", "symbol": calls[k1]["symbol"], "strike": k1, "action": "sell",
                    "contracts": lots, "price": bid}])
    return p


# ---------------------------------------------------------------- entry
def _insert(day, status, p, note=None):
    with db.begin() as conn:
        r = conn.execute(insert(dp_trades).values(
            underlying=U, trade_day=day, entry_hour=ENTRY_HOUR, mode="paper", status=status, strategy=STRATEGY,
            expiry=datetime.fromisoformat(p["expiry"]) if p.get("expiry") else None,
            lots=p.get("lots"), spot=p.get("spot"), expected_move=p.get("expected_move"),
            legs=p.get("legs") or None, credit=p.get("credit"), max_loss_usd=p.get("max_loss_usd"),
            max_profit_usd=p.get("max_profit_usd"), fees_usd=p.get("entry_fees"), note=note, opened_at=db.now_utc(),
            closed_at=None if status == "open" else db.now_utc()))
        return r.inserted_primary_key[0]


def _enter(now):
    start = now.replace(hour=ENTRY_HOUR, minute=0, second=0, microsecond=0)
    if not start <= now < start + timedelta(minutes=WINDOW_MIN):
        return
    day = (now + timedelta(days=1)).strftime("%Y-%m-%d")
    with db.begin() as conn:
        if conn.execute(select(dp_trades.c.id).where(dp_trades.c.strategy == STRATEGY,
                                                     dp_trades.c.trade_day == day)).first():
            return
    try:
        p = plan(now)
    except Exception as e:     # missing quote, network: try again on the next pass, then give up for tonight
        if now < start + timedelta(minutes=RETRY_MIN):
            return
        p = {"problems": [f"No usable prices: {e}"]}
    if p.get("z") is not None:
        _record_z(day, p["z"])
    if p["problems"]:
        note = " ".join(p["problems"])
        tid = _insert(day, "skipped", {k: p.get(k) for k in ("expiry", "spot", "expected_move")}, note)
        rm.log_decision(U, "DAILY_PREMIUM_SKIP", f"Overnight ETH call spread #{tid} skipped: {note}", None,
                        strategy="daily_premium")
        return
    tid = _insert(day, "open", p)
    lo, sh = p["legs"]
    rm.log_decision(U, "DAILY_PREMIUM_OPEN",
                    f"Overnight ETH call spread #{tid} (paper): sold {sh['strike']:g} @ {sh['price']}, bought "
                    f"{lo['strike']:g} @ {lo['price']}, {p['lots']} contracts, max loss {p['max_loss_usd']:.2f} USD",
                    {"trade_id": tid}, strategy="daily_premium")


# ---------------------------------------------------------------- exit
def _finish(t, status, spot, exits, note=None):
    """exits: {leg name: price}; books P&L and fees of entry + exit."""
    cv, lots = bt.CONTRACT_VALUE[U], t.lots
    pnl = fees = 0.0
    legs = []
    for l in t.legs:
        x = float(exits[l["leg"]])
        pnl += (l["price"] - x if l["action"] == "sell" else x - l["price"]) * cv * lots
        fees += (bt.fee(t.spot, l["price"]) + bt.fee(spot, x)) * cv * lots
        legs.append({**l, "exit_price": x})
    with db.begin() as conn:
        n = conn.execute(update(dp_trades).where(dp_trades.c.id == t.id, dp_trades.c.status == "open").values(
            status=status, legs=legs, pnl_usd=pnl - fees, fees_usd=fees, note=note, closed_at=db.now_utc())).rowcount
    if n:
        rm.log_decision(U, "DAILY_PREMIUM_DONE", f"Overnight ETH call spread #{t.id} {status}: P&L {pnl - fees:.2f} USD",
                        {"trade_id": t.id, "pnl": pnl - fees}, strategy="daily_premium")
    return pnl - fees


def settle_price(expiry):
    """Average ETH price of the last 30 minutes before expiry (as in the backtest)."""
    t = int(expiry.timestamp())
    rows = bt._candles(bt.PERP[U], t - 1800, t)
    px = [v for k, v in rows.items() if t - 1800 <= k < t]
    if len(px) < 4:
        raise NotReady("Settlement prices are not available yet.")
    return sum(px) / len(px)


def _utc(d):
    return d.replace(tzinfo=timezone.utc) if d.tzinfo is None else d


def _settle(now):
    with db.begin() as conn:
        rows = conn.execute(select(dp_trades).where(dp_trades.c.strategy == STRATEGY, dp_trades.c.status == "open")).all()
    for t in rows:
        if now < _utc(t.expiry) + timedelta(minutes=SETTLE_DELAY_MIN):
            continue
        px = settle_price(_utc(t.expiry))
        _finish(t, "expired", px, {l["leg"]: max(px - l["strike"], 0.0) for l in t.legs}, f"ETH settled at {px:,.2f}")


def close_trade(t, why="manual"):
    """Close an open paper trade at the live bid/ask. t = its dp_trades row."""
    if datetime.now(timezone.utc) >= _utc(t.expiry):
        raise ValueError("The option has expired; the trade settles by itself within a few minutes.")
    q = om.tickers(U)
    ask_leg = lambda l: (q.get(l["symbol"]) or {})
    exits = {}
    for l in t.legs:
        x = ask_leg(l).get("ask" if l["action"] == "sell" else "bid")
        if l["action"] == "sell" and not x:
            raise ValueError("No seller for the sold option right now - try again in a minute.")
        exits[l["leg"]] = x or 0.0
    spot = om.spot(U) or t.spot
    pnl = _finish(t, "closed", spot, exits, why)
    return {"ok": True, "message": f"Overnight ETH call spread #{t.id} closed (paper): P&L {pnl:.2f} USD"}


def run_pass(now=None):
    now = now or datetime.now(timezone.utc)
    _settle(now)                       # also when switched off: an open trade must still finish
    if get_settings()["enabled"]:
        _enter(now)


def info():
    s = get_settings()
    with db.begin() as conn:
        rows = conn.execute(select(dp_trades).where(dp_trades.c.strategy == STRATEGY)).all()
    pnls = [r.pnl_usd or 0 for r in rows if r.status in ("expired", "closed")]
    wins = sum(1 for x in pnls if x > 0)
    return {"settings": s, "mode": "paper", "next_entry": next_entry().isoformat(),
            "open": sum(1 for r in rows if r.status == "open"),
            "open_trade": next(({"id": r.id, "lots": r.lots, "spot": r.spot, "credit": r.credit, "legs": r.legs,
                                 "max_loss_usd": r.max_loss_usd, "max_profit_usd": r.max_profit_usd}
                                for r in rows if r.status == "open"), None),
            "stats": {"trades": len(pnls), "wins": wins, "pnl": round(sum(pnls), 2),
                      "win_rate": round(100 * wins / len(pnls), 1) if pnls else None}}
