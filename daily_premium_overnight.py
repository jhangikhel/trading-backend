"""
Daily Premium - overnight ETH call spread (paper or live)
=========================================================
Up to four extra trades a night next to the same-day strategy (daily_premium.py):
  * 17:00, 17:30, 18:30 and 20:30 UTC (22:30, 23:00, 00:00 and 02:00 IST): sell
    an ETH call spread on the option that expires the next day at 12:00 UTC
    (17:30 IST). The four usually win or lose together, so the risk settings
    are for the whole night and each trade gets a quarter of them.
  * Expected move: the last 3 days' realized volatility and the price at
    13:00 UTC, scaled to the time left. Short strike nearest spot + 0.5 x the
    expected move, bought strike nearest spot + 1.25 x (BUY_AT).
  * Only on "cheap" evenings: the credit of the 0.5 x / 1.5 x spread (as a
    share of the expected move) must be below the median of the last 60
    evenings that qualified at the same entry time. Every qualifying evening is
    remembered, also without a trade. The check keeps the 1.5 x strike, so the
    nights traded are the same as before the bought strike moved to 1.25 x;
    the closer bought call gives more credit for the same maximum loss
    (backtest 2025-2026: reward:risk 1:7.9 instead of 1:9.5, win rate, profit
    and drawdown about the same).
  * Held to expiry, no take profit, unless the default stop-loss is reached
    (dp_stop, 4 x ATR past the sold strike or the option chain's stop, the
    farther: a safety net). The maximum loss is fixed by the bought strike.
  * 2x after 3 losses (loss_double, setting double_after_losses, off by
    default): when an entry time's last 3 trades in this mode all lost, its
    next 2 trades take 2x the contracts (each entry time is its own slot), then
    1x again; the caps (max loss per night, max contracts) are kept.

Paper or live (the "mode" setting, Strategy control; going live needs the
phrase SELL OPTIONS and a saved exchange API key). The trade is kept in
dp_trades (strategy="overnight"). Paper: fills are the live bid/ask, no order is
sent and nothing is written to the option positions (options_trading nets
positions by symbol, and tomorrow's same-day trades use the same expiry). Live
(live_options.py): both legs are real orders (bought call first; one that does
not fill in full undoes the other - the trade is "failed"), never on an option
that already has an open live position; sized from the live balance; every
close is a real order and the P&L and fees are the live positions'. Delta
settles the options (options_trading.settle_expired); a leg closed outside the
strategy (Options page, kill switch, liquidation guard) is booked at that
position's exit price. A trade keeps the mode it opened in.
"""
import statistics
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, insert, select, update

import app_logger
import daily_premium_bt as bt
import db
import live_options as lv
import loss_double as ld
import option_capital
import options_market as om
import risk_manager as rm
from db import dp_settings, dp_trades

STRATEGY = "overnight"
U = "ETH"
ENTRIES = [(17, 0), (17, 30), (18, 30), (20, 30)]   # UTC = 22:30, 23:00, 00:00, 02:00 IST
VOL_HOUR = 13            # volatility and price for the expected move are taken here
WINDOW_MIN = 30          # not longer than the gap between two entries
RETRY_MIN = 20           # keep trying this long when a quote is missing
EXPIRY_HOUR = 12
SETTLE_DELAY_MIN = 6     # let the last 5-minute candle finish
SHORT_AT, LONG_AT = 0.5, 1.5    # strikes of the cheap-evening check (premium_z and its history)
BUY_AT = 1.25            # the call actually bought: nearest spot + 1.25 x the expected move
Z_WINDOW, Z_MIN = 60, 11
SETTINGS_ID = 2          # dp_settings row (1 = the same-day strategy)
DEFAULTS = {"enabled": False, "risk_pct": 4.0, "max_loss_usd": None, "max_lots": 500,   # per night
            "mode": "paper",     # paper / live (Strategy control)
            "double_after_losses": False}   # 2x after 3 losses (loss_double), per entry time: off by default
DOUBLE_V = 2             # stored with the settings; older ones (2x on by default, 2026-12-28) take 2x off once
SIZE_RULES = 2           # 2: sized as a % of the capital only (risk_pct 4 a night = 1 per entry, no $ cap)
SETTLED = ("expired", "closed")    # dp_trades statuses of a trade that has ended
SOURCE = lv.SOURCES["overnight"]   # the live orders' source

# credit / expected move of the last qualifying evenings in the backtest, per entry time (UTC)
SEED_Z = {
    "17:00": [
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
    ],
    "17:30": [
        ("2026-10-10", 0.1426), ("2026-10-11", 0.0632), ("2026-10-12", 0.0974), ("2026-10-13", 0.1740),
        ("2026-10-14", 0.1123), ("2026-10-15", 0.1080), ("2026-10-16", 0.0885), ("2026-10-17", 0.0620),
        ("2026-10-18", 0.0581), ("2026-10-19", 0.1242), ("2026-10-20", 0.1784), ("2026-10-21", 0.0799),
        ("2026-10-22", 0.1317), ("2026-10-23", 0.2328), ("2026-10-24", 0.0512), ("2026-10-26", 0.1656),
        ("2026-10-27", 0.1515), ("2026-10-28", 0.0918), ("2026-10-29", 0.1061), ("2026-10-30", 0.1568),
        ("2026-10-31", 0.1079), ("2026-11-02", 0.1053), ("2026-11-03", 0.1725), ("2026-11-04", 0.2272),
        ("2026-11-07", 0.0335), ("2026-11-09", 0.2468), ("2026-11-10", 0.0992), ("2026-11-12", 0.1059),
        ("2026-11-13", 0.0920), ("2026-11-14", 0.0942), ("2026-11-16", 0.1666), ("2026-11-17", 0.0735),
        ("2026-11-18", 0.0952), ("2026-11-19", 0.2329), ("2026-11-20", 0.1626), ("2026-11-22", 0.0748),
        ("2026-11-23", 0.1207), ("2026-11-24", 0.1062), ("2026-11-25", 0.1341), ("2026-11-26", 0.1405),
        ("2026-11-27", 0.0824), ("2026-11-29", 0.0509), ("2026-11-30", 0.2241), ("2026-12-01", 0.2059),
        ("2026-12-02", 0.1512), ("2026-12-03", 0.2280), ("2026-12-04", 0.2557), ("2026-12-05", 0.1487),
        ("2026-12-06", 0.1272), ("2026-12-07", 0.0766), ("2026-12-08", 0.0327), ("2026-12-09", 0.1065),
        ("2026-12-10", 0.2050), ("2026-12-11", 0.1755), ("2026-12-12", 0.1756), ("2026-12-13", 0.0288),
        ("2026-12-14", 0.1089), ("2026-12-15", 0.3465), ("2026-12-16", 0.1295), ("2026-12-19", 0.1124),
    ],
    "18:30": [
        ("2026-10-05", 0.0662), ("2026-10-06", 0.2127), ("2026-10-07", 0.1781), ("2026-10-08", 0.2182),
        ("2026-10-10", 0.0982), ("2026-10-11", 0.0733), ("2026-10-12", 0.1182), ("2026-10-13", 0.1867),
        ("2026-10-14", 0.0986), ("2026-10-16", 0.1038), ("2026-10-17", 0.0520), ("2026-10-20", 0.1408),
        ("2026-10-21", 0.1335), ("2026-10-22", 0.1338), ("2026-10-23", 0.1852), ("2026-10-24", 0.0339),
        ("2026-10-25", 0.0735), ("2026-10-26", 0.1515), ("2026-10-27", 0.1512), ("2026-10-28", 0.0567),
        ("2026-10-29", 0.2080), ("2026-10-30", 0.0909), ("2026-10-31", 0.0543), ("2026-11-01", 0.0291),
        ("2026-11-02", 0.0761), ("2026-11-04", 0.3752), ("2026-11-09", 0.0759), ("2026-11-10", 0.0821),
        ("2026-11-12", 0.0785), ("2026-11-13", 0.1173), ("2026-11-14", 0.0641), ("2026-11-16", 0.1755),
        ("2026-11-17", 0.0952), ("2026-11-18", 0.1065), ("2026-11-19", 0.1896), ("2026-11-20", 0.1775),
        ("2026-11-22", 0.1277), ("2026-11-23", 0.1176), ("2026-11-24", 0.1480), ("2026-11-25", 0.1326),
        ("2026-11-26", 0.0908), ("2026-11-29", 0.0443), ("2026-11-30", 0.1496), ("2026-12-01", 0.1314),
        ("2026-12-02", 0.1535), ("2026-12-03", 0.1869), ("2026-12-04", 0.2255), ("2026-12-05", 0.1118),
        ("2026-12-06", 0.1041), ("2026-12-07", 0.0699), ("2026-12-08", 0.0398), ("2026-12-09", 0.1660),
        ("2026-12-10", 0.1438), ("2026-12-11", 0.1146), ("2026-12-13", 0.1223), ("2026-12-14", 0.1453),
        ("2026-12-15", 0.3356), ("2026-12-16", 0.1123), ("2026-12-18", 0.1334), ("2026-12-19", 0.1456),
    ],
    "20:30": [
        ("2026-10-05", 0.0690), ("2026-10-06", 0.2351), ("2026-10-07", 0.1593), ("2026-10-08", 0.0954),
        ("2026-10-10", 0.0753), ("2026-10-11", 0.0544), ("2026-10-12", 0.1530), ("2026-10-13", 0.1462),
        ("2026-10-14", 0.1112), ("2026-10-16", 0.1404), ("2026-10-17", 0.0428), ("2026-10-20", 0.1490),
        ("2026-10-21", 0.1369), ("2026-10-22", 0.0945), ("2026-10-23", 0.1917), ("2026-10-24", 0.1204),
        ("2026-10-25", 0.1072), ("2026-10-26", 0.1221), ("2026-10-28", 0.1475), ("2026-10-29", 0.2163),
        ("2026-10-30", 0.1249), ("2026-10-31", 0.0714), ("2026-11-02", 0.2215), ("2026-11-04", 0.2024),
        ("2026-11-05", 0.1760), ("2026-11-08", 0.0618), ("2026-11-09", 0.2502), ("2026-11-10", 0.0800),
        ("2026-11-12", 0.0872), ("2026-11-13", 0.0598), ("2026-11-14", 0.0535), ("2026-11-16", 0.2570),
        ("2026-11-17", 0.0973), ("2026-11-18", 0.0949), ("2026-11-19", 0.0901), ("2026-11-22", 0.0530),
        ("2026-11-23", 0.1131), ("2026-11-24", 0.0710), ("2026-11-25", 0.0894), ("2026-11-26", 0.0951),
        ("2026-11-27", 0.0240), ("2026-11-29", 0.0333), ("2026-11-30", 0.2338), ("2026-12-01", 0.1440),
        ("2026-12-02", 0.1433), ("2026-12-03", 0.0561), ("2026-12-04", 0.2527), ("2026-12-06", 0.1141),
        ("2026-12-07", 0.1003), ("2026-12-09", 0.1525), ("2026-12-10", 0.1450), ("2026-12-11", 0.1372),
        ("2026-12-12", 0.1066), ("2026-12-13", 0.0258), ("2026-12-14", 0.1127), ("2026-12-15", 0.1954),
        ("2026-12-16", 0.1167), ("2026-12-17", 0.1532), ("2026-12-18", 0.1138), ("2026-12-19", 0.0809),
    ],
}


class NotReady(Exception):
    """A price is missing right now - worth trying again in a few seconds."""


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
    z = d.get("z") or {}
    if isinstance(z, list):              # saved before there were several entry times
        z = {"17:00": z}
    return s, {k: [tuple(x) for x in (z.get(k) or seed)] for k, seed in SEED_Z.items()}, row is not None


def _store(s, z, exists):
    data = {**s, "double_v": DOUBLE_V, "size_rules": SIZE_RULES, "z": {k: [list(x) for x in v[-200:]] for k, v in z.items()}}
    with db.begin() as conn:
        if exists:
            conn.execute(update(dp_settings).where(dp_settings.c.id == SETTINGS_ID).values(
                settings=data, updated_at=db.now_utc()))
        else:
            conn.execute(insert(dp_settings).values(id=SETTINGS_ID, settings=data, updated_at=db.now_utc()))


def get_settings():
    return _load()[0]


def save_settings(updates):
    """mode: paper / live - going live needs updates["phrase"] and a saved API key (live_options.check_mode)."""
    s, z, exists = _load()
    cur = dict(s)
    if updates.get("mode") is not None:
        s["mode"] = lv.clean_mode(updates["mode"])
    if updates.get("enabled") is not None:
        s["enabled"] = bool(updates["enabled"])
    if updates.get("risk_pct") is not None:
        v = float(updates["risk_pct"])
        if not 0.5 <= v <= 20:
            raise ValueError("Risk per night must be between 0.5% and 20%.")
        s["risk_pct"] = v
    if "max_loss_usd" in updates:
        v = updates["max_loss_usd"]
        if v is not None and float(v) < 10:
            raise ValueError("Max loss per night must be at least $10 (or empty for no limit).")
        s["max_loss_usd"] = None if v is None else float(v)
    if updates.get("double_after_losses") is not None:
        s["double_after_losses"] = bool(updates["double_after_losses"])
    lv.check_mode(cur, s, updates.get("phrase"))
    _store(s, z, exists)
    rm.log_decision(U, "DAILY_PREMIUM_SETTINGS", f"Overnight ETH call spread settings: {s}", s, strategy="daily_premium")
    return s


def _record_z(entry, day, z):
    s, hist, exists = _load()
    k = _key(entry)
    if not any(d == day for d, _ in hist[k]):
        _store(s, {**hist, k: sorted(hist[k] + [(day, round(z, 6))])}, exists)


# ---------------------------------------------------------------- the plan
def _capital(mode, day, strategy=STRATEGY):
    """What a trade expiring on `day` is sized from: Daily premium's capital_pct of the starting account plus this
    strategy's own results before that day, as the backtests compound (option_capital). strategy: dp_trades.strategy
    (the 21:30 trend uses it too). None when the live balance can't be read."""
    import daily_premium as dp
    return option_capital.capital(dp.get_settings().get("capital_pct", 50), mode, dp_trades, day, strategy)[0]


def _lots_cap(s):
    """Contract limit of one trade: its share of the night's limit."""
    return int(s["max_lots"]) // len(ENTRIES)


def _key(entry):
    return entry.strftime("%H:%M")


def _entry_times(now):
    return [now.replace(hour=h, minute=m, second=0, microsecond=0) for h, m in ENTRIES]


def next_entry(now=None):
    now = now or datetime.now(timezone.utc)
    ts = _entry_times(now)
    return next((t for t in ts if now < t + timedelta(minutes=WINDOW_MIN)), ts[0] + timedelta(days=1))


def expected_move(entry):
    """Expected move from the 13:00 UTC price and 3-day volatility to expiry."""
    te = int(entry.replace(hour=VOL_HOUR, minute=0).timestamp())
    closes = bt._candles(bt.PERP[U], te - bt.VOL_DAYS * 86400, te)
    px = [closes[t] for t in sorted(closes) if t < te]
    if len(px) < 100:
        raise NotReady("Not enough price history for the expected move.")
    hours = 24 - VOL_HOUR + EXPIRY_HOUR
    left = 24 - entry.hour - entry.minute / 60 + EXPIRY_HOUR
    return bt.expected_move(px[-1], bt.realized_sigma(px), hours) * (left / hours) ** 0.5


def pick(spot, em, marks, long_at=LONG_AT):
    """(short, long) call strikes from {strike: mark}, or (None, reason). long_at: LONG_AT for the
    cheap-evening check, BUY_AT for the call bought."""
    if len(marks) < 3:
        return None, "Fewer than 3 call strikes have a price."
    a, b = spot + SHORT_AT * em, spot + long_at * em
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


def double_now(entry, s):
    """2x after 3 losses (loss_double): True when the trade of entry time `entry` takes 2x the contracts, from
    that entry time's earlier trades in the settings' mode."""
    if not s.get("double_after_losses"):
        return False
    T = dp_trades
    with db.begin() as conn:
        rows = conn.execute(select(T.c.lots, T.c.status, T.c.pnl_usd, T.c.loss_double).where(
            T.c.strategy == STRATEGY, T.c.underlying == U, T.c.mode == (s.get("mode") or "paper"),
            T.c.entry_hour == entry.hour, func.coalesce(T.c.entry_minute, 0) == entry.minute,
            T.c.lots >= 1, T.c.status.in_(SETTLED + ("open", "opening")))
            .order_by(T.c.opened_at.desc(), T.c.id.desc()).limit(20)).all()
    return ld.next_doubled(ld.live_history(rows[::-1], SETTLED))


def plan(now=None):
    """The next (or current) evening's trade at live prices. Places nothing. 2x after 3 losses (double_now): 2x
    the risk-based contracts before the caps (loss_double, lots_1x and double_note in the plan)."""
    now = now or datetime.now(timezone.utc)
    entry = next_entry(now)
    exp = (entry + timedelta(days=1)).replace(hour=EXPIRY_HOUR, minute=0)
    day = exp.strftime("%Y-%m-%d")
    s, hist, _ = _load()
    p = {"underlying": U, "entry_time": entry.isoformat(), "trade_day": day, "expiry": exp.isoformat(),
         "z": None, "median_z": None, "problems": [], "legs": [], "mode": s["mode"]}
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
    before = [v for d, v in hist[_key(entry)] if d < day][-Z_WINDOW:]
    med = statistics.median(before) if len(before) >= Z_MIN else None
    p.update(z=z, median_z=med)
    if med is None or not z < med:
        p["problems"].append(f"Options are not cheap at this entry: credit is {100 * z:.1f}% of the expected move, "
                             f"needs to be below {100 * (med or 0):.1f}%.")
    p["check_strikes"] = [k1, k2]        # the 0.5 x / 1.5 x spread of the check above
    ks, why = pick(spot, em, marks, BUY_AT)
    if ks is None:
        p["problems"].append(why)
        return p
    k1, k2 = ks                          # the spread traded: the same short, the 1.25 x call bought
    if premium_z(marks, k1, k2, em) is None:
        p["problems"].append("The credit is too small or too large for the distance between the strikes.")
        return p
    bid, ask = calls[k1].get("bid"), calls[k2].get("ask")
    if not bid or not ask:
        raise NotReady("No live bid/ask for one of the strikes.")
    cv = bt.CONTRACT_VALUE[U]
    credit, width = bid - ask, k2 - k1
    if credit <= 0:
        p["problems"].append("No credit at live prices.")
        return p
    fee1 = bt.fee(spot, bid, U) + bt.fee(spot, ask, U)
    loss1 = (width - credit + fee1) * cv
    capital = p["capital"] = _capital(s["mode"], p["trade_day"])       # stored with the trade (capital_usd)
    if capital is None:
        raise NotReady("The live balance could not be read.")
    budget = capital * float(s["risk_pct"]) / 100 / len(ENTRIES)   # the settings are for the whole night
    lots_1x = int(budget / loss1)
    double = double_now(entry, s)
    lots = lots_1x * ld.FACTOR if double else lots_1x
    cap = _lots_cap(s)
    if s["max_loss_usd"]:
        cap = min(cap, int(float(s["max_loss_usd"]) / len(ENTRIES) / loss1))
    lots, lots_1x = max(0, min(lots, cap)), max(0, min(lots_1x, cap))
    if lots < 1:
        p["problems"].append("The capital is too small for one contract.")
    elif double:
        p.update(loss_double=True, lots_1x=lots_1x, double_note=ld.lots_note(lots, lots_1x))
    p.update(lots=lots, credit=credit, width=width, entry_fees=fee1 * cv * lots,
             max_loss_usd=loss1 * lots, max_profit_usd=(credit - fee1) * cv * lots,
             legs=[{"leg": "long_call", "symbol": calls[k2]["symbol"], "strike": k2, "action": "buy",
                    "contracts": lots, "price": ask},
                   {"leg": "short_call", "symbol": calls[k1]["symbol"], "strike": k1, "action": "sell",
                    "contracts": lots, "price": bid}])
    return p


# ---------------------------------------------------------------- entry
def _insert(entry, day, status, p, note=None, mode="paper"):
    with db.begin() as conn:
        r = conn.execute(insert(dp_trades).values(
            underlying=U, trade_day=day, entry_hour=entry.hour, entry_minute=entry.minute, mode=mode,
            status=status, strategy=STRATEGY,
            expiry=datetime.fromisoformat(p["expiry"]) if p.get("expiry") else None,
            lots=p.get("lots"), spot=p.get("spot"), expected_move=p.get("expected_move"),
            legs=p.get("legs") or None, credit=p.get("credit"), max_loss_usd=p.get("max_loss_usd"),
            max_profit_usd=p.get("max_profit_usd"), fees_usd=p.get("entry_fees"), capital_usd=p.get("capital"),
            note=" ".join(x for x in (note, p.get("double_note")) if x) or None, opened_at=db.now_utc(),
            closed_at=None if status in ("open", "opening") else db.now_utc(),
            loss_double=True if p.get("loss_double") else None))
        return r.inserted_primary_key[0]


def _enter(now):
    start = next((t for t in _entry_times(now) if t <= now < t + timedelta(minutes=WINDOW_MIN)), None)
    if start is None:
        return
    day = (now + timedelta(days=1)).strftime("%Y-%m-%d")
    with db.begin() as conn:
        if conn.execute(select(dp_trades.c.id).where(
                dp_trades.c.strategy == STRATEGY, dp_trades.c.trade_day == day, dp_trades.c.entry_hour == start.hour,
                func.coalesce(dp_trades.c.entry_minute, 0) == start.minute)).first():
            return
    try:
        p = plan(now)
    except Exception as e:     # missing quote, network: try again on the next pass, then give up for tonight
        if now < start + timedelta(minutes=RETRY_MIN):
            return
        p = {"problems": [f"No usable prices: {e}"]}
    if p.get("z") is not None:
        _record_z(start, day, p["z"])
    if p["problems"]:
        note = " ".join(p["problems"])
        tid = _insert(start, day, "skipped", {k: p.get(k) for k in ("expiry", "spot", "expected_move")}, note)
        rm.log_decision(U, "DAILY_PREMIUM_SKIP", f"Overnight ETH call spread #{tid} skipped: {note}", None,
                        strategy="daily_premium")
        return
    _open(start, day, p)


def _open(start, day, p, note=None):
    """Open the plan p (no problems) as the trade of entry `start`. Paper: booked at the plan's prices. Live: a
    row "opening", then the real orders (live_options.open_trade): "open" with the legs as filled, or "skipped" /
    "failed" with the reason in its note. (trade id, log text)."""
    mode = p.get("mode") or "paper"
    if mode == "live":
        tid = _insert(start, day, "opening", p, note, mode="live")
        legs, why = lv.open_trade(dp_trades, tid, U, p, SOURCE, f"Overnight ETH call spread #{tid}")
        if why:
            text = f"Overnight ETH call spread #{tid} (live) not opened: {why}"
            rm.log_decision(U, "DAILY_PREMIUM_SKIP", text, {"trade_id": tid, "trade_now": bool(note)},
                            strategy="daily_premium")
            return tid, text
        with db.begin() as conn:
            t = conn.execute(select(dp_trades).where(dp_trades.c.id == tid)).first()
        p = {**p, "legs": legs, "max_loss_usd": t.max_loss_usd}
    else:
        tid = _insert(start, day, "open", p, note)
    lo, sh = p["legs"]
    text = (f"Overnight ETH call spread #{tid} ({mode}): sold {sh['strike']:g} @ {sh['price']}, bought "
            f"{lo['strike']:g} @ {lo['price']}, {p['lots']} contracts, max loss {p['max_loss_usd']:.2f} USD")
    rm.log_decision(U, "DAILY_PREMIUM_OPEN", text, {"trade_id": tid, "capital": p.get("capital"),
                                                    "trade_now": bool(note)}, strategy="daily_premium")
    return tid, text


def _entry_now(r, now, age):
    """Next trades -> Trade now (entry_now.py): the next evening entry taken now, at the prices of now (the
    preview's), with the entry's checks (its cheap-options check against the entry's own median); booked as that
    entry's trade, so it is not taken again at its time. Its credit/expected-move figure is not added to the
    entry's history (that is the entry time's figure). (status, message, trade ids)."""
    import entry_now as en
    slot = en._utc(r.entry)
    s = get_settings()
    if not s["enabled"]:
        return "skipped", "DP Overnight is off: nothing was opened.", None
    if (r.mode or "paper") != s["mode"]:
        return "skipped", (f"DP Overnight is now {s['mode']}, the request was for {r.mode or 'paper'}: nothing was "
                           f"opened."), None
    if r.underlying != U:
        return "skipped", f"DP Overnight trades {U} only: nothing was opened.", None
    start = next_entry(now)
    if slot != start:
        return "skipped", (f"The {slot:%d %b %H:%M} UTC entry is no longer the next one (now {start:%d %b %H:%M} "
                           f"UTC): nothing was opened."), None
    if now >= start:
        return "skipped", f"The {start:%H:%M} UTC entry's window is open: it is taken as scheduled.", None
    day = (start + timedelta(days=1)).strftime("%Y-%m-%d")
    with db.begin() as conn:
        seen = conn.execute(select(dp_trades.c.id).where(
            dp_trades.c.strategy == STRATEGY, dp_trades.c.trade_day == day, dp_trades.c.entry_hour == start.hour,
            func.coalesce(dp_trades.c.entry_minute, 0) == start.minute)).first()
    if seen is not None:
        return "skipped", f"The {start:%d %b %H:%M} UTC entry was already taken (#{seen.id}): nothing was opened.", None
    try:
        p = plan(now)
    except Exception as e:     # missing quote, network: tried again on the next pass
        raise en.Retry(f"no usable prices ({e}).")
    if p["problems"]:
        return "skipped", "Not opened - " + " ".join(p["problems"]), None
    if p.get("trade_day") != day or p.get("entry_time") != start.isoformat():
        return "skipped", f"The plan is for another entry ({p.get('entry_time')}): nothing was opened.", None
    who = f"by {r.requested_by}, " if r.requested_by else ""
    note = f"Trade now ({who}{now:%d %b %H:%M} UTC): the {start:%d %b %H:%M} UTC entry taken early."
    tid, text = _open(start, day, p, note)
    return lv.entry_status(dp_trades, [tid]), f"{note} {text}", [tid]


# ---------------------------------------------------------------- exit
def _finish(t, status, spot, exits, note=None):
    """exits: {leg name: price}; books P&L and fees of entry + exit. A leg already closed by hand
    (close_legs: exit_price / exit_spot) keeps its own exit."""
    cv, lots = bt.CONTRACT_VALUE[U], t.lots
    pnl = fees = 0.0
    legs = []
    for l in t.legs:
        if l.get("exit_price") is not None:
            x, s = float(l["exit_price"]), l.get("exit_spot") or spot
        else:
            x, s = float(exits[l["leg"]]), spot
        pnl += (l["price"] - x if l["action"] == "sell" else x - l["price"]) * cv * lots
        fees += (bt.fee(t.spot, l["price"], U) + bt.fee(s, x, U)) * cv * lots
        legs.append({**l, "exit_price": x, "exit_spot": s})
    result = pnl - fees
    if t.mode == "live":                  # as filled: the live positions' P&L and fees (Delta's settlement included)
        result, fees = lv.totals(legs)
    with db.begin() as conn:
        n = conn.execute(update(dp_trades).where(dp_trades.c.id == t.id, dp_trades.c.status == "open").values(
            status=status, legs=legs, pnl_usd=result, fees_usd=fees, note=note, closed_at=db.now_utc())).rowcount
    if n:
        rm.log_decision(U, "DAILY_PREMIUM_DONE", f"Overnight ETH call spread #{t.id} {status}: P&L {result:.2f} USD",
                        {"trade_id": t.id, "pnl": result}, strategy="daily_premium")
    return result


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


def _sync_live(t):
    """A live trade: its legs whose positions are no longer open (Delta's settlement, via
    options_trading.settle_expired, or closed on the Options page, by the kill switch or the liquidation guard)
    are booked at those positions' exit prices; all of them = the trade is done."""
    legs = [l for l in t.legs if l.get("exit_price") is None]
    g = lv.gone(legs)
    if not g:
        return
    spot = om.spot(U) or t.spot
    prices = {n: x["price"] for n, x in g.items()}
    if len(g) == len(legs):
        expired = all(x["expired"] for x in g.values())
        _finish(t, "expired" if expired else "closed", spot, prices, "ETH settled (Delta's settlement)" if expired
                else "Closed outside the strategy (Options page, kill switch or liquidation guard).")
        return
    new = [{**l, "exit_price": prices[l["leg"]], "exit_spot": spot} if l["leg"] in prices and l.get("exit_price") is None
           else l for l in t.legs]
    note = ((t.note + " ") if t.note else "") + f"{', '.join(sorted(g))} closed outside the strategy."
    with db.begin() as conn:
        conn.execute(update(dp_trades).where(dp_trades.c.id == t.id, dp_trades.c.status == "open").values(
            legs=new, fees_usd=lv.totals(new)[1], note=note))


def _settle(now):
    with db.begin() as conn:
        rows = conn.execute(select(dp_trades).where(dp_trades.c.strategy == STRATEGY, dp_trades.c.status == "open")).all()
    for t in rows:
        if t.mode == "live":          # Delta settles it; booked from its positions
            _sync_live(t)
            continue
        if now < _utc(t.expiry) + timedelta(minutes=SETTLE_DELAY_MIN):
            continue
        px = settle_price(_utc(t.expiry))
        _finish(t, "expired", px, {l["leg"]: max(px - l["strike"], 0.0) for l in t.legs}, f"ETH settled at {px:,.2f}")


def _live_close(t, names, why):
    """Live: real orders closing the legs `names` (live_options.close_legs, the sold leg first): {leg name: price}.
    When one could not be closed in full, the legs that were are saved with the trade and ValueError says what
    is still open."""
    got, err = lv.close_legs(t.legs, {n: None for n in names}, SOURCE, f"Overnight ETH call spread #{t.id}: {why}")
    done = {n: r["price"] for n, r in got.items() if r["full"]}
    if err:
        if done:
            spot = om.spot(U) or t.spot
            legs = [{**l, "exit_price": float(done[l["leg"]]), "exit_spot": spot}
                    if l["leg"] in done and l.get("exit_price") is None else l for l in t.legs]
            with db.begin() as conn:
                conn.execute(update(dp_trades).where(dp_trades.c.id == t.id, dp_trades.c.status == "open").values(
                    legs=legs, fees_usd=lv.totals(legs)[1]))
        msg = f"Overnight ETH call spread #{t.id} (live) {why}: could not close every leg - {err}"
        rm.log_decision(U, "DAILY_PREMIUM_ERROR", msg, {"trade_id": t.id}, strategy="daily_premium")
        app_logger.log_error("daily_premium", msg)
        raise ValueError(msg)
    return done


def close_trade(t, why="manual"):
    """Close an open trade (paper: at the live bid/ask; live: real orders). t = its dp_trades row."""
    if datetime.now(timezone.utc) >= _utc(t.expiry):
        raise ValueError("The option has expired; the trade settles by itself within a few minutes.")
    if t.mode == "live":
        names = {l["leg"] for l in t.legs if l.get("exit_price") is None}
        exits = _live_close(t, names, why) if names else {}
        pnl = _finish(t, "closed", om.spot(U) or t.spot, exits, why)
        return {"ok": True, "message": f"Overnight ETH call spread #{t.id} closed (live): P&L {pnl:.2f} USD"}
    q = om.tickers(U)
    ask_leg = lambda l: (q.get(l["symbol"]) or {})
    exits = {}
    for l in t.legs:
        if l.get("exit_price") is not None:
            continue                   # closed by hand earlier: _finish keeps its exit
        x = ask_leg(l).get("ask" if l["action"] == "sell" else "bid")
        if l["action"] == "sell" and not x:
            raise ValueError("No seller for the sold option right now - try again in a minute.")
        exits[l["leg"]] = x or 0.0
    spot = om.spot(U) or t.spot
    pnl = _finish(t, "closed", spot, exits, why)
    return {"ok": True, "message": f"Overnight ETH call spread #{t.id} closed (paper): P&L {pnl:.2f} USD"}


def close_legs(t, names, why="manual"):
    """Close some legs of an open trade (paper: at the live bid/ask; live: real orders); the trade stays open with
    the rest. The closed legs get exit_price / exit_spot; _finish books them when the trade ends."""
    if datetime.now(timezone.utc) >= _utc(t.expiry):
        raise ValueError("The option has expired; the trade settles by itself within a few minutes.")
    todo = {l["leg"] for l in t.legs if l["leg"] in names and l.get("exit_price") is None}
    live = _live_close(t, todo, why) if t.mode == "live" and todo else None
    q = om.tickers(U) if live is None else {}
    spot = om.spot(U) or t.spot
    legs, done = [], []
    for l in t.legs:
        if l["leg"] in todo:
            x = live[l["leg"]] if live is not None else (q.get(l["symbol"]) or {}).get(
                "ask" if l["action"] == "sell" else "bid")
            if l["action"] == "sell" and not x and live is None:
                raise ValueError("No seller for the sold option right now - try again in a minute.")
            l = {**l, "exit_price": float(x or 0.0), "exit_spot": spot}
            done.append(f"{l['action']} {l['strike']:g} @ {l['exit_price']:g}")
        legs.append(l)
    if not done:
        raise ValueError("Nothing to close: those legs are already closed.")
    note = ((t.note + " ") if t.note else "") + f"{why}: closed {', '.join(done)} at ETH {spot:,.2f}."
    with db.begin() as conn:
        conn.execute(update(dp_trades).where(dp_trades.c.id == t.id, dp_trades.c.status == "open").values(
            legs=legs, note=note, **({"fees_usd": lv.totals(legs)[1]} if t.mode == "live" else {})))
    rm.log_decision(U, "DAILY_PREMIUM_CLOSE", f"Overnight ETH call spread #{t.id}: {note}", {"trade_id": t.id},
                    strategy="daily_premium")
    return {"ok": True, "message": f"Overnight ETH call spread #{t.id}: closed {', '.join(done)} ({t.mode or 'paper'})."}


def run_pass(now=None):
    now = now or datetime.now(timezone.utc)
    _settle(now)                       # also when switched off: an open trade must still finish
    if get_settings()["enabled"]:
        _enter(now)
    import entry_now as en             # Next trades -> Trade now
    en.process({"overnight": _entry_now}, now)


def info():
    s = get_settings()
    with db.begin() as conn:
        rows = conn.execute(select(dp_trades).where(dp_trades.c.strategy == STRATEGY)).all()
    pnls = [r.pnl_usd or 0 for r in rows if r.status in ("expired", "closed")]
    wins = sum(1 for x in pnls if x > 0)
    opened = [{"id": r.id, "entry": r.opened_at and _utc(r.opened_at).isoformat(), "lots": r.lots, "spot": r.spot,
               "credit": r.credit, "legs": r.legs, "max_loss_usd": r.max_loss_usd, "max_profit_usd": r.max_profit_usd,
               "loss_double": bool(r.loss_double)}
              for r in sorted(rows, key=lambda r: r.id) if r.status == "open"]
    return {"settings": s, "mode": s["mode"], "next_entry": next_entry().isoformat(),
            "entries": [t.isoformat() for t in _entry_times(datetime.now(timezone.utc))],
            "open": len(opened), "open_trades": opened,
            "stats": {"trades": len(pnls), "wins": wins, "pnl": round(sum(pnls), 2),
                      "win_rate": round(100 * wins / len(pnls), 1) if pnls else None}}
