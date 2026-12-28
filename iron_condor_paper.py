"""
Iron Condor section - evening iron condor / iron butterfly (paper or live)
==========================================================================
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
    strategy capital (capital_pct of the account's balance now, so the size grows and shrinks
    with it; account_usd set = of that fixed amount), never more than max_loss_usd when set.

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
  * No-trade weekdays (skip_weekdays, only in sections whose defaults have it -
    Gold): no trade on an option that expires on these UTC weekdays. The
    losing-streak pause still counts those days' trades, as Daily Premium does.
  * Days without the options-price check (iv_off_weekdays, same sections): on an
    option expiring on these weekdays min_iv_rv / max_iv_rv are not checked. Gold
    needs it for Saturday: the market is shut from Friday 21:00 UTC, so Saturday's
    option prices a small move and looks "cheap" against the weekdays' moves, yet
    those were the best days to sell.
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

Defaults (rules version 4, the 2025-2026 backtest with the Daily Premium rules):
21:30 IST iron butterfly, wings 1.5 x EM, held to expiry (no take profit, stop or
adjustment), skip when options are cheap (below 0.9 x the recent move), 8-day
losing-streak pause, risk 7.5% of the strategy capital per trade, half size on
the IV days above. Version 3 only raised the risk from version 2's 5% (2025-2026
backtest from $1,000: +$1,773 / 18.4% max drawdown at 5%, +$2,665 / 24.9% at 7.5%;
none of the rule changes studied raised the profit); a saved version-2 setting
keeps everything but risk_pct (RULE_CHANGES). Version 4 only moved the iron
condor shape's short strikes from 0.8 to 0.25 x EM (k, which the butterfly does
not read: its backtest is the same at both). At 16:00 UTC Delta's next-day chain
often has no strike 0.8 + 1.5 x EM out, so the condor skipped two thirds of the
days that passed the filters and earned little on the rest; 2024-01-01 to
2026-12-22 from $1,000, condor shape: +$97 / 28.0% max drawdown (237 trades) at
0.8, +$2,001 / 12.7% (410 trades) at 0.25, every year positive (2024 was not used
to pick it). Older settings keep everything but k (and risk_pct). Version 5 only
switched 2x after 3 losses on (double_after_losses, loss_double.py), version 6 only
switched it off again: in the 12 months to 2026-12-28 it added next to nothing (15 trades
of 184; from $200, without the contracts cap, +$360 / 37% max drawdown with it, +$349 / 31%
without). Older settings keep the rest. Version 7 sizes by % only: risk 3% of the capital
(was 7.5%), no $400 cap, and the capital follows the account's balance (was a fixed $1,000;
a saved amount other than that is kept). Version 8 only gives each structure its own 2x after
3 losses (double_by_structure; double_after_losses is the chosen structure's): on for the iron
condor, off for the butterfly (a 2x switched on in older settings stays on for their structure). In the 12 months to 2026-12-28 from $1,000 with the version 7
sizing it added $38 to the iron condor (+$608 against +$570, max drawdown 5.9% -> 5.3%, 4 of 153
trades doubled) and $16 to the butterfly at a deeper drawdown (17.8% -> 21.9%). Version 9 only
makes the iron condor the default structure (was the butterfly; saved settings switch to it once):
in the same 12 months it made +$608 against the butterfly's +$980, at 5.3% max drawdown against
17.8%. Version 1 was
"study version B" of research/dp_condor_fly.py (iron condor, k 0.8, w 1.0, close
the tested side at 0.25 x EM, take profit 70%), which lost money in 2025.

The engine is CondorSection: one per section, with its coins, option expiry,
tested defaults, tables and running state. SECTION below is the BTC/ETH Iron
Condor section; gold_condor_paper.py makes the Gold one with the same rules.

Trades are kept in ic_trades. Paper or live (setting "mode", Strategy control; going live
needs the phrase SELL OPTIONS and a saved API key). Paper: fills are the live bid/ask, no
order is sent and the result is not part of the account P&L. Live (live_options.py): every
leg is a real order on Delta (source = the section's key), bought legs first, a leg that
does not fill undoes the others; exits are real orders (sold legs first); Delta settles the
expiry itself and the trade is booked from its positions (P&L and fees as filled). Live
sizing: the capital comes from account_usd capped by the live balance (the live balance
when empty), and the contracts are capped by the section's own max_lots (options_trading.contracts_cap),
as in paper.
Each trade keeps the mode it opened in until it is done.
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
import live_options as lv
import loss_double as ld
import option_capital
import options_market as om
import risk_manager as rm
import trail_rules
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
INDEX = {"BTC": ".DEXBTUSD", "ETH": ".DEETHUSD", "XAUT": ".DEXAUTUSD"}   # Delta's settlement index of each coin's options
LAST_HOUR = 3600         # no adjustment this close to expiry
CHECK_SECONDS = 15
RULES_VERSION = 9        # stored settings of an older version take the new defaults, keeping KEEP_ON_UPGRADE
RULE_CHANGES = {3: ("risk_pct",), 4: ("k",), 5: ("double_after_losses",),
                6: ("double_after_losses",), 7: ("risk_pct", "max_loss_usd"),
                8: ("double_by_structure",), 9: ("structure",)}   # a version that changed only these defaults: older settings keep the rest
DEFAULTS = {"enabled": False, "coins": ["BTC", "ETH"], "structure": "ic", "entry_hour_utc": 16,
            "k": 0.25, "w": 1.5, "adjust": "none", "trigger": 0.25, "tp": None, "sl": None,
            "min_iv_rv": 0.9, "max_iv_rv": None, "max_pre_move": None, "pause_days": 8,
            "min_quiet_range": None, "quiet_hours": 12,
            "iv_rank_below": 0.2, "iv_rv24_above": 1.4, "iv_size": 0.5,
            "risk_pct": 3.0, "max_loss_usd": None, "capital_pct": 20.0, "account_usd": None, "max_lots": 1000,
            "double_by_structure": {"ic": True, "fly": False},   # 2x after 3 losses (loss_double.py), each
            "double_after_losses": True,   # structure its own (rules version 8); this one is the chosen structure's
            "rules_version": RULES_VERSION}
KEEP_ON_UPGRADE = ("enabled", "coins", "capital_pct", "account_usd", "max_lots")
LIMITS = {"k": (0.2, 3.0), "w": (0.25, 4.0), "trigger": (0.0, 3.0), "tp": (0.1, 0.95), "sl": (0.25, 10.0),
          "min_iv_rv": (0.1, 5.0), "max_iv_rv": (0.1, 5.0), "max_pre_move": (0.1, 10.0), "pause_days": (2, 30),
          "min_quiet_range": (0.1, 3.0), "quiet_hours": (2, 48),
          "iv_rank_below": (0.01, 0.99), "iv_rv24_above": (0.5, 5.0), "iv_size": (0.1, 1.0),
          "risk_pct": (0.5, 50.0), "capital_pct": (1.0, 100.0), "account_usd": (10.0, 10_000_000.0),
          "max_lots": (1, 10000)}
OPTIONAL = ("tp", "sl", "max_loss_usd", "min_iv_rv", "max_iv_rv", "max_pre_move", "pause_days",
            "min_quiet_range", "iv_rank_below", "iv_rv24_above",
            "account_usd")   # empty = off (account_usd: the paper account's balance now)
IV_KEYS = ("iv_rank_below", "iv_rv24_above", "iv_size")   # size only: the backtest R (and so the pause) is the same
IV_RANK_DAYS = 30        # entry IVs behind the IV rank
IV_RANK_MIN = 15         # ... at least this many of them
RV_HOURS = 24            # realized volatility window of iv_rv24
PAUSE_LOOKBACK_DAYS = 40   # days of backtested trades behind the losing-streak pause, 40 more at a time when they
PAUSE_LOOKBACK_MAX_DAYS = 400   # hold fewer settled days than pause_days, up to this (iron_condor_bt.pause_history)
DONE = ("expired", "take_profit", "stop_loss", "closed")
STRUCTURES = {"ic": "Iron condor", "fly": "Iron butterfly"}
WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
WEEKDAY_LISTS = {"skip_weekdays": "No-trade days", "iv_off_weekdays": "Days without the options-price check"}


class NotReady(Exception):
    """A price is missing right now - worth trying again in a few seconds."""


# ---------------------------------------------------------------- the rules
def pick(u, s, spot, calls, puts):
    """({structure, em, atm, sides: [(typ, short, long)]}, None) from {strike: mark} of calls and puts, or (None, reason).
    typ is "call" / "put"; strikes are the first listed at or beyond each target, as in the backtest.
    A price exactly halfway between two strikes takes the lower one as ATM, as the backtest's Book.atm does."""
    both = set(calls) & set(puts)
    atm = min(sorted(both), key=lambda k: abs(k - spot)) if both else None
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


def _weekday(day):
    """0 (Monday) .. 6 (Sunday) of a 'YYYY-MM-DD' string, date or datetime."""
    return (datetime.strptime(day, "%Y-%m-%d") if isinstance(day, str) else day).weekday()


def market_filters(s, m, expiry_day=None):
    """The Daily Premium entry filters (shared with the backtest): a skip reason, or None.
    expiry_day: the option's expiry day; on the weekdays in iv_off_weekdays the options-price check is off."""
    iv = m.get("iv_rv")
    if expiry_day is not None and _weekday(expiry_day) in (s.get("iv_off_weekdays") or []):
        iv = None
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


def weekday_skip(s, expiry_day):
    """A skip reason when the option expires on one of the no-trade weekdays (skip_weekdays), else None.
    expiry_day: 'YYYY-MM-DD' (UTC) or a date."""
    wd = _weekday(expiry_day)
    if wd in (s.get("skip_weekdays") or []):
        return f"No trades on options expiring on a {WEEKDAYS[wd]} (setting)."
    return None


def pnl_now(t, marks, spot):
    """P&L per coin if every open leg were closed at these marks (after half the spread and fees, as in the test)."""
    u = t.underlying
    pnl = 0.0
    for l in t.legs:
        sell = l["action"] == "sell"
        pnl -= bt.fee(t.spot, l["price"], u)
        if "exit_price" in l:
            x, s = l["exit_price"], l.get("exit_spot") or spot
        else:
            m = marks[l["symbol"]]
            h = bt.half_spread(u, m)
            x, s = (m + h) if sell else max(m - h, 0.0), spot
        pnl += (l["price"] - x) if sell else (x - l["price"])
        pnl -= bt.fee(s, x, u)
    return pnl


def _adjust_levels(s, legs, em):
    """{side: price at which that side is closed} for the adjustment, or None."""
    if s["adjust"] != "close":
        return None
    sh = {l["leg"].split("_")[1]: l["strike"] for l in legs if l["action"] == "sell"}
    trig = float(s["trigger"]) * em
    if s["structure"] == "fly":
        return {"call": sh["call"] + trig, "put": sh["put"] - trig}
    return {"call": sh["call"] - trig, "put": sh["put"] + trig}


def _utc(d):
    return d.replace(tzinfo=timezone.utc) if d.tzinfo is None else d


def _open_legs(t):
    return [l for l in t.legs if "exit_price" not in l]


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


def _book(t, prices, spot):
    """Legs with these exits added, P&L and fees in USD (P&L counts open legs at zero value)."""
    cv, lots = bt.CONTRACT_VALUE[t.underlying], t.lots
    legs, pnl, fees = [], 0.0, 0.0
    for l in t.legs:
        if l["leg"] in prices and "exit_price" not in l:
            l = {**l, "exit_price": float(prices[l["leg"]]), "exit_spot": spot}
        legs.append(l)
        fees += bt.fee(t.spot, l["price"], t.underlying) * cv * lots
        sgn = 1 if l["action"] == "sell" else -1
        if "exit_price" in l:
            pnl += sgn * (l["price"] - l["exit_price"]) * cv * lots
            fees += bt.fee(l["exit_spot"], l["exit_price"], t.underlying) * cv * lots
        else:
            pnl += sgn * l["price"] * cv * lots
    return legs, pnl - fees, fees


def delta_settlement(symbol, timeout=20, tries=3):
    """Delta's settlement value of an expired option, USD per coin (0 = expired worthless); None while Delta
    has not published it (still live, not settled yet) or with no such option. Raises on a network error.
    Shared with the backtest and options_trading.settle_expired."""
    for k in range(tries):
        try:
            r = bt._sess.get(f"{bt.BASE}/products/{symbol}", timeout=timeout)
            if r.status_code in (400, 404):             # invalid_contract: never listed
                return None
            r.raise_for_status()
            p = r.json().get("result") or {}
            v = p.get("settlement_price")
            return float(v) if p.get("state") == "expired" and v not in (None, "") else None
        except Exception:
            if k >= tries - 1:
                raise
            time.sleep(1 + 2 * k)


def index_settlement(u, texp, timeout=20):
    """Delta's settlement rule from its index: the average of the index's 1-minute closes of the 30 minutes
    before expiry (texp, UTC timestamp); None with fewer than 25 of them. Shared with the backtest."""
    r = bt._sess.get(f"{bt.BASE}/history/candles", params={"resolution": "1m", "symbol": INDEX[u],
                                                         "start": texp - 1800, "end": texp}, timeout=timeout)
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


def strategy_capital(s, table, live=False, day=None):
    """What the size of a trade expiring on `day` ('YYYY-MM-DD', default today) comes from: capital_pct of the
    starting account plus the section's own results before that day, as its backtest compounds (option_capital;
    table: the section's trades) - or capital_pct of account_usd (a fixed amount) when it is set. Shared with the
    backtest page (iron_condor_api). live: the live account, and never more than its available balance; None when
    the balance can't be read."""
    base = float(s.get("account_usd") or 0)
    if base:
        if live:
            eq, _ = lv.live_balance()
            if eq is None:
                return None
            base = min(base, eq)
        return base * float(s["capital_pct"]) / 100
    return option_capital.capital(s["capital_pct"], "live" if live else "paper", table,
                                  day or datetime.now(timezone.utc).strftime("%Y-%m-%d"))[0]


_data_lock = threading.Lock()      # the pause and the IV history read the same cached days: one at a time


def trade_view(r):
    d = dict(r._mapping)
    for k in ("expiry", "opened_at", "closed_at", "margin_at"):
        d[k] = db.iso(d.get(k))
    return d


def _hhmm_ist(h):
    m = (int(h) * 60 + 330) % 1440
    return f"{m // 60:02d}:{m % 60:02d}"


def _entry_hours_text(hours, expiry_hour):
    """'05:30-15:30 IST (same-day option) or 18:30-22:30 IST (next day's)' from the allowed UTC hours."""
    def runs(hs):
        out = []
        for h in hs:
            if out and h == out[-1][1] + 1:
                out[-1][1] = h
            else:
                out.append([h, h])
        return " / ".join(_hhmm_ist(a) if a == b else f"{_hhmm_ist(a)}-{_hhmm_ist(b)}" for a, b in out)
    same = [h for h in hours if h < expiry_hour]
    nxt = [h for h in hours if h > expiry_hour]
    parts = ([f"{runs(same)} IST (same-day option)"] if same else []) + ([f"{runs(nxt)} IST (next day's)"] if nxt else [])
    return " or ".join(parts)


# ---------------------------------------------------------------- one section
def entry_start(s, now):
    """Today's entry time: the entry hour + ENTRY_DELAY (hh:05)."""
    return now.replace(hour=int(s["entry_hour_utc"]), minute=0, second=0, microsecond=0) + timedelta(seconds=ENTRY_DELAY)


class CondorSection:
    """One condor section (paper or live): its coins (one daily option expiry hour for all of them), tested defaults,
    tables and running state. The rules are the functions above, shared by every section."""

    def __init__(self, key, title, coins, expiry_hour, entry_hours, defaults, limits, keep_on_upgrade,
                 settings_table, trades_table, rule_changes=None, balance_version=None):
        self.key = key                          # strategy name in the decision log, app-log source
        self.act = key.upper()                  # decision actions: <KEY>_OPEN, _SKIP, _DONE, ...
        self.title = title                      # "Iron condor" - in messages
        self.coins = tuple(coins)
        self.label = "/".join(self.coins)       # decision-log symbol of section-wide rows (settings, pause)
        self.expiry_hour = int(expiry_hour)     # UTC hour the daily option settles
        self.entry_hours = tuple(entry_hours)   # allowed UTC entry hours
        self.entry_hours_text = _entry_hours_text(self.entry_hours, self.expiry_hour)
        self.defaults = dict(defaults)          # with rules_version
        self.rules_version = int(self.defaults["rules_version"])
        self.limits = dict(limits)
        self.keep_on_upgrade = tuple(keep_on_upgrade)
        self.rule_changes = dict(rule_changes or {})   # {rules version: the only defaults it changed}
        self.settings_t, self.trades_t = settings_table, trades_table
        self.balance_version = balance_version  # rules version from which the capital follows the balance (_load)
        self._checked = {}            # {trade id: 5-minute candle of the last check}
        self._lock = threading.Lock()
        self._last = {"at": 0.0, "error": None, "checked_at": None}
        self._pause = {"key": None, "state": None, "running": False, "error_at": 0.0}
        self._ivh = {"key": None, "hist": None, "running": False, "error": None, "error_at": 0.0}

    def lots_cap(self, s):
        """Max contracts per leg, paper, live and in the backtest: the section's own max_lots (its real orders
        are held to the same: options_trading.contracts_cap)."""
        return int(s["max_lots"])

    def _log(self, symbol, what, msg, details=None):
        rm.log_decision(symbol, f"{self.act}_{what}", msg, details, strategy=self.key)

    # ------------------------------------------------------------ settings
    def _load(self):
        st = self.settings_t
        with db.begin() as conn:
            row = conn.execute(select(st.c.settings).where(st.c.id == 1)).first()
        d = row.settings if row and isinstance(row.settings, dict) else {}
        mode = d.get("mode") if d.get("mode") in lv.MODES else "paper"     # never reset by a rules upgrade
        old = int(d.get("rules_version") or 1)
        was = d.get("structure")     # the saved structure, before an upgrade drops it
        if row is not None and old < self.rules_version:
            changes = [self.rule_changes.get(v) for v in range(old + 1, self.rules_version + 1)]
            if all(changes):    # every newer version changed only some defaults: just those take the new values
                d = {k: x for k, x in d.items() if k != "rules_version" and not any(k in c for c in changes)}
            else:               # older rules: the new tested defaults apply
                d = {k: d[k] for k in self.keep_on_upgrade if k in d}
            if self.balance_version and old < self.balance_version and d.get("account_usd") == 1000.0:
                d.pop("account_usd")    # the old default amount: follow the account's balance now
        s = {**{k: d.get(k, v) for k, v in self.defaults.items()}, "mode": mode}
        if "double_by_structure" in self.defaults and not isinstance(d.get("double_by_structure"), dict) \
                and d.get("double_after_losses") is True:   # saved before each structure had its own 2x (rules
            s["double_by_structure"] = {**self.defaults["double_by_structure"],   # v8): it stays on for its structure
                                        (was if was in STRUCTURES else s["structure"]): True}
        return self._sync_double(s), row is not None

    def _sync_double(self, s):
        """A section with double_by_structure (Iron condor): each structure has its own 2x after 3 losses, and
        double_after_losses is the chosen structure's. Other sections (Gold condor) keep the one setting."""
        if "double_by_structure" in self.defaults:
            got = s.get("double_by_structure")
            by = {**self.defaults["double_by_structure"], **(got if isinstance(got, dict) else {})}
            s["double_by_structure"] = {k: bool(by.get(k)) for k in STRUCTURES}
            s["double_after_losses"] = s["double_by_structure"].get(s.get("structure"), False)
        return s

    def get_settings(self):
        return self._load()[0]

    def clean_settings(self, updates, base):
        """base + the valid updates; ValueError on a bad value. Shared with the backtest."""
        s = dict(base)
        for k, v in (updates or {}).items():
            if k == "mode" and v is not None:
                s[k] = lv.clean_mode(v)
                continue
            if k not in self.defaults or k in ("rules_version", "double_by_structure"):
                continue
            if k in OPTIONAL and v in (None, "", 0):
                s[k] = None
                continue
            if v is None:
                continue
            if k in self.limits:
                lo, hi = self.limits[k]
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
                if v not in self.entry_hours:
                    raise ValueError(f"Entry time must be {self.entry_hours_text}.")
            elif k == "structure":
                if v not in STRUCTURES:
                    raise ValueError("Structure must be ic (iron condor) or fly (iron butterfly).")
            elif k == "adjust":
                if v not in ("none", "close"):
                    raise ValueError("Adjustment must be none or close.")
            elif k == "coins":
                v = [u for u in self.coins if u in v]
                if not v:
                    raise ValueError(f"Choose at least one of {', '.join(self.coins)}.")
            elif k in WEEKDAY_LISTS:
                try:
                    v = sorted({int(x) for x in v})
                except (TypeError, ValueError):
                    raise ValueError(f"{WEEKDAY_LISTS[k]} must be a list of weekdays, 0 = Monday ... 6 = Sunday.")
                if any(not 0 <= x <= 6 for x in v):
                    raise ValueError(f"{WEEKDAY_LISTS[k]} must be weekdays 0 (Monday) to 6 (Sunday).")
            elif k in ("enabled", "double_after_losses"):
                v = bool(v)
            s[k] = v
        if s.get("min_iv_rv") and s.get("max_iv_rv") and float(s["min_iv_rv"]) >= float(s["max_iv_rv"]):
            raise ValueError("The 'options cheap' level must be below the 'options expensive' level.")
        if "double_by_structure" in self.defaults:   # each structure its own 2x: the update's map, and its
            by = dict(self._sync_double(dict(base))["double_by_structure"])   # double_after_losses for the
            got = (updates or {}).get("double_by_structure")                    # structure the settings end with
            if isinstance(got, dict):
                by.update({k: bool(got[k]) for k in STRUCTURES if got.get(k) is not None})
            if (updates or {}).get("double_after_losses") is not None:
                by[s["structure"]] = bool(updates["double_after_losses"])
            s["double_by_structure"] = by
            s["double_after_losses"] = by[s["structure"]]
        return s

    def save_settings(self, updates):
        """updates may carry "phrase": switching to live (mode live and on) needs SELL OPTIONS and a saved
        API key (live_options.check_mode: PermissionError / ValueError)."""
        updates = dict(updates or {})
        phrase = updates.pop("phrase", None)
        cur, exists = self._load()
        s = self.clean_settings(updates, cur)
        lv.check_mode(cur, s, phrase)
        st = self.settings_t
        with db.begin() as conn:
            if exists:
                conn.execute(update(st).where(st.c.id == 1).values(settings=s, updated_at=db.now_utc()))
            else:
                conn.execute(insert(st).values(id=1, settings=s, updated_at=db.now_utc()))
        changed = {k: s[k] for k in s if s[k] != cur.get(k)}
        if changed:
            self._log(self.label, "SETTINGS", f"{self.title} settings changed: {changed}", changed)
        return s

    def reset_settings(self):
        """Back to the tested defaults; On/Off and Paper/Live are kept (a reset never starts or stops real trading)."""
        cur = self.get_settings()
        return self.save_settings({**self.defaults, "enabled": cur["enabled"], "mode": cur["mode"]})

    # ------------------------------------------------------------ the plan
    def expiry_for(self, entry):
        """The option an entry at this time trades: the same day's, or the next day's after that day's expiry."""
        exp = entry.replace(hour=self.expiry_hour, minute=0, second=0, microsecond=0)
        return exp if entry.hour < self.expiry_hour else exp + timedelta(days=1)

    def next_entry(self, s=None, now=None):
        s = s or self.get_settings()
        now = now or datetime.now(timezone.utc)
        t = entry_start(s, now)
        return t if now < t + timedelta(minutes=WINDOW_MIN) else t + timedelta(days=1)

    def plan(self, u, now=None, s=None):
        """The next (or current) trade at live prices. Places nothing."""
        if u not in self.coins:
            raise ValueError(f"Coin must be one of {', '.join(self.coins)}.")
        s = s or self.get_settings()
        now = now or datetime.now(timezone.utc)
        entry = self.next_entry(s, now)
        exp = self.expiry_for(entry)
        p = {"underlying": u, "structure": s["structure"], "entry_time": entry.isoformat(),
             "trade_day": exp.strftime("%Y-%m-%d"), "expiry": exp.isoformat(), "estimate": now < entry,
             "problems": [], "legs": []}
        why = weekday_skip(s, exp.date())
        if why:
            p["problems"].append(why)
            return p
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
        ivh = self.iv_history_now(s, exp, now)
        rank = iv_rank(iv, ivh["hist"].get(u) or []) if ivh and ivh.get("hist") else None
        iv_rv24 = iv / m["rv24"] if iv and m.get("rv24") else None
        size, size_note = iv_size_rule(s, rank, iv_rv24)
        p.update(iv_atm=iv, iv_rank=rank, iv_rv24=iv_rv24, size=size, size_note=size_note,
                 iv_rank_note=ivh.get("message") if ivh and not ivh.get("hist") else None)
        why = market_filters(s, m, exp.date())
        if why:
            p["problems"].append(why)          # the legs are still filled in, to show what the trade would be
        legs, credit, fee1, width = [], 0.0, 0.0, 0.0
        for typ, k1, k2 in got["sides"]:
            bid, ask = book[typ][k1].get("bid"), book[typ][k2].get("ask")
            if not bid or not ask:
                raise NotReady("No live bid/ask for one of the strikes.")
            credit += bid - ask
            fee1 += bt.fee(spot, bid, u) + bt.fee(spot, ask, u)
            width = max(width, abs(k2 - k1))
            legs += [{"leg": f"long_{typ}", "symbol": book[typ][k2]["symbol"], "strike": k2, "action": "buy", "price": ask},
                     {"leg": f"short_{typ}", "symbol": book[typ][k1]["symbol"], "strike": k1, "action": "sell", "price": bid}]
        cv = bt.CONTRACT_VALUE[u]
        if credit <= 0 or width <= credit - fee1:
            p["problems"].append("No usable credit at live prices.")
            return p
        loss1 = (width - credit + fee1) * cv
        capital = strategy_capital(s, self.trades_t, s.get("mode") == "live", p["trade_day"])
        if capital is None:
            p["problems"].append(f"Live: {lv.live_balance()[1]}.")
            return p
        by_risk = int(capital * float(s["risk_pct"]) / 100 / loss1)

        def capped(n):      # the $ cap (max loss per trade), the contracts cap, then IV sizing after every cap
            if s["max_loss_usd"]:
                n = min(n, int(float(s["max_loss_usd"]) / loss1))
            return int(max(0, min(self.lots_cap(s), n)) * size)
        lots_1x = capped(by_risk)
        double = self.double_now(u, s)
        lots = capped(by_risk * ld.FACTOR) if double else lots_1x   # 2x after 3 losses: 2x before the caps
        if double and lots >= 1:
            p.update(loss_double=True, lots_1x=lots_1x, double_note=ld.lots_note(lots, lots_1x))
        if lots < 1:
            p["problems"].append("The capital is too small for one contract"
                                 + (f" at {size:g}x size." if size < 1 else "."))
        for l in legs:
            l["contracts"] = lots
        p.update(lots=lots, capital=capital, credit=credit, width=width, entry_fees=fee1 * cv * lots,
                 max_loss_usd=loss1 * lots,
                 max_profit_usd=(credit - fee1) * cv * lots,
                 take_profit_usd=float(s["tp"]) * credit * cv * lots if s["tp"] else None,
                 stop_loss_usd=float(s["sl"]) * credit * cv * lots if s["sl"] else None,
                 adjust_at=_adjust_levels(s, legs, got["em"]), legs=legs)
        return p

    def double_now(self, u, s):
        """2x after 3 losses (loss_double, setting double_after_losses): True when this section's next trade on
        coin u takes 2x the contracts, from the earlier trades of its slot (coin, entry hour, structure) in the
        section's mode (paper and live apart, as Daily premium: paper losses never double a real order). A live
        entry still being placed (opening) counts as not settled yet; a failed one is left out."""
        if not s.get("double_after_losses"):
            return False
        T = self.trades_t
        with db.begin() as conn:
            rows = conn.execute(select(T.c.lots, T.c.status, T.c.pnl_usd, T.c.loss_double).where(
                T.c.underlying == u, T.c.mode == (s.get("mode") or "paper"),
                T.c.entry_hour == int(s["entry_hour_utc"]), T.c.structure == s["structure"],
                T.c.lots >= 1, T.c.status.in_(DONE + ("open", "opening")))
                .order_by(T.c.opened_at.desc(), T.c.id.desc()).limit(20)).all()
        return ld.next_doubled(ld.live_history(rows[::-1], DONE))

    # ------------------------------------------------------------ entry
    def _insert(self, u, day, status, p, s, note=None):
        live = status in ("open", "opening")
        with db.begin() as conn:
            r = conn.execute(insert(self.trades_t).values(
                underlying=u, trade_day=day, entry_hour=int(s["entry_hour_utc"]), structure=s["structure"],
                mode=s.get("mode") or "paper", status=status, expiry=datetime.fromisoformat(p["expiry"]) if p.get("expiry") else None,
                lots=p.get("lots"), spot=p.get("spot"), expected_move=p.get("expected_move"),
                legs=p.get("legs") or None, credit=p.get("credit"), max_loss_usd=p.get("max_loss_usd"),
                max_profit_usd=p.get("max_profit_usd"), fees_usd=p.get("entry_fees"), adjustments=0, note=note,
                capital_usd=p.get("capital"),
                plock=trail_rules.enabled(self.key) if live else None,
                loss_double=True if live and p.get("loss_double") else None,
                opened_at=db.now_utc(), closed_at=None if live else db.now_utc()))
            return r.inserted_primary_key[0]

    def _skip(self, u, day, p, s, note):
        tid = self._insert(u, day, "skipped", p, s, note)
        self._log(u, "SKIP", f"{self.title} {u} #{tid} skipped: {note}")

    def _enter(self, u, now, s):
        start = entry_start(s, now)
        if not start <= now < start + timedelta(minutes=WINDOW_MIN):
            return
        exp = self.expiry_for(start)
        day = exp.strftime("%Y-%m-%d")
        T = self.trades_t
        with db.begin() as conn:
            if conn.execute(select(T.c.id).where(T.c.underlying == u, T.c.trade_day == day)).first():
                return
        why = weekday_skip(s, exp.date())
        if why:
            self._skip(u, day, {"expiry": exp.isoformat()}, s, why)
            return
        pz = self.pause_now(s, start, now=now)
        if pz and pz.get("computing"):
            if now < start + timedelta(minutes=RETRY_MIN):
                return                    # still being worked out: try again on the next pass
            pz = None                     # not ready in time: trade as normal
        if pz and pz.get("paused"):
            self._skip(u, day, {"expiry": exp.isoformat()}, s, pz["message"])
            return
        ivh = self.iv_history_now(s, exp, now)
        if ivh and ivh.get("computing") and now < start + timedelta(minutes=RETRY_MIN):
            return                        # IV rank still being worked out: try again on the next pass
        try:
            p = self.plan(u, now, s)
        except Exception as e:     # missing quote, network: try again on the next pass, then give up for today
            if now < start + timedelta(minutes=RETRY_MIN):
                return
            p = {"problems": [f"No usable prices: {e}"], "expiry": exp.isoformat()}
        if p["problems"]:
            note = " ".join(p["problems"])
            if p.get("iv_rv") is not None and "recent move" not in note:
                note += f" Options {p['iv_rv']:.2f}x the recent move."
            self._skip(u, day, {k: p.get(k) for k in ("expiry", "spot", "expected_move")}, s, note)
            return
        self._open(u, day, p, s, now)

    def _open(self, u, day, p, s, now, note=None):
        """Book the plan p (no problems) as the trade of `day` in the section's mode (live: real orders first -
        live_options.open_trade); note (Trade now) goes before its 2x and size notes. (trade id, log text)."""
        mode = s.get("mode") or "paper"
        note = " ".join(x for x in (note, p.get("double_note"), p.get("size_note")) if x) or None
        if mode == "live":
            tid = self._insert(u, day, "opening", p, s, note)
            legs, err = lv.open_trade(self.trades_t, tid, u, p, self.key, f"{self.title} {u} #{tid}")
            if legs is None:
                text = f"{self.title} {u} #{tid} (live): {err}"
                self._log(u, "FAILED" if "Undid" in err else "SKIP", text, {"trade_id": tid})
                return tid, text
            p = {**p, "legs": legs}
        else:
            tid = self._insert(u, day, "open", p, s, note)
        self._checked[tid] = int(now.timestamp()) // bt.BAR      # first check on the next candle
        legs = ", ".join(f"{l['action']} {l['strike']:g}{'C' if l['leg'].endswith('call') else 'P'} @ {l['price']:,.2f}"
                         for l in p["legs"])
        text = (f"{STRUCTURES[s['structure']]} {u} #{tid} ({mode}): {legs}; {p['lots']} contracts, "
                f"max loss {p['max_loss_usd']:.2f} USD"
                + (f"; options {p['iv_rv']:.2f}x the recent move" if p.get("iv_rv") is not None else "")
                + (f"; {p['double_note']}" if p.get("double_note") else "")
                + (f"; {p['size_note']}" if p.get("size_note") else ""))
        self._log(u, "OPEN", text,
                  {"trade_id": tid, "iv_rv": p.get("iv_rv"), "iv_atm": p.get("iv_atm"), "iv_rank": p.get("iv_rank"),
                   "iv_rv24": p.get("iv_rv24"), "size": p.get("size"), "capital": p.get("capital"),
                   "trade_now": bool(note)})
        return tid, text

    # ------------------------------------------------------------ Next trades -> Trade now
    def trade_now_key(self, s):
        """The key of this section on Next trades (entry_now): its structure in the Iron condor section, else "gc"."""
        return s.get("structure", "ic") if self.key == "iron_condor" else "gc"

    def _entry_now(self, r, now, s, age):
        """Next trades -> Trade now (entry_now.py): this coin's next entry taken now, at the prices of now (the
        preview's: the last closed 5-minute candle), with the entry's checks; booked as that entry's trade (its
        trade day), so it is not taken again at its time. (status, message, trade ids)."""
        import entry_now as en
        u, slot = r.underlying, en._utc(r.entry)
        if not s["enabled"]:
            return "skipped", f"The {self.title} section is off: nothing was opened.", None
        if (r.mode or "paper") != s["mode"]:
            return "skipped", (f"The {self.title} section trades {s['mode']} now, not {r.mode} as confirmed: "
                               f"nothing was opened."), None
        key = self.trade_now_key(s)
        if r.strategy != key:
            return "skipped", (f"The {self.title} section trades {STRUCTURES.get(s.get('structure'), key)} now: "
                               f"nothing was opened."), None
        if u not in s["coins"] or u not in self.coins:
            return "skipped", f"The {self.title} section no longer trades {u}: nothing was opened.", None
        start = self.next_entry(s, now)
        if slot != start:
            return "skipped", (f"The {slot:%d %b %H:%M} UTC entry is no longer the next one (now {start:%d %b %H:%M} "
                               f"UTC): nothing was opened."), None
        if now >= start - timedelta(seconds=ENTRY_DELAY):
            return "skipped", (f"The {start:%H:%M} UTC entry is due within minutes: the section takes it as "
                               f"scheduled."), None
        exp = self.expiry_for(start)
        day = exp.strftime("%Y-%m-%d")
        T = self.trades_t
        with db.begin() as conn:
            seen = conn.execute(select(T.c.id).where(T.c.underlying == u, T.c.trade_day == day)).first()
        if seen is not None:
            return "skipped", f"The {exp:%d %b} trade on {u} was already taken (#{seen.id}): nothing was opened.", None
        why = weekday_skip(s, exp.date())
        if why:
            return "skipped", f"Not opened - {why}", None
        # the losing-streak pause and the IV rank (size) are worked out once the trade before this one has
        # settled; before that they cannot be known, so nothing is opened (the scheduled entry would know them)
        pz = self.pause_now(s, start, now=now)
        if pz and pz.get("computing"):
            if now < self.pause_window(start)[1]:
                return "skipped", f"Not opened - {pz['message']} Press Trade now again after that.", None
            raise en.Retry("the losing-streak pause could not be worked out in time - press Trade now again.")
        if pz and pz.get("paused"):
            return "skipped", f"Not opened - {pz['message']}", None
        ivh = self.iv_history_now(s, exp, now)
        if ivh and ivh.get("computing"):
            ready = exp - timedelta(days=1) + timedelta(minutes=SETTLE_DELAY_MIN)
            if now < ready:
                return "skipped", (f"Not opened - the IV rank (it sets the size) is worked out from {ready:%d %b %H:%M} "
                                   f"UTC, once the trade before this entry has settled. Press Trade now again after "
                                   f"that."), None
            raise en.Retry("the IV rank (it sets the size) could not be worked out in time - press Trade now again.")
        try:
            p = self.plan(u, now, s)
        except Exception as e:     # missing quote, network: tried again on the next pass (as the scheduled entry)
            raise en.Retry(f"no usable prices ({e}).")
        if p["problems"]:
            return "skipped", "Not opened - " + " ".join(p["problems"]), None
        if p.get("trade_day") != day:
            return "skipped", f"The plan is for {p.get('trade_day')}, not {day}: nothing was opened.", None
        who = f"by {r.requested_by}, " if r.requested_by else ""
        note = f"Trade now ({who}{now:%d %b %H:%M} UTC): the {start:%d %b %H:%M} UTC entry taken early."
        tid, text = self._open(u, day, p, s, now, note)
        T = self.trades_t
        with db.begin() as conn:
            st = conn.execute(select(T.c.status).where(T.c.id == tid)).scalar()
        return ("done" if st == "open" else "failed" if st == "failed" else "skipped"), f"{note} {text}", [tid]

    # ------------------------------------------------------------ exit
    def exits(self, t, names, spot, why):
        """{leg name: price} to book the legs `names` at. Paper: the live bid/ask. Live: real orders
        (live_options.close_legs); when a leg could not be closed, the legs that were are saved with the trade
        and ValueError says what is still open."""
        if t.mode != "live":
            return _exit_prices(t, names)
        got, err = lv.close_legs(t.legs, {n: None for n in names}, self.key, f"{self.title} #{t.id}: {why}")
        done = {n: r["price"] for n, r in got.items() if r["full"]}
        if err:
            if done:
                legs, _, _ = _book(t, done, spot)
                T = self.trades_t
                with db.begin() as conn:
                    conn.execute(update(T).where(T.c.id == t.id, T.c.status == "open").values(
                        legs=legs, fees_usd=lv.totals(legs)[1]))
            msg = f"{self.title} {t.underlying} #{t.id} (live) {why}: could not close every leg - {err}"
            self._log(t.underlying, "ERROR", msg, {"trade_id": t.id})
            app_logger.log_error(self.key, msg)
            raise ValueError(msg)
        return done

    def _adjust(self, t, side, spot):
        names = {f"short_{side}", f"long_{side}"}
        legs, pnl, fees = _book(t, self.exits(t, names, spot, f"{side} side bought back"), spot)
        if t.mode == "live":
            fees = lv.totals(legs)[1]
        sh = next(l for l in t.legs if l["leg"] == f"short_{side}")
        note = ((t.note + " ") if t.note else "") + (
            f"{side.capitalize()} side bought back at {t.underlying} {spot:,.2f} (short strike {sh['strike']:g}).")
        T = self.trades_t
        with db.begin() as conn:
            n = conn.execute(update(T).where(T.c.id == t.id, T.c.status == "open").values(
                legs=legs, fees_usd=fees, adjustments=(t.adjustments or 0) + 1, note=note)).rowcount
        if n:
            self._log(t.underlying, "ADJUST", f"{self.title} {t.underlying} #{t.id}: {note}",
                      {"trade_id": t.id, "side": side})

    def _finish(self, t, status, spot, prices, why):
        legs, pnl, fees = _book(t, prices, spot)
        if t.mode == "live":                  # as filled: the live positions' P&L and fees
            pnl, fees = lv.totals(legs)
        note = ((t.note + " ") if t.note else "") + why
        T = self.trades_t
        with db.begin() as conn:
            n = conn.execute(update(T).where(T.c.id == t.id, T.c.status == "open").values(
                status=status, legs=legs, pnl_usd=pnl, fees_usd=fees, note=note, closed_at=db.now_utc())).rowcount
        self._checked.pop(t.id, None)
        if n:
            self._log(t.underlying, "DONE", f"{self.title} {t.underlying} #{t.id} {status}: P&L {pnl:.2f} USD",
                      {"trade_id": t.id, "pnl": pnl})
        return pnl

    def _manage(self, t, now, s):
        """Settle an expired trade, or check take profit, stop and adjustment of a running one."""
        u, exp = t.underlying, _utc(t.expiry)
        if t.mode == "live":
            t = self._sync_live(t, now)
            if t is None:
                return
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
            self._finish(t, "expired", px if px is not None else t.spot, vals, why)
            return
        bar = int(now.timestamp()) // bt.BAR
        if self._checked.get(t.id) == bar:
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
            self._finish(t, "take_profit", spot, self.exits(t, open_names, spot, "take profit"),
                         f"Take profit: the profit reached {tp:.0%} of the credit.")
        elif sl and pnl <= -sl * t.credit:
            self._finish(t, "stop_loss", spot, self.exits(t, open_names, spot, "stop-loss"),
                         f"Stop-loss: the loss reached {sl:g} x the credit.")
        elif tp and sl and t.plock and self._profit_lock(t, pnl):
            pass                          # closed by the profit lock
        elif s["adjust"] == "close" and (exp - now).total_seconds() > LAST_HOUR:
            side = tested_side(t.structure or "ic", t.legs, spot, t.expected_move, float(s["trigger"]))
            if side:
                self._adjust(t, side, spot)
        self._checked[t.id] = bar

    def _profit_lock(self, t, pnl):
        """The optional profit lock (trail_rules.py) on this 5-minute candle: keeps the best profit on the trade
        and closes it (True) once the profit falls LOCK_GIVEBACK of the credit below that best."""
        best, close = trail_rules.lock_check(pnl, t.credit, t.plock_best)
        if best != t.plock_best:
            T = self.trades_t
            with db.begin() as conn:
                conn.execute(update(T).where(T.c.id == t.id, T.c.status == "open").values(plock_best=best))
        if not close:
            return False
        open_names = {l["leg"] for l in _open_legs(t)}
        spot = om.spot(t.underlying)
        self._finish(t, "take_profit", spot, self.exits(t, open_names, spot, "profit lock"),
                     trail_rules.lock_text(best, pnl / t.credit if t.credit else 0.0) + ".")
        return True

    def _sync_live(self, t, now):
        """A live trade's legs whose positions are no longer open (Delta's settlement, or closed on the Options
        page, by the kill switch or the liquidation guard) are booked at those positions' exit prices; all of
        them = the trade is done. The trade as it is now, or None when it is done or still waiting for Delta's
        settlement after expiry."""
        legs = _open_legs(t)
        g = lv.gone(legs)
        exp = _utc(t.expiry)
        spot = om.spot(t.underlying) or t.spot
        if g and len(g) == len(legs):
            expired = all(x["expired"] for x in g.values())
            self._finish(t, "expired" if expired else "closed", spot, {n: x["price"] for n, x in g.items()},
                         f"{t.underlying} settled (Delta's settlement)." if expired else
                         "Closed outside the strategy (Options page, kill switch or liquidation guard).")
            return None
        if g:
            new, _, _ = _book(t, {n: x["price"] for n, x in g.items()}, spot)
            note = ((t.note + " ") if t.note else "") + f"{', '.join(sorted(g))} closed outside the strategy."
            T = self.trades_t
            with db.begin() as conn:
                conn.execute(update(T).where(T.c.id == t.id, T.c.status == "open").values(
                    legs=new, fees_usd=lv.totals(new)[1], note=note))
                t = conn.execute(select(T).where(T.c.id == t.id)).first()
            if t is None or t.status != "open":
                return None
        if now >= exp:
            return None                   # Delta settles the options (options_trading.settle_expired), then booked here
        return t

    def close_trade(self, tid, why="Closed by hand."):
        """Close an open trade: paper at the live bid/ask, live with real orders."""
        T = self.trades_t
        with db.begin() as conn:
            t = conn.execute(select(T).where(T.c.id == tid)).first()
        if t is None:
            raise LookupError(f"{self.title} trade #{tid} not found")
        if t.status != "open":
            raise ValueError(f"Trade #{tid} is {t.status}")
        if datetime.now(timezone.utc) >= _utc(t.expiry):
            raise ValueError("The options have expired; the trade settles by itself within a few minutes.")
        spot = om.spot(t.underlying) or t.spot
        pnl = self._finish(t, "closed", spot, self.exits(t, {l["leg"] for l in _open_legs(t)}, spot, why), why)
        return {"ok": True, "message": f"{self.title} {t.underlying} #{tid} closed ({t.mode}): P&L {pnl:.2f} USD"}

    # ------------------------------------------------------------ losing-streak pause
    def _pause_key(self, s, day):
        rules = {k: s.get(k) for k in self.defaults
                 if k not in ("enabled", "pause_days", "capital_pct", "account_usd", "max_lots",
                              "double_after_losses", "double_by_structure") + IV_KEYS}
        return (day + json.dumps(rules, sort_keys=True, default=str) + str(s.get("pause_days"))
                + str(bt.liq_close_at())    # the backtest's paper liquidation estimate
                + str(trail_rules.enabled(self.key)))   # the optional profit lock

    def pause_window(self, entry):
        """(last expiry day 'YYYY-MM-DD' the pause for an entry at `entry` measures, when it can be worked out).
        The backtest's pause for an entry counts every trade closed before the entry's UTC day - also the trade
        of the evening before when it closed before midnight (take profit, stop, liquidation estimate), whose
        option expires on the entry's day. So the expiry days up to that of the trade before this one count, and
        the pause is worked out once that day has settled: an hour after its expiry, when the backtest counts
        the day (iron_condor_bt._days)."""
        prev = self.expiry_for(entry) - timedelta(days=1)      # the expiry of the trade before this one
        return prev.strftime("%Y-%m-%d"), prev + timedelta(hours=1)

    def _compute_pause(self, s, day, key, to):
        import iron_condor_bt as ib
        try:
            n = int(s["pause_days"])
            # the trades the backtest's pause measures, up to expiry day `to` (pause_window), from far enough back
            # to hold the pause's settled days (pause_history, as the backtest's warm-up); every day counts, also
            # the no-trade weekdays (as Daily Premium's pause)
            with _data_lock:
                trades = ib.pause_history(to, day, n, {**s, "pause_days": None, "iv_rank_below": None}, section=self)
            paused, gap = bt.pause_check(trades, n, day)
            if gap is None:
                msg = f"Not enough settled days yet for the {n}-day pause - trading."
            elif paused:
                msg = (f"Paused (losing streak): the strategy's running result is {-gap:.2f} R below its {n}-day "
                       f"average (R = one trade's max loss). Skipped days still count; trading resumes once they recover.")
            else:
                msg = f"Not paused: the strategy's running result is {gap:.2f} R above its {n}-day average."
            self._pause["state"] = {"day": day, "paused": bool(paused), "gap_r": None if gap is None else round(gap, 3),
                                    "days": n, "trades": len(trades), "message": msg, "key": key,
                                    "worked_out_at": datetime.now(timezone.utc).isoformat()}
            self._log(self.label, "PAUSE", f"{self.title} {day}: {msg}", {"gap_r": gap, "days": n})
        except Exception as e:
            self._pause["error_at"] = time.time()
            self._pause["state"] = {"day": day, "paused": False, "error": str(e), "key": key,
                                    "message": f"Could not work out the losing-streak pause ({e}) - trading as normal, retrying."}
            app_logger.log_error(self.key, f"{self.title} pause check failed: {e}", {"traceback": traceback.format_exc()})
        finally:
            self._pause["running"] = False

    def pause_now(self, s, entry, start=True, now=None):
        """The losing-streak pause for an entry at `entry` (datetime, UTC): None = rule off, {"computing": True}
        = not worked out yet (from pause_window's time, in a background thread), else {"paused": bool,
        "message": ...}. start=False only reads."""
        if not s.get("pause_days"):
            return None
        day = entry.strftime("%Y-%m-%d")
        key = self._pause_key(s, day)
        st = self._pause["state"]
        if st is not None and st.get("key") == key and not (st.get("error") and time.time() - self._pause["error_at"] > 600):
            return {k: v for k, v in st.items() if k != "key"}
        to, ready = self.pause_window(entry)
        if (now or datetime.now(timezone.utc)) < ready:
            return {"computing": True, "day": day,
                    "message": f"The losing-streak pause is worked out from {ready:%d %b %H:%M} UTC, once the "
                               f"trade before this entry has settled."}
        if start and not self._pause["running"]:
            self._pause["running"] = True
            threading.Thread(target=self._compute_pause, args=(dict(s), day, key, to), daemon=True,
                             name=f"{self.key}-pause").start()
        return {"computing": True, "day": day, "message": "Working out the losing-streak pause..."}

    # ------------------------------------------------------------ IV history (IV rank)
    def _compute_iv_history(self, exp_day, hour, key):
        import iron_condor_bt as ib
        try:
            d = datetime.strptime(exp_day, "%Y-%m-%d").replace(tzinfo=timezone.utc)
            jobs = [(u, d - timedelta(days=i)) for u in self.coins for i in range(1, IV_RANK_DAYS + 1)]

            def one(job):
                try:
                    return job[0], ib.entry_iv(job[0], job[1], hour), None
                except Exception as e:
                    return job[0], None, e
            with _data_lock, ThreadPoolExecutor(4) as ex:
                got = list(ex.map(one, jobs))
            hist = {u: [iv for v, iv, _ in got if v == u and iv] for u in self.coins}
            errors = [e for _, _, e in got if e is not None]
            msg = "IV rank: " + ", ".join(f"{u} {len(hist[u])} of the last {IV_RANK_DAYS} days" for u in self.coins) + "."
            self._ivh.update(key=key, hist=hist, message=msg, error=str(errors[0]) if errors else None,
                             error_at=time.time() if errors else 0.0)
            if errors:
                app_logger.log_error(self.key, f"{self.title} IV history: {len(errors)} days failed ({errors[0]})", None)
        except Exception as e:
            self._ivh.update(key=key, hist=None, message=f"IV rank not available ({e}) - retrying.", error=str(e),
                             error_at=time.time())
            app_logger.log_error(self.key, f"{self.title} IV history failed: {e}", {"traceback": traceback.format_exc()})
        finally:
            self._ivh["running"] = False

    def iv_history_now(self, s, exp, now=None, start=True):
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
        ivh = self._ivh
        if ivh["key"] == key and ivh["hist"] is not None and not (ivh["error"] and time.time() - ivh["error_at"] > 600):
            return {"hist": ivh["hist"], "message": ivh.get("message")}
        if start and not ivh["running"]:
            ivh["running"] = True
            threading.Thread(target=self._compute_iv_history, args=(exp.strftime("%Y-%m-%d"), int(s["entry_hour_utc"]), key),
                             daemon=True, name=f"{self.key}-iv-history").start()
        return {"computing": True, "message": f"IV rank: reading the last {IV_RANK_DAYS} days of option prices..."}

    # ------------------------------------------------------------ loop / view
    def run_pass(self, now=None):
        now = now or datetime.now(timezone.utc)
        s = self.get_settings()
        if s["enabled"] and s.get("pause_days"):
            try:                                                    # worked out ahead of the entry
                self.pause_now(s, self.next_entry(s, now), now=now)
            except Exception as e:
                app_logger.log_error(self.key, f"{self.title} pause: {e}", {"traceback": traceback.format_exc()})
        if s["enabled"] and s.get("iv_rank_below"):
            try:                                                    # also ahead of the entry
                self.iv_history_now(s, self.expiry_for(self.next_entry(s, now)), now)
            except Exception as e:
                app_logger.log_error(self.key, f"{self.title} IV history: {e}", {"traceback": traceback.format_exc()})
        T = self.trades_t
        with db.begin() as conn:
            rows = conn.execute(select(T).where(T.c.status == "open")).all()
        jobs = [(self._manage, t, t.underlying) for t in rows]      # also when switched off: an open trade must still finish
        jobs += [(self._enter, u, u) for u in s["coins"] if u in self.coins] if s["enabled"] else []
        for fn, x, u in jobs:                                       # one coin's error must not stop the other
            try:
                fn(x, now, s)
            except NotReady:
                pass
            except Exception as e:
                app_logger.log_error(self.key, f"{self.title} {u}: {e}", {"step": fn.__name__,
                                                                          "traceback": traceback.format_exc()})
        try:                                                        # Next trades -> Trade now (entry_now.py)
            import entry_now as en
            handler = lambda r, t, age: self._entry_now(r, t, s, age)
            en.process({k: handler for k in (("ic", "fly") if self.key == "iron_condor" else ("gc",))}, now)
        except Exception as e:
            app_logger.log_error(self.key, f"{self.title} Trade now: {e}", {"traceback": traceback.format_exc()})

    def monitor_pass(self, prices_for=None):
        """Called from the price-monitor loop (api.py adds it to price_triggers.EXTRA_PASSES)."""
        if time.time() - self._last["at"] < CHECK_SECONDS or not self._lock.acquire(blocking=False):
            return
        try:
            self._last["at"] = time.time()
            self.run_pass()
            self._last.update(error=None, checked_at=db.iso(db.now_utc()))
        except Exception as e:
            self._last["error"] = str(e)
            app_logger.log_error(self.key, f"{self.title} pass failed: {e}", {"traceback": traceback.format_exc()})
        finally:
            self._lock.release()

    def status(self):
        s = self.get_settings()
        T = self.trades_t
        with db.begin() as conn:
            rows = conn.execute(select(T).where(T.c.status.in_(DONE + ("open",)))).all()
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
        import delta_margin   # Capital used of trades opened before it was recorded
        delta_margin.fill_trades(T, opens)
        nxt = self.next_entry(s)
        return {"settings": s, "defaults": self.defaults, "mode": s["mode"], "coins": list(self.coins),
                "expiry_hour_utc": self.expiry_hour, "entry_hours_utc": list(self.entry_hours),
                "next_entry": nxt.isoformat(), "next_expiry": self.expiry_for(nxt).isoformat(),
                "last_check": self._last.get("checked_at"),
                "pause": self.pause_now(s, nxt, start=False),
                "last_error": self._last.get("error"), "open_trades": opens,
                "stats": {"trades": len(pnls), "wins": wins, "pnl": round(sum(pnls), 2),
                          "win_rate": round(100 * wins / len(pnls), 1) if pnls else None}}


# The BTC/ETH Iron Condor section.
SECTION = CondorSection("iron_condor", "Iron condor", COINS, EXPIRY_HOUR, ENTRY_HOURS, DEFAULTS, LIMITS,
                        KEEP_ON_UPGRADE, ic_settings, ic_trades, rule_changes=RULE_CHANGES,
                        balance_version=7)
monitor_pass = SECTION.monitor_pass        # api.py adds it to the price-monitor loop
