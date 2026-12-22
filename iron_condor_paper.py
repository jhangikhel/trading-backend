"""
Iron Condor section - evening iron condor / iron butterfly (PAPER ONLY)
=======================================================================
One trade per coin (BTC, ETH) a day, on Delta's daily option:
  * Entry at entry_hour_utc (default 16:00 UTC = 21:30 IST). An evening entry
    (13-17 UTC) takes the option that expires the next day at 12:00 UTC (17:30
    IST) and is held overnight; a daytime entry (0-10 UTC) takes the same day's.
    The trade is placed at hh:05 (21:35 IST), when the entry hour's first
    5-minute candle has closed: the backtest prices the entry at that candle's
    close, and the live trade reads the same candles (the perp's 5-minute closes
    for the price, the price history and the filters) as the backtest.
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
  * Take profit when the profit if closed now reaches tp x the credit (tp empty =
    held to expiry); optional stop when the loss reaches sl x the credit. Checked once per 5-minute candle,
    as in the backtest (iron_condor_bt.py). Otherwise settled at expiry at
    Delta's own settlement value of each option (Delta settles on the average of
    its index over the last 30 minutes; the backtest uses the same values). Delta
    charges its fee on the options that expire in the money (both use bt.fee).
  * Size: max loss at entry (widest wing - credit + fees) = risk_pct of the
    strategy capital (capital_pct of the paper account), never more than
    max_loss_usd.

  * Rules taken over from Daily Premium:
    - option-price filter: skip when the straddle's expected move is below
      min_iv_rv x (options cheap) or above max_iv_rv x the move the last 3 days'
      5-minute price swings imply;
    - max_pre_move: skip when the price already moved more than this x EM since
      00:00 UTC;
    - losing-streak pause (pause_days): no new trade on a day when the strategy's
      running result in R (its backtest over the last 40 days, so skipped trades
      still count) is below its average of the last pause_days settled days.
  * Quiet-day skip (min_quiet_range, OFF by default): skip when the price's range
    (high - low of the 5-minute closes) over the last quiet_hours hours is below
    min_quiet_range x EM. Tested at 0.7 x over 12 hours: in 2025-2026 it cut the
    big losses and raised the return, but on 2024 (not used to pick it) it cost a
    third of the profit, so it is left off.
  * IV sizing (iv_rank_below / iv_rv24_above, ON by default): the trade is still
    taken, at iv_size (0.5) x the normal contracts, when
    - the at-the-money implied volatility (Black-Scholes, r = 0, average of the
      call and the put) is in the lowest iv_rank_below (0.2) of the entry IVs of
      the last 30 days (IV rank; needs 15 of them), or
    - it is above iv_rv24_above (1.4) x the volatility of the last 24 hours'
      5-minute closes (the options price a move the market has not made yet).
    In the 2024-2026 backtest those trades lost money as a group; at half size
    the return, the average month and the drawdown improved in all three years,
    with the same trades and win rate. The losing-streak pause works in R, so it
    is not changed by the size.

Defaults (rules version 2, the 2025-2026 backtest with the Daily Premium rules):
21:30 IST iron butterfly, wings 1.5 x EM, held to expiry (no take profit, stop or
adjustment), skip when options are cheap (below 0.9 x the recent move), 8-day
losing-streak pause, risk 5% of the strategy capital per trade, half size on
the IV days above. Version 1 was
"study version B" of research/dp_condor_fly.py (iron condor, k 0.8, w 1.0, close
the tested side at 0.25 x EM, take profit 70%), which lost money in 2025.

Trades are kept in ic_trades. Fills are the live bid/ask; no order is ever sent
to the exchange and the result is not part of the account P&L.
"""
import json
import math
import threading
from concurrent.futures import ThreadPoolExecutor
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
ENTRY_DELAY = 300        # seconds after the entry hour: the trade is placed when its first 5-minute candle has
                         # closed, the prices the backtest takes for the entry
SETTLE_DELAY_MIN = 6     # first look for Delta's settlement this long after expiry
SETTLE_WAIT_MIN = 30     # Delta's settlement still not published this long after expiry: its rule from the index
INDEX = {"BTC": ".DEXBTUSD", "ETH": ".DEETHUSD"}   # Delta's settlement index of each coin's options
LAST_HOUR = 3600         # no adjustment this close to expiry
CHECK_SECONDS = 15
RULES_VERSION = 2        # stored settings of an older version take the new defaults, keeping KEEP_ON_UPGRADE
DEFAULTS = {"enabled": False, "coins": ["BTC", "ETH"], "structure": "fly", "entry_hour_utc": 16,
            "k": 0.8, "w": 1.5, "adjust": "none", "trigger": 0.25, "tp": None, "sl": None,
            "min_iv_rv": 0.9, "max_iv_rv": None, "max_pre_move": None, "pause_days": 8,
            "min_quiet_range": None, "quiet_hours": 12,
            "iv_rank_below": 0.2, "iv_rv24_above": 1.4, "iv_size": 0.5,
            "risk_pct": 5.0, "max_loss_usd": 400.0, "capital_pct": 20.0, "max_lots": 1000,
            "rules_version": RULES_VERSION}
KEEP_ON_UPGRADE = ("enabled", "coins", "capital_pct", "max_lots")
LIMITS = {"k": (0.2, 3.0), "w": (0.25, 4.0), "trigger": (0.0, 3.0), "tp": (0.1, 0.95), "sl": (0.25, 10.0),
          "min_iv_rv": (0.1, 5.0), "max_iv_rv": (0.1, 5.0), "max_pre_move": (0.1, 10.0), "pause_days": (2, 30),
          "min_quiet_range": (0.1, 3.0), "quiet_hours": (2, 48),
          "iv_rank_below": (0.01, 0.99), "iv_rv24_above": (0.5, 5.0), "iv_size": (0.1, 1.0),
          "risk_pct": (0.5, 50.0), "capital_pct": (1.0, 100.0), "max_lots": (1, 10000)}
OPTIONAL = ("tp", "sl", "max_loss_usd", "min_iv_rv", "max_iv_rv", "max_pre_move", "pause_days",
            "min_quiet_range", "iv_rank_below", "iv_rv24_above")   # empty = off
IV_KEYS = ("iv_rank_below", "iv_rv24_above", "iv_size")   # size only: the backtest R (and so the pause) is the same
IV_RANK_DAYS = 30        # entry IVs behind the IV rank
IV_RANK_MIN = 15         # ... at least this many of them
RV_HOURS = 24            # realized volatility window of iv_rv24
PAUSE_LOOKBACK_DAYS = 40   # days of backtested trades behind the losing-streak pause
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
    if row is not None and int(d.get("rules_version") or 1) < RULES_VERSION:
        d = {k: d[k] for k in KEEP_ON_UPGRADE if k in d}       # older rules: the new tested defaults apply
    return {k: d.get(k, v) for k, v in DEFAULTS.items()}, row is not None


def get_settings():
    return _load()[0]


def clean_settings(updates, base):
    """base + the valid updates; ValueError on a bad value. Shared with the backtest."""
    s = dict(base)
    for k, v in (updates or {}).items():
        if k not in DEFAULTS or k == "rules_version":
            continue
        if k in OPTIONAL and v in (None, "", 0):
            s[k] = None
            continue
        if v is None:
            continue
        if k in LIMITS:
            lo, hi = LIMITS[k]
            v = float(v)
            if not lo <= v <= hi:
                raise ValueError(f"{k} must be between {lo:g} and {hi:g}.")
            v = int(v) if k in ("max_lots", "pause_days", "quiet_hours") else v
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
    if s.get("min_iv_rv") and s.get("max_iv_rv") and float(s["min_iv_rv"]) >= float(s["max_iv_rv"]):
        raise ValueError("The 'options cheap' level must be below the 'options expensive' level.")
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


def entry_start(s, now):
    """Today's entry time: the entry hour + ENTRY_DELAY (hh:05)."""
    return now.replace(hour=int(s["entry_hour_utc"]), minute=0, second=0, microsecond=0) + timedelta(seconds=ENTRY_DELAY)


def next_entry(s=None, now=None):
    s = s or get_settings()
    now = now or datetime.now(timezone.utc)
    t = entry_start(s, now)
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


def quiet_range(closes, em, hours):
    """High - low of the last `hours` hours of 5-minute closes, in EM; None with under half the candles."""
    return (max(closes) - min(closes)) / em if em and len(closes) >= int(hours) * 6 else None


def _bs(S, K, T, sig, typ):
    N = lambda x: 0.5 * (1 + math.erf(x / math.sqrt(2)))
    d1 = (math.log(S / K) + sig * sig * T / 2) / (sig * math.sqrt(T))
    d2 = d1 - sig * math.sqrt(T)
    return S * N(d1) - K * N(d2) if typ == "call" else K * N(-d2) - S * N(-d1)


def implied_vol(price, S, K, hours, typ):
    """Black-Scholes implied volatility (annual, r = 0) by bisection; None when the price has no time value."""
    T = (hours or 0) / 8760
    if not price or not S or not K or T <= 0 or price <= max(0.0, (S - K) if typ == "call" else (K - S)) + 1e-9:
        return None
    lo, hi = 0.01, 6.0
    for _ in range(60):
        mid = (lo + hi) / 2
        lo, hi = (lo, mid) if _bs(S, K, T, mid, typ) > price else (mid, hi)
    return (lo + hi) / 2


def atm_iv(spot, strike, hours, call, put):
    """Average implied volatility of the at-the-money call and put (marks); None without both."""
    a, b = implied_vol(call, spot, strike, hours, "call"), implied_vol(put, spot, strike, hours, "put")
    return (a + b) / 2 if a and b else None


def iv_rank(iv, hist):
    """Share of the earlier entry IVs (hist) below iv; None with fewer than IV_RANK_MIN of them."""
    h = [x for x in hist if x]
    return sum(1 for x in h if x < iv) / len(h) if iv and len(h) >= IV_RANK_MIN else None


def iv_size_rule(s, rank, iv_rv24):
    """(share of the normal contracts, reason or None), shared with the backtest: iv_size when the IV
    rank is below iv_rank_below or the IV is above iv_rv24_above x the last 24 hours' realized volatility."""
    why = []
    if s.get("iv_rank_below") and rank is not None and rank < float(s["iv_rank_below"]):
        why.append(f"IV low vs the last {IV_RANK_DAYS} days (rank {rank:.2f}, below {float(s['iv_rank_below']):g})")
    if s.get("iv_rv24_above") and iv_rv24 is not None and iv_rv24 > float(s["iv_rv24_above"]):
        why.append(f"IV {iv_rv24:.2f}x the last {RV_HOURS} hours' realized volatility "
                   f"(above {float(s['iv_rv24_above']):g}x)")
    if not why:
        return 1.0, None
    m = float(s.get("iv_size") or 0.5)
    return m, f"{m:g}x size: " + "; ".join(why) + "."


def perp_closes(u, te, quiet_hours=12):
    """{candle start: close} of the perp's 5-minute candles the entry at candle te reads (te's own included):
    the history behind the filters, as iron_condor_bt.Book holds it."""
    qh = int(quiet_hours or 12)
    return bt._candles(bt.PERP[u], te - max(bt.VOL_DAYS * 24, qh, RV_HOURS) * 3600, te + bt.BAR)


def market_now(rows, te, spot, em, hours, quiet_hours=12):
    """{iv_rv, pre_move, quiet_range, rv24} at the entry candle te (rows: perp_closes), measured as
    iron_condor_bt.market does: the straddle's expected move / the move the last VOL_DAYS days of 5-minute
    closes imply over `hours` (to expiry); the move since 00:00 UTC in EM; the price range of the last
    quiet_hours hours in EM; the annual volatility of the last RV_HOURS hours' 5-minute closes. The windows
    are the candles before te, as in the backtest."""
    qh = int(quiet_hours or 12)
    sig = bt.realized_sigma([rows[t] for t in sorted(rows) if te - bt.VOL_DAYS * 86400 <= t < te])
    em_real = bt.expected_move(spot, sig, hours) if sig else None
    t0 = rows.get(te - te % 86400)
    return {"iv_rv": em / em_real if em_real else None, "pre_move": abs(spot - t0) / em if t0 else None,
            "quiet_range": quiet_range([rows[t] for t in rows if te - qh * 3600 <= t < te], em, qh),
            "rv24": bt.realized_sigma([rows[t] for t in sorted(rows) if te - RV_HOURS * 3600 <= t < te])}


def market_filters(s, m):
    """The Daily Premium entry filters (shared with the backtest): a skip reason, or None."""
    iv = m.get("iv_rv")
    if s.get("min_iv_rv") and iv is not None and iv < float(s["min_iv_rv"]):
        return (f"Options are cheap vs the last {bt.VOL_DAYS} days' moves (priced move {iv:.2f}x the recent move, "
                f"needs {float(s['min_iv_rv']):g}x).")
    if s.get("max_iv_rv") and iv is not None and iv > float(s["max_iv_rv"]):
        return (f"Options are expensive vs the last {bt.VOL_DAYS} days' moves (priced move {iv:.2f}x the recent "
                f"move, max {float(s['max_iv_rv']):g}x).")
    if s.get("max_pre_move") and (m.get("pre_move") or 0) > float(s["max_pre_move"]):
        return (f"The price already moved {m['pre_move']:.2f}x the expected move since 00:00 UTC "
                f"(max {float(s['max_pre_move']):g}x).")
    if s.get("min_quiet_range"):
        qh, lvl, q = int(s.get("quiet_hours") or 12), float(s["min_quiet_range"]), m.get("quiet_range")
        if q is None:
            return f"Quiet-day skip: not enough price history for the last {qh} hours."
        if q < lvl:
            return (f"Quiet market: the price moved only {q:.2f}x the expected move in the last {qh} hours "
                    f"(needs {lvl:g}x).")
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
    # the price: the perp's close of the entry hour's first 5-minute candle (the backtest's entry price);
    # an estimate before the entry uses the last closed candle
    te = int(entry.timestamp()) - ENTRY_DELAY if now >= entry else (int(now.timestamp()) // bt.BAR - 1) * bt.BAR
    rows = perp_closes(u, te, s.get("quiet_hours"))
    spot = rows.get(te)
    if spot is None:
        if not p["estimate"]:
            raise NotReady("The entry candle's price is not available yet.")
        spot = rows[max(rows)] if rows else om.spot(u)
    hours = (exp.timestamp() - te - bt.BAR) / 3600      # from the candle's close, as in the backtest
    ch = om.chain(u, iso)
    book = {t: {r["strike"]: r[t] for r in ch["rows"] if r[t] and r[t].get("mark")} for t in ("call", "put")}
    got, why = pick(u, s, spot, *({k: q["mark"] for k, q in book[t].items()} for t in ("call", "put")))
    p["spot"] = spot
    if got is None:
        p["problems"].append(why)
        return p
    p.update(expected_move=got["em"], atm=got["atm"])
    m = market_now(rows, te, spot, got["em"], hours, s.get("quiet_hours"))
    p.update(iv_rv=m["iv_rv"], pre_move=m["pre_move"], quiet_range=m["quiet_range"])
    iv = atm_iv(spot, got["atm"], hours, book["call"][got["atm"]]["mark"], book["put"][got["atm"]]["mark"])
    ivh = iv_history_now(s, exp, now)
    rank = iv_rank(iv, ivh["hist"].get(u) or []) if ivh and ivh.get("hist") else None
    iv_rv24 = iv / m["rv24"] if iv and m.get("rv24") else None
    size, size_note = iv_size_rule(s, rank, iv_rv24)
    p.update(iv_atm=iv, iv_rank=rank, iv_rv24=iv_rv24, size=size, size_note=size_note,
             iv_rank_note=ivh.get("message") if ivh and not ivh.get("hist") else None)
    why = market_filters(s, m)
    if why:
        p["problems"].append(why)          # the legs are still filled in, to show what the trade would be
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
    lots = int(max(0, min(_lots_cap(s), int(budget / loss1))) * size)   # IV sizing after every cap
    if lots < 1:
        p["problems"].append("The capital is too small for one contract"
                             + (f" at {size:g}x size." if size < 1 else "."))
    for l in legs:
        l["contracts"] = lots
    p.update(lots=lots, credit=credit, width=width, entry_fees=fee1 * cv * lots, max_loss_usd=loss1 * lots,
             max_profit_usd=(credit - fee1) * cv * lots,
             take_profit_usd=float(s["tp"]) * credit * cv * lots if s["tp"] else None,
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
    start = entry_start(s, now)
    if not start <= now < start + timedelta(minutes=WINDOW_MIN):
        return
    day = expiry_for(start).strftime("%Y-%m-%d")
    with db.begin() as conn:
        if conn.execute(select(ic_trades.c.id).where(ic_trades.c.underlying == u, ic_trades.c.trade_day == day)).first():
            return
    pz = pause_now(s, start.strftime("%Y-%m-%d"))
    if pz and pz.get("computing"):
        if now < start + timedelta(minutes=RETRY_MIN):
            return                    # still being worked out: try again on the next pass
        pz = None                     # not ready in time: trade as normal
    if pz and pz.get("paused"):
        tid = _insert(u, day, "skipped", {"expiry": expiry_for(start).isoformat()}, s, pz["message"])
        rm.log_decision(u, "IRON_CONDOR_SKIP", f"Iron condor {u} #{tid} skipped: {pz['message']}", None,
                        strategy="iron_condor")
        return
    ivh = iv_history_now(s, expiry_for(start), now)
    if ivh and ivh.get("computing") and now < start + timedelta(minutes=RETRY_MIN):
        return                        # IV rank still being worked out: try again on the next pass
    try:
        p = plan(u, now, s)
    except Exception as e:     # missing quote, network: try again on the next pass, then give up for today
        if now < start + timedelta(minutes=RETRY_MIN):
            return
        p = {"problems": [f"No usable prices: {e}"], "expiry": expiry_for(start).isoformat()}
    if p["problems"]:
        note = " ".join(p["problems"])
        if p.get("iv_rv") is not None and "recent move" not in note:
            note += f" Options {p['iv_rv']:.2f}x the recent move."
        tid = _insert(u, day, "skipped", {k: p.get(k) for k in ("expiry", "spot", "expected_move")}, s, note)
        rm.log_decision(u, "IRON_CONDOR_SKIP", f"Iron condor {u} #{tid} skipped: {note}", None, strategy="iron_condor")
        return
    tid = _insert(u, day, "open", p, s, p.get("size_note"))
    _checked[tid] = int(now.timestamp()) // bt.BAR      # first check on the next candle
    legs = ", ".join(f"{l['action']} {l['strike']:g}{'C' if l['leg'].endswith('call') else 'P'} @ {l['price']:,.2f}"
                     for l in p["legs"])
    rm.log_decision(u, "IRON_CONDOR_OPEN",
                    f"{STRUCTURES[s['structure']]} {u} #{tid} (paper): {legs}; {p['lots']} contracts, "
                    f"max loss {p['max_loss_usd']:.2f} USD"
                    + (f"; options {p['iv_rv']:.2f}x the recent move" if p.get("iv_rv") is not None else "")
                    + (f"; {p['size_note']}" if p.get("size_note") else ""),
                    {"trade_id": tid, "iv_rv": p.get("iv_rv"), "iv_atm": p.get("iv_atm"), "iv_rank": p.get("iv_rank"),
                     "iv_rv24": p.get("iv_rv24"), "size": p.get("size")}, strategy="iron_condor")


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


def delta_settlement(symbol):
    """Delta's settlement value of an expired option, USD per coin (0 = expired worthless); None while Delta
    has not published it (still live, not settled yet) or with no such option. Raises on a network error.
    Shared with the backtest."""
    for k in range(3):
        try:
            r = bt._sess.get(f"{bt.BASE}/products/{symbol}", timeout=20)
            if r.status_code in (400, 404):             # invalid_contract: never listed
                return None
            r.raise_for_status()
            p = r.json().get("result") or {}
            v = p.get("settlement_price")
            return float(v) if p.get("state") == "expired" and v not in (None, "") else None
        except Exception:
            if k == 2:
                raise
            time.sleep(1 + 2 * k)


def index_settlement(u, texp):
    """Delta's settlement rule from its index: the average of the index's 1-minute closes of the 30 minutes
    before expiry (texp, UTC timestamp); None with fewer than 25 of them. Shared with the backtest."""
    r = bt._sess.get(f"{bt.BASE}/history/candles", params={"resolution": "1m", "symbol": INDEX[u],
                                                         "start": texp - 1800, "end": texp}, timeout=20)
    r.raise_for_status()
    px = [float(x["close"]) for x in r.json().get("result") or []
          if texp - 1800 <= int(x["time"]) < texp and x.get("close") is not None]
    return sum(px) / len(px) if len(px) >= 25 else None


def price_from_settled(strike, typ, value):
    """The settlement price from an option settled in the money: call strike + value, put strike - value."""
    return strike + value if typ == "call" else strike - value


def _intrinsic(l, px):
    return max((px - l["strike"]) * (1 if l["leg"].endswith("call") else -1), 0.0)


def settle_legs(t, now):
    """(settlement price, {leg: settled value}, source) of an expired trade's open legs: Delta's published
    settlement value of each option (the price is worked out from one settled in the money); still not
    published SETTLE_WAIT_MIN after expiry, Delta's rule from its index (index_settlement). NotReady before."""
    u, exp = t.underlying, _utc(t.expiry)
    legs = _open_legs(t)
    try:
        vals = {l["leg"]: delta_settlement(l["symbol"]) for l in legs}
    except Exception:
        vals = {l["leg"]: None for l in legs}
    if legs and all(v is not None for v in vals.values()):
        itm = next((l for l in legs if vals[l["leg"]] > 0), None)
        if itm is not None:
            return price_from_settled(itm["strike"], itm["leg"].split("_")[1], vals[itm["leg"]]), vals, "Delta"
        try:                                            # all expired worthless: the price only for the note
            px = index_settlement(u, int(exp.timestamp()))
        except Exception:
            px = None
        return px, vals, "Delta"
    if now < exp + timedelta(minutes=SETTLE_WAIT_MIN):
        raise NotReady("Delta has not published the settlement yet.")
    try:
        px = index_settlement(u, int(exp.timestamp()))
    except Exception as e:
        raise NotReady(f"Settlement index not available yet ({e}).")
    if px is None:
        raise NotReady("Settlement index not available yet.")
    return px, {l["leg"]: _intrinsic(l, px) for l in legs}, "index"


def _manage(t, now, s):
    """Settle an expired trade, or check take profit, stop and adjustment of a running one."""
    u, exp = t.underlying, _utc(t.expiry)
    if now >= exp:
        if now < exp + timedelta(minutes=SETTLE_DELAY_MIN):
            return
        px, vals, src = settle_legs(t, now)
        if src == "Delta":
            why = (f"{u} settled at {px:,.2f} (Delta's settlement)." if px is not None
                   else f"{u} settled: every open option expired worthless (Delta's settlement).")
        else:
            why = (f"{u} settled at {px:,.2f} (Delta's settlement not published after {SETTLE_WAIT_MIN} minutes: "
                   f"the 30-minute average of its index).")
        _finish(t, "expired", px if px is not None else t.spot, vals, why)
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


# ---------------------------------------------------------------- losing-streak pause
_pause = {"key": None, "state": None, "running": False, "error_at": 0.0}
_data_lock = threading.Lock()      # the pause and the IV history read the same cached days: one at a time


def _pause_key(s, day):
    rules = {k: s.get(k) for k in DEFAULTS if k not in ("enabled", "pause_days", "capital_pct", "max_lots") + IV_KEYS}
    return day + json.dumps(rules, sort_keys=True, default=str) + str(s.get("pause_days"))


def _compute_pause(s, day, key):
    import iron_condor_bt as ib
    try:
        n = int(s["pause_days"])
        d = datetime.strptime(day, "%Y-%m-%d")
        frm = (d - timedelta(days=PAUSE_LOOKBACK_DAYS)).strftime("%Y-%m-%d")
        to = (d - timedelta(days=1)).strftime("%Y-%m-%d")
        with _data_lock:          # the trades the backtest's pause measures (also its 40-day warm-up)
            trades = ib.collect_trades(frm, to, {**s, "pause_days": None, "iv_rank_below": None})
        paused, gap = bt.pause_check(trades, n, day)
        if gap is None:
            msg = f"Not enough settled days yet for the {n}-day pause - trading."
        elif paused:
            msg = (f"Paused (losing streak): the strategy's running result is {-gap:.2f} R below its {n}-day "
                   f"average (R = one trade's max loss). Skipped days still count; trading resumes once they recover.")
        else:
            msg = f"Not paused: the strategy's running result is {gap:.2f} R above its {n}-day average."
        _pause["state"] = {"day": day, "paused": bool(paused), "gap_r": None if gap is None else round(gap, 3),
                           "days": n, "trades": len(trades), "message": msg, "key": key,
                           "worked_out_at": datetime.now(timezone.utc).isoformat()}
        rm.log_decision("BTC/ETH", "IRON_CONDOR_PAUSE", f"Iron condor {day}: {msg}", {"gap_r": gap, "days": n},
                        strategy="iron_condor")
    except Exception as e:
        _pause["error_at"] = time.time()
        _pause["state"] = {"day": day, "paused": False, "error": str(e), "key": key,
                           "message": f"Could not work out the losing-streak pause ({e}) - trading as normal, retrying."}
        app_logger.log_error("iron_condor", f"Iron condor pause check failed: {e}", {"traceback": traceback.format_exc()})
    finally:
        _pause["running"] = False


def pause_now(s, day, start=True):
    """The losing-streak pause for entries on `day` (UTC 'YYYY-MM-DD'): None = rule off, {"computing": True}
    = being worked out (in a background thread), else {"paused": bool, "message": ...}. start=False only reads."""
    if not s.get("pause_days"):
        return None
    key = _pause_key(s, day)
    st = _pause["state"]
    if st is not None and st.get("key") == key and not (st.get("error") and time.time() - _pause["error_at"] > 600):
        return {k: v for k, v in st.items() if k != "key"}
    if start and not _pause["running"]:
        _pause["running"] = True
        threading.Thread(target=_compute_pause, args=(dict(s), day, key), daemon=True, name="ic-pause").start()
    return {"computing": True, "day": day, "message": "Working out the losing-streak pause..."}


_ivh = {"key": None, "hist": None, "running": False, "error": None, "error_at": 0.0}


def _compute_iv_history(exp_day, hour, key):
    import iron_condor_bt as ib
    try:
        d = datetime.strptime(exp_day, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        jobs = [(u, d - timedelta(days=i)) for u in COINS for i in range(1, IV_RANK_DAYS + 1)]

        def one(job):
            try:
                return job[0], ib.entry_iv(job[0], job[1], hour), None
            except Exception as e:
                return job[0], None, e
        with _data_lock, ThreadPoolExecutor(4) as ex:
            got = list(ex.map(one, jobs))
        hist = {u: [iv for v, iv, _ in got if v == u and iv] for u in COINS}
        errors = [e for _, _, e in got if e is not None]
        msg = "IV rank: " + ", ".join(f"{u} {len(hist[u])} of the last {IV_RANK_DAYS} days" for u in COINS) + "."
        _ivh.update(key=key, hist=hist, message=msg, error=str(errors[0]) if errors else None,
                    error_at=time.time() if errors else 0.0)
        if errors:
            app_logger.log_error("iron_condor", f"Iron condor IV history: {len(errors)} days failed ({errors[0]})", None)
    except Exception as e:
        _ivh.update(key=key, hist=None, message=f"IV rank not available ({e}) - retrying.", error=str(e),
                    error_at=time.time())
        app_logger.log_error("iron_condor", f"Iron condor IV history failed: {e}", {"traceback": traceback.format_exc()})
    finally:
        _ivh["running"] = False


def iv_history_now(s, exp, now=None, start=True):
    """The entry IVs of the IV_RANK_DAYS expiry days before `exp` (the trade's expiry datetime) for the IV
    rank: {"hist": {coin: [iv, ...]}, "message"}; {"computing": True, "message"} while a background thread
    reads them from Delta's history (only settled days: the cache keeps whatever it fetched); None when the
    IV-rank rule is off. start=False only reads."""
    if not s.get("iv_rank_below"):
        return None
    now = now or datetime.now(timezone.utc)
    ready_at = exp - timedelta(days=1) + timedelta(minutes=SETTLE_DELAY_MIN)    # the last of those days settled
    if now < ready_at:
        return {"computing": True, "message": f"IV rank: worked out from {ready_at:%d %b %H:%M} UTC."}
    key = f"{exp:%Y-%m-%d}|{int(s['entry_hour_utc'])}"
    if _ivh["key"] == key and _ivh["hist"] is not None and not (_ivh["error"] and time.time() - _ivh["error_at"] > 600):
        return {"hist": _ivh["hist"], "message": _ivh.get("message")}
    if start and not _ivh["running"]:
        _ivh["running"] = True
        threading.Thread(target=_compute_iv_history, args=(exp.strftime("%Y-%m-%d"), int(s["entry_hour_utc"]), key),
                         daemon=True, name="ic-iv-history").start()
    return {"computing": True, "message": f"IV rank: reading the last {IV_RANK_DAYS} days of option prices..."}


# ---------------------------------------------------------------- loop / view
def run_pass(now=None):
    now = now or datetime.now(timezone.utc)
    s = get_settings()
    if s["enabled"] and s.get("pause_days"):
        try:                                                    # worked out ahead of the entry
            pause_now(s, next_entry(s, now).strftime("%Y-%m-%d"))
        except Exception as e:
            app_logger.log_error("iron_condor", f"Iron condor pause: {e}", {"traceback": traceback.format_exc()})
    if s["enabled"] and s.get("iv_rank_below"):
        try:                                                    # also ahead of the entry
            iv_history_now(s, expiry_for(next_entry(s, now)), now)
        except Exception as e:
            app_logger.log_error("iron_condor", f"Iron condor IV history: {e}", {"traceback": traceback.format_exc()})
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
        d.update(take_profit_usd=float(s["tp"]) * r.credit * cv[r.underlying] * r.lots if s["tp"] else None,
                 stop_loss_usd=float(s["sl"]) * r.credit * cv[r.underlying] * r.lots if s["sl"] else None,
                 adjust_at=_adjust_levels({**s, "structure": r.structure or "ic"}, r.legs, r.expected_move)
                 if r.adjustments == 0 else None)
        opens.append(d)
    return {"settings": s, "defaults": DEFAULTS, "mode": "paper", "coins": list(COINS),
            "next_entry": next_entry(s).isoformat(), "last_check": _last.get("checked_at"),
            "pause": pause_now(s, next_entry(s).strftime("%Y-%m-%d"), start=False),
            "last_error": _last.get("error"), "open_trades": opens,
            "stats": {"trades": len(pnls), "wins": wins, "pnl": round(sum(pnls), 2),
                      "win_rate": round(100 * wins / len(pnls), 1) if pnls else None}}
