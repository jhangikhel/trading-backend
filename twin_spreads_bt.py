"""
Twin spreads - the rules (shared with the paper strategy, twin_spreads.py) and the backtest
==========================================================================================
Two same-day credit spreads per coin (BTC, ETH), entered at 10:00 UTC (15:30 IST) on the option that
expires at 12:00 UTC (17:30 IST) the same day, held to expiry unless the default stop closes it first or the
trend spread is rolled:
  * Trend spread: the price above its 24-hour average (perp 5-minute closes) = sell a put spread, else a
    call spread. Sold strike: the out-of-the-money one whose delta is nearest 0.20; bought strike: the
    first listed one at least 0.5 x the expected move further out.
  * Counter spread: the other side (call spread when the price is above its average). Sold strike nearest
    delta 0.35; bought strike at least 1.5 x the expected move further out.
  * Expected move (EM) = at-the-money call + put / 0.8. Realized move = price x the realized volatility of
    the last 3 days' 5-minute closes x sqrt(time to expiry). Both trades are skipped when EM / realized
    move (IV/RV) is under 0.65: options cheap against how much the price is moving.
  * Size: the most a spread can lose, fees included, is a % of the strategy capital, set per coin (btc_risk_pct
    6.3, eth_risk_pct 1.1 by default), at most max_lots contracts. Strategy capital: live and paper capital_pct of the
    account's balance now; the backtest starts from capital_usd and compounds (a day's spreads are all sized from
    the balance at the start of the day). The dollar figures in the studies below are from the fixed-$ size before.
  * Default stop-loss (default_sl_atr, 4 by default, Daily premium's rule, dp_stop / daily_premium_bt.DefaultStop):
    the farther of the option chain's stop and the sold strike +/- default_sl_atr x ATR(14) of 1-hour perp candles.
    Checked at every 5-minute close from 10:05 to 11:55 UTC; on a hit both legs are bought / sold back at their
    marks repriced at that price (Black-Scholes at each leg's own vol) less / plus the half spread, with Delta's fee
    on both legs. Empty or 0 = off (held to expiry). Live: trade_controls.default_stop_pass (kind "ts").
  * Roll (roll_delta, 0.05 by default; trend spread only): at each 5-minute close from 11:00 to 11:25 UTC (16:30
    to 16:55 IST) the sold option's |delta| (Black-Scholes at its own implied vol, from its mark and the coin's mark
    price at that close). At the first close at or under roll_delta (the spread has earned nearly all it can) the
    spread is closed (both legs at that close's marks less / plus the half spread, Delta's fee on each) and a new
    trend spread sold on the same side at that close's marks: the trend delta and width rules at the expected move
    then, its sold strike closer to the price than the old one, the same expiry and the same size rule; it has its
    own default stop and is never rolled again. One look only: no new spread at that close (no strike closer to the
    money, no credit, too small for one contract) = no roll. A stop that closed the spread first = no roll. The
    last look is at 11:25 so the paper fill (two minutes later) comes before 11:30, when Delta's settlement average
    of the index starts. Empty or 0 = off.

Prices at entry are the 5-minute candle that closes at 10:00 UTC: the perp's close and each option's mark
(Delta's MARK candles). Live (twin_spreads.py) reads the same candles to pick the strikes, so the backtest
and the paper trade choose the same ones; the paper trade fills at the live bid/ask, the backtest at the mark
less / plus Delta's usual half spread (daily_premium_bt.half_spread). Fees: Delta's option fee + 18% GST on
both legs at entry and on both legs at a stop, none at settlement (daily_premium_bt.fee). Settled at
intrinsic value on Delta's settlement price (daily_premium_bt.settlement).

With the default stop at 2 x ATR (Dec 2026, 2024-01-01 to 2026-12-24, $75 a spread from $1,000): the same
2,341 trades, 20 stopped; +$4,779 (+478%), largest drop 15.4%, against +$5,112 (+511%), 13.4% held to expiry
(the 20 stopped trades lose $1,277 stopped, $943 held).

Research (Dec 2026, full Delta option history 2024-2026; rules picked on 2025-2026, then tested once on
2024): at $75 risk per trade from $1,000, +166% / +194% / +131% a year (2024 / 2025 / 2026), largest drop
19% / 17% / 20%.

Size per coin (Dec 2026 study, the same trades resized): BTC earned about 3x what ETH did per trade in 2024 and
in 2025-2026 alike (ETH's bid/ask is wider against its premium), so BTC $95 / ETH $45 replaced $75 for both
coins: 2024-2026 +$5,344 against +$4,802, largest drop of each year from $1,000 12.4% / 16.8% / 21.3%
against 15.2% / 17.7% / 21.4% (2024 / 2025 / 2026, 2 x ATR stop on).

Roll and 4 x ATR stop (Dec 2026 in-trade study, 2024-01-01 to 2026-12-24, BTC $95 / ETH $45; picked on 2025-2026,
checked on 2024): every early exit tested (take-profit, loss / delta / strike stops, breakeven, IV-spike, momentum,
range break, time exits) lost money; rolling the trend spread at delta 0.05 from 11:00 to 11:25 UTC with the
stop at 4 x ATR made +$6,511 against +$5,320 (2 x ATR, no roll), largest drop of each year from $1,000 12.0% /
15.7% / 17.5% against 12.6% / 16.8% / 21.3%, win rate 88.8% / 87.1% / 87.1% against 88.3% / 87.0% / 86.6% (study
model: the new spread without a stop). Rolling the counter spread too raised 2025's drop to 20-25%.

Data guards: no trade when the perp's price did not move during the last hour (Delta's early 2024 history
has days with a frozen price), with fewer than 144 closes in the last 24 hours, or when the spread pays no
credit.

Own cache folder (data_backtest/twin_spreads); only reads daily_premium_bt's helpers, never its cache.
"""
import math
import os
import pickle
import threading
import time
from collections import Counter, OrderedDict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import daily_premium_bt as bt
import dp_stop

CACHE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data_backtest", "twin_spreads")
COINS = ("BTC", "ETH")
RULES = ("trend", "counter")
RULE_NAMES = {"trend": "Trend spread", "counter": "Counter spread"}
ENTRY_HOUR = 10          # UTC = 15:30 IST
EXPIRY_HOUR = 12         # UTC = 17:30 IST, the same day
BAR = 300
VOL_DAYS = 3
YEAR = 365 * 86400
MIN_DATE = "2024-01-01"  # Delta's daily BTC options from 2024-01-02, ETH from 2024-02-07
SETTLE_WAIT = 3600       # a day counts as settled this long after its expiry
DELTA_TOL = (0.02, 0.35)  # the sold strike's delta must be within max(0.02, 0.35 x target) of the target
WALK_STOP = 0.4          # the delta search stops after two strikes in a row under 0.4 x the target
WALK_STEPS = 60          # at most this many grid steps from the price (strike searches)
ATM_STEPS = 30
ROLL_RULES = ("trend",)            # only the trend spread is rolled
ROLL_FIRST = 11 * 3600             # first roll look: the 5-minute candle closing at 11:00 UTC (16:30 IST)
ROLL_LAST = 11 * 3600 + 25 * 60    # last: the one closing at 11:25 UTC (the fill before Delta's 11:30-12:00 average)

DEFAULTS = {"enabled": True, "coins": ["BTC", "ETH"], "trend": True, "counter": True,
            "btc_risk_pct": 6.3, "eth_risk_pct": 1.1, "capital_pct": 20.0, "max_lots": 500, "min_iv_rv": 0.65,
            "trend_delta": 0.20, "trend_wing": 0.5, "counter_delta": 0.35, "counter_wing": 1.5,
            "default_sl_atr": 4.0, "roll_delta": 0.05, "capital_usd": 1000.0}
LIMITS = {"btc_risk_pct": (0.1, 50.0), "eth_risk_pct": (0.1, 50.0), "capital_pct": (1.0, 100.0), "max_lots": (1, 5000), "min_iv_rv": (0.1, 5.0),
          "trend_delta": (0.05, 0.45), "counter_delta": (0.05, 0.45),
          "trend_wing": (0.1, 5.0), "counter_wing": (0.1, 5.0), "default_sl_atr": (0.5, 5.0),
          "roll_delta": (0.01, 0.2), "capital_usd": (10.0, 10_000_000.0)}
LABELS = {"btc_risk_pct": "Max loss per BTC spread (%)", "eth_risk_pct": "Max loss per ETH spread (%)",
          "capital_pct": "Share of the account (%)",
          "max_lots": "Max contracts", "min_iv_rv": "Min IV/RV",
          "trend_delta": "Trend sold delta", "counter_delta": "Counter sold delta",
          "trend_wing": "Trend width", "counter_wing": "Counter width", "default_sl_atr": "Default stop (x ATR)",
          "roll_delta": "Roll at sold delta", "capital_usd": "Backtest start amount"}
OPTIONAL = ("min_iv_rv", "default_sl_atr", "roll_delta")   # empty = off
# Version 2 (29 Dec 2026): counter delta 0.30 -> 0.35 and 1.25 x the size. On $200, 2024 / 2025 / the last 12 months:
# return 109% / 102% / 80% -> 190% / 154% / 117%, largest drop 6.0% / 8.1% / 7.7% -> 6.5% / 10.9% / 8.9% (the delta alone:
# 133% / 110% / 87%, drop 5.2% / 8.7% / 7.1%).
# Version 3 (29 Dec 2026): 1.25 x the size again, the same trades (a second entry a day was tested instead: more drop for
# the same return).
# Version 4 (2 Jan 2027): risk moved from ETH to BTC (4.7 / 2.2 -> 6.3 / 1.1), the same trades. On $1,000, 2025 / the last
# 12 months: profit $2,341 / $1,606 -> $3,138 / $2,147, largest drop 13.6% / 11.5% -> 12.7% / 12.9%; 2024, not used to
# pick it: about 28% more profit.
RULES_VERSION = 4
OLD_DEFAULTS = {1: {"btc_risk_pct": 3.0, "eth_risk_pct": 1.4, "counter_delta": 0.30},     # {version: its defaults that changed since}
                2: {"btc_risk_pct": 3.75, "eth_risk_pct": 1.75},
                3: {"btc_risk_pct": 4.7, "eth_risk_pct": 2.2}}
RISK_PAIR = ("btc_risk_pct", "eth_risk_pct")     # change together: with one of them set by the user, both are kept


def upgrade_saved(d, version=RULES_VERSION, old=OLD_DEFAULTS):
    """Saved settings d without the values still on the default of the older version they were saved with (old), so
    they take the new default; a value the user changed is kept (both coins' risk when either was). Saved with "rules_version" (none = version 1)."""
    v0 = int(d.get("rules_version") or 1)
    if v0 >= version:
        return d
    was = old.get(v0, {})
    if any(k in d and k in was and d[k] != was[k] for k in RISK_PAIR):
        was = {k: v for k, v in was.items() if k not in RISK_PAIR}
    return {k: v for k, v in d.items() if not (k in was and v == was[k])}


def clean_settings(updates, base=None):
    """base (default DEFAULTS) with the given updates, checked. Raises ValueError with a readable message."""
    s = {**DEFAULTS, **(base or {})}
    for k, v in (updates or {}).items():
        if k not in DEFAULTS:
            continue
        if k in ("enabled", "trend", "counter"):
            s[k] = bool(v)
        elif k == "coins":
            coins = [str(c).upper() for c in (v or [])]
            bad = [c for c in coins if c not in COINS]
            if bad or not coins:
                raise ValueError(f"Coins must be one or both of {', '.join(COINS)}.")
            s[k] = [c for c in COINS if c in coins]
        elif v is None or v == "" or (k in ("default_sl_atr", "roll_delta") and v == 0):
            if k not in OPTIONAL:
                raise ValueError(f"{LABELS[k]} is required.")
            s[k] = None
        else:
            lo, hi = LIMITS[k]
            try:
                x = int(v) if k == "max_lots" else float(v)
            except (TypeError, ValueError):
                raise ValueError(f"{LABELS[k]} must be a number.")
            if not (lo <= x <= hi) or (isinstance(x, float) and not math.isfinite(x)):
                raise ValueError(f"{LABELS[k]} must be between {lo:g} and {hi:g}.")
            s[k] = x
    if not (s["trend"] or s["counter"]):
        raise ValueError("Switch on at least one of the two spreads.")
    return s


def risk_for(s, u, capital):
    """Coin u's risk per spread in USD (the most it can lose, fees included): btc_risk_pct / eth_risk_pct of capital."""
    return max(float(capital), 0.0) * float(s[f"{u.lower()}_risk_pct"]) / 100


def lots_for(s, u, max_loss, capital):
    """Contracts of a spread that can lose max_loss per coin: the risk over one contract's loss, at most max_lots."""
    if max_loss <= 0:
        return 0
    return int(min(int(s["max_lots"]), math.floor(risk_for(s, u, capital) / (max_loss * bt.CONTRACT_VALUE[u]))))


# ---------------------------------------------------------------- option maths
_SQ2 = math.sqrt(2.0)


def _ncdf(x):
    return 0.5 * (1.0 + math.erf(x / _SQ2))


def _bs_call(S, K, T, sig):
    sd = sig * math.sqrt(T)
    d1 = (math.log(S / K) + 0.5 * sd * sd) / sd
    return S * _ncdf(d1) - K * _ncdf(d1 - sd)


def implied_vol(typ, S, K, T, price):
    """Black-Scholes implied volatility (no rates: the forward = the price), by bisection; puts through
    put-call parity. None when the price is not a valid option price."""
    c = price if typ == "C" else price + S - K
    if not (c > max(S - K, 0.0) + 1e-9 and c < S) or T <= 0:
        return None
    lo, hi = 0.005, 8.0
    for _ in range(50):
        mid = 0.5 * (lo + hi)
        if _bs_call(S, K, T, mid) > c:
            hi = mid
        else:
            lo = mid
    iv = 0.5 * (lo + hi)
    return iv if 0.006 < iv < 7.9 else None


def bs_delta(typ, S, K, T, sig):
    sd = sig * math.sqrt(T)
    d1 = (math.log(S / K) + 0.5 * sd * sd) / sd
    return _ncdf(d1) if typ == "C" else _ncdf(d1) - 1.0


def intrinsic(typ, K, S):
    return max(S - K, 0.0) if typ == "C" else max(K - S, 0.0)


# ---------------------------------------------------------------- the rules
def rule_side(rule, up):
    """'C' or 'P': the side a rule sells. up = the price above its 24-hour average."""
    if rule == "trend":
        return "P" if up else "C"
    return "C" if up else "P"


def find_atm(u, S, price):
    """(strike, call mark, put mark) of the strike nearest S with both a call and a put price (a tie: the
    lower strike); None. price(typ, k): the option's mark, None when it has none."""
    step = bt.STEP[u]
    ks = sorted(bt.strike_candidates(u, S - ATM_STEPS * step, S + ATM_STEPS * step), key=lambda k: (abs(k - S), k))
    for k in ks:
        c = price("C", k)
        if c is None:
            continue
        p = price("P", k)
        if p is not None:
            return k, c, p
    return None


def pick_delta(u, typ, S, T, target, price):
    """({strike, mark, iv, delta}, None) of the out-of-the-money strike whose |delta| (from its own implied
    volatility) is nearest the target, or (None, reason). Walks out from the price over every strike Delta
    may list and stops after two priced strikes in a row under WALK_STOP x the target."""
    step = bt.STEP[u]
    if typ == "C":
        ks = [k for k in bt.strike_candidates(u, S, S + WALK_STEPS * step) if k > S]
    else:
        ks = [k for k in bt.strike_candidates(u, S - WALK_STEPS * step, S) if k < S][::-1]
    seen, low = [], 0
    for k in ks:
        m = price(typ, k)
        if m is None:
            continue
        iv = implied_vol(typ, S, k, T, m)
        if iv is None:
            continue
        d = abs(bs_delta(typ, S, k, T, iv))
        seen.append({"strike": k, "mark": m, "iv": iv, "delta": d})
        low = low + 1 if d < WALK_STOP * target else 0
        if low >= 2:
            break
    if not seen:
        return None, "No out-of-the-money option has a usable price."
    best = min(sorted(seen, key=lambda x: x["strike"]), key=lambda x: abs(x["delta"] - target))
    if abs(best["delta"] - target) > max(DELTA_TOL[0], DELTA_TOL[1] * target):
        return None, f"No strike has a delta near {target:g} (nearest {best['delta']:.2f})."
    return best, None


def beyond(u, typ, K0, dist, price):
    """(strike, mark) of the first priced strike at least `dist` beyond K0, away from the money (and beyond
    K0 itself); (None, None)."""
    step = bt.STEP[u]
    if typ == "C":
        lo = K0 + dist if dist > 0 else K0 + 1e-6
        ks = [k for k in bt.strike_candidates(u, lo, lo + WALK_STEPS * step) if k > K0]
    else:
        hi = K0 - dist if dist > 0 else K0 - 1e-6
        ks = [k for k in bt.strike_candidates(u, hi - WALK_STEPS * step, hi) if k < K0][::-1]
    for k in ks:
        m = price(typ, k)
        if m is not None:
            return k, m
    return None, None


def market_checks(te, texp, closes):
    """({spot, average_24h, up, sigma_3d, realized_move, hours}, None) from the perp's 5-minute closes
    {candle time: close} at entry time te (the candle that closes at te), or (None, reason)."""
    S = closes.get(te - BAR)
    if not S:
        return None, "No price for the coin at entry."
    hour = [closes[k] for k in range(te - 3600, te, BAR) if k in closes]
    if len(hour) < 6 or max(hour) == min(hour):
        return None, "The coin's price data looks frozen or missing for the last hour."
    day = [v for k, v in closes.items() if te - 86400 <= k < te]
    if len(day) < 144:
        return None, "Not enough price history for the 24-hour average."
    avg = sum(day) / len(day)
    sig = bt.realized_sigma([closes[k] for k in sorted(closes) if te - VOL_DAYS * 86400 <= k < te])
    hours = (texp - te) / 3600
    rm_ = S * sig * math.sqrt(hours / 8760) if sig else None
    return {"spot": S, "average_24h": avg, "up": S > avg, "sigma_3d": sig, "realized_move": rm_,
            "hours": hours}, None


def pick_entry(u, s, te, texp, closes, price):
    """The day's trades at entry time te (UTC timestamp) on the expiry texp, from the perp closes and
    price(typ, k) (each option's mark at te). Shared by the backtest and the paper strategy.
    Returns {"checks": {...}, "picks": [{rule, side, short, long}], "skips": [(rule, reason)]}."""
    rules = [r for r in RULES if s.get(r)]
    out = {"checks": {}, "picks": [], "skips": []}

    def skip_all(why):
        out["skips"] = [(r, why) for r in rules]
        return out

    chk, why = market_checks(te, texp, closes)
    if chk is None:
        return skip_all(why)
    out["checks"] = chk
    S, T = chk["spot"], (texp - te) / YEAR
    atm = find_atm(u, S, price)
    if atm is None:
        return skip_all("No at-the-money options have a price.")
    k0, c0, p0 = atm
    em = (c0 + p0) / 0.8
    iv_rv = em / chk["realized_move"] if chk["realized_move"] else None
    chk.update(atm=k0, atm_call=c0, atm_put=p0, expected_move=em, iv_rv=iv_rv)
    lim = s.get("min_iv_rv")
    if lim:
        if iv_rv is None:
            return skip_all("IV/RV unknown (not enough price history for the realized volatility).")
        if iv_rv < float(lim):
            return skip_all(f"IV/RV {iv_rv:.2f} is under {float(lim):g}: options are cheap against the price's moves.")
    for r in rules:
        typ = rule_side(r, chk["up"])
        short, why = pick_delta(u, typ, S, T, float(s[f"{r}_delta"]), price)
        if short is None:
            out["skips"].append((r, why))
            continue
        kl, ml = beyond(u, typ, short["strike"], float(s[f"{r}_wing"]) * em, price)
        if kl is None:
            out["skips"].append((r, "The bought strike for this width is not listed."))
            continue
        out["picks"].append({"rule": r, "side": typ, "short": short, "long": {"strike": kl, "mark": ml}})
    return out


def roll_times(t0):
    """The 5-minute candle close times (UTC timestamps) a spread is looked at for a roll, on the day starting t0."""
    return range(t0 + ROLL_FIRST, t0 + ROLL_LAST + 1, BAR)


def sold_delta(typ, S, ks, T, mark):
    """|delta| of the sold option (Black-Scholes at its own implied vol from its mark, the coin at S, T years
    left); 1 / 0 when the mark gives no vol (in / out of the money); None without a mark."""
    if not mark or mark <= 0:
        return None
    iv = implied_vol(typ, S, ks, T, mark)
    if iv:
        return abs(bs_delta(typ, S, ks, T, iv))
    return 1.0 if (S > ks if typ == "C" else S < ks) else 0.0


def pick_roll(u, rule, typ, ks, S, T, price, s):
    """The new spread of a roll on side typ, the coin at S, T years left: ({side, short, long, expected_move,
    atm}, None) or (None, reason). The sold strike nearest the rule's delta (it must be closer to the price than
    the old sold strike ks), the bought one the rule's width x the expected move now further out. price(typ, k):
    each option's mark at the roll's close. Shared by the backtest and the paper strategy."""
    atm = find_atm(u, S, price)
    if atm is None:
        return None, "No at-the-money options have a price."
    em = (atm[1] + atm[2]) / 0.8
    short, why = pick_delta(u, typ, S, T, float(s[f"{rule}_delta"]), price)
    if short is None:
        return None, why
    if (typ == "C" and short["strike"] >= ks) or (typ == "P" and short["strike"] <= ks):
        return None, f"The new sold strike ({short['strike']:g}) is not closer to the price than {ks:g}."
    kl, ml = beyond(u, typ, short["strike"], float(s[f"{rule}_wing"]) * em, price)
    if kl is None:
        return None, "The bought strike for this width is not listed."
    return {"side": typ, "short": short, "long": {"strike": kl, "mark": ml}, "expected_move": em, "atm": atm[0]}, None


def spread_numbers(u, spot, width, sell_px, buy_px, s, capital=0.0):
    """Credit, fees and the most the spread can lose per coin, and the size for the coin's risk % of capital
    (the backtest sizes later, from each day's balance: size_trades)."""
    fees = bt.fee(spot, sell_px, u) + bt.fee(spot, buy_px, u)
    credit = sell_px - buy_px
    ml = width - credit + fees
    cv = bt.CONTRACT_VALUE[u]
    lots = lots_for(s, u, ml, capital)
    return {"credit": credit, "fees": fees, "width": width, "max_loss": ml, "lots": lots,
            "max_loss_usd": ml * cv * lots, "max_profit_usd": (credit - fees) * cv * lots, "fees_usd": fees * cv * lots}


# ---------------------------------------------------------------- backtest data (own cache)
class TsDay:
    """One coin's data for one expiry day: the perp's 5-minute closes from 3 days before the entry to the
    expiry, and the options' marks at entry, fetched from Delta when first needed and cached once the day is
    over (data_backtest/twin_spreads/<coin>/<day>.pkl)."""

    def __init__(self, u, day):
        self.u, self.day = u, day
        self.t0 = int(day.timestamp())
        self.te = self.t0 + ENTRY_HOUR * 3600
        self.texp = self.t0 + EXPIRY_HOUR * 3600
        self.path = os.path.join(CACHE, u, day.strftime("%Y-%m-%d") + ".pkl")
        self.data = {"perp": None, "marks": {}}
        if os.path.exists(self.path):
            try:
                with open(self.path, "rb") as f:
                    self.data = pickle.load(f)
            except Exception:
                self.data = {"perp": None, "marks": {}}
        self.dirty = False
        self.partial = time.time() < self.texp + BAR + bt.DATA_LAG

    def perp(self):
        if self.data["perp"] is None:
            self.data["perp"] = bt._candles(bt.PERP[self.u], self.te - VOL_DAYS * 86400, self.texp + BAR)
            self.dirty = True
        return self.data["perp"]

    def mark(self, typ, k):
        sym = bt.option_symbol(self.u, typ, k, self.day)
        if sym not in self.data["marks"]:
            got = bt._candles("MARK:" + sym, self.te - 2 * BAR, self.te)
            self.data["marks"][sym] = got.get(self.te - BAR)
            self.dirty = True
        v = self.data["marks"][sym]
        return float(v) if v and v > 0 else None

    def option(self, typ, k, need_from=None):
        """{candle start: mark close} of an option from the candle closing at entry to expiry (the default
        stop-loss: daily_premium_bt.DefaultStop reads the legs and the chain's at-the-money marks from it).
        need_from is not used: the series always starts at the entry's candle, the earliest the stop reads."""
        sym = bt.option_symbol(self.u, typ, k, self.day)
        opts = self.data.setdefault("opts", {})
        if sym not in opts:
            got = bt._candles("MARK:" + sym, self.te - 2 * BAR, self.texp + BAR)
            opts[sym] = {int(t): float(v) for t, v in got.items() if v is not None} or None
            self.dirty = True
        return opts[sym]

    def save(self):
        if not self.dirty or self.partial:
            return
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            tmp = f"{self.path}.{os.getpid()}.{threading.get_ident()}.tmp"
            with open(tmp, "wb") as f:
                pickle.dump(self.data, f)
            os.replace(tmp, self.path)
            self.dirty = False
        except Exception:
            pass                      # only means it is fetched again next time


def default_stop(u, day, d, typ, ks, kl, credit, em, s, start=None):
    """Daily Premium's default stop-loss (dp_stop, setting default_sl_atr) on one spread, exactly as
    daily_premium_bt.simulate_day applies it: the farther of the option chain's stop and the sold strike +/- x
    ATR(14) of the perp's 1-hour candles, worked out again for each 5-minute candle from what is known when it
    opens, hit when the candle's mark high (call spread) / low (put spread) reaches it. Checked on every candle
    from the one opening at entry to the one closing 5 minutes before expiry that has both legs' marks. On a
    hit both legs are closed at the stop's price (Black-Scholes at each leg's own vol): the sold one bought back
    at the offer, the bought one sold at the bid, Delta's fee on each. None when it is off or not hit.
    start: the close time of the candle the spread was sold at (default the entry, 10:00 UTC; a roll's close)."""
    x = float(s.get("default_sl_atr") or 0)
    if x <= 0:
        return None
    a, b = d.option(typ, ks), d.option(typ, kl)
    if not a or not b:
        return None
    start = start or d.te
    key_te = start - BAR                 # the entry prices' candle (daily_premium_bt's te)
    dsl = bt.DefaultStop(u, day, d, (typ, ks, kl, a, b), credit, key_te, d.texp, em, x)
    for t in range(start, d.texp - BAR, BAR):
        if t not in a or t not in b:
            continue
        hit = dsl.hit(t)
        if not hit:
            continue
        lvl, px, la, lc = hit
        ps2, pl2 = dsl.exit_prices(t, a[t], b[t], px)
        xs, xl = ps2 + bt.half_spread(u, ps2), max(pl2 - bt.half_spread(u, pl2), 0.0)
        return {"level": lvl, "price": px, "atr_level": la, "chain_level": lc, "exit_short": xs, "exit_long": xl,
                "exit_fees": bt.fee(px, xs, u) + bt.fee(px, xl, u), "exit_time": t + BAR,
                "spread_cost": (xs - ps2) + (pl2 - xl)}
    return None


def roll_check(u, d, rule, typ, ks, kl, stop, s):
    """The roll of one backtest spread (roll_delta, trend spread only): its sold option's |delta| (sold_delta,
    from its mark and the coin's mark price) at each 5-minute close from 11:00 to 11:25 UTC, until a stop closes
    it. At the first close at or under roll_delta: the old spread closed at that close's marks (the sold leg at the
    offer, the bought one at the bid: less / plus the half spread, Delta's fee on each) and the new one (pick_roll)
    sold at that close's marks less / plus the half spread. One look only: no new spread there = no roll (one too
    small for one contract: size_trades). None, or {t, delta, spot, exit_short, exit_long, exit_fees, spread_cost, pick, sell, buy, n}."""
    lim = float(s.get("roll_delta") or 0)
    if lim <= 0 or rule not in ROLL_RULES:
        return None
    a, b = d.option(typ, ks), d.option(typ, kl)
    if not a or not b:
        return None
    marks = bt.perp_bars(u, "mark5", d.te - BAR, d.texp)
    stop_bar = stop["exit_time"] - BAR if stop else None
    for tc in roll_times(d.t0):
        key = tc - BAR                   # the candle closing at tc
        if stop_bar is not None and stop_bar <= key:
            return None                  # the stop closed it first
        m = marks.get(key)
        if not m or key not in a or key not in b:
            continue
        S, T = m[3], (d.texp - tc) / YEAR
        dl = sold_delta(typ, S, ks, T, a[key])
        if dl is None or dl > lim:
            continue

        def price(typ_, k, key=key):
            ser = d.option(typ_, k)
            v = ser.get(key) if ser else None
            return v if v and v > 0 else None

        pk, _ = pick_roll(u, rule, typ, ks, S, T, price, s)
        if pk is None:
            return None
        ms, ml = pk["short"]["mark"], pk["long"]["mark"]
        sell, buy = ms - bt.half_spread(u, ms), ml + bt.half_spread(u, ml)
        n = spread_numbers(u, S, abs(pk["long"]["strike"] - pk["short"]["strike"]), sell, buy, s)
        if n["credit"] <= 0 or n["max_loss"] <= 0:
            return None
        xs, xl = a[key] + bt.half_spread(u, a[key]), max(b[key] - bt.half_spread(u, b[key]), 0.0)
        return {"t": tc, "delta": dl, "spot": S, "exit_short": xs, "exit_long": xl,
                "exit_fees": bt.fee(S, xs, u) + bt.fee(S, xl, u), "spread_cost": (xs - a[key]) + (b[key] - xl),
                "pick": pk, "sell": sell, "buy": buy, "n": n}
    return None


def _trade(u, d, ds, rule, typ, ks, kl, ms, mlg, short, sell, buy, n, entry_t, mkt, out, roll=None):
    """One backtest trade (per-coin numbers and the size). out: how it ended - {reason, exit_t, exit_short,
    exit_long, exit_fees, spread_cost, default_stop, settle, settle_src}; exit_short None = settled at expiry."""
    cv = bt.CONTRACT_VALUE[u]
    side = "call" if typ == "C" else "put"
    if out["exit_short"] is not None:
        pnl = n["credit"] - n["fees"] - (out["exit_short"] - out["exit_long"] + out["exit_fees"])
        xs, xl = out["exit_short"], out["exit_long"]
    else:
        S_exp = out["settle"]
        xs, xl = intrinsic(typ, ks, S_exp), intrinsic(typ, kl, S_exp)
        pnl = n["credit"] - n["fees"] - (xs - xl)
    # the two legs as filled (display only: the Combined backtest's Sold / Bought columns)
    fills = [{"leg": f"short_{side}", "strike": ks, "action": "sell", "entry": round(sell, 4), "exit": round(xs, 4)},
             {"leg": f"long_{side}", "strike": kl, "action": "buy", "entry": round(buy, 4), "exit": round(xl, 4)}]
    return {
        "day": ds, "underlying": u, "rule": rule, "side": side,
        "entry_time": datetime.fromtimestamp(entry_t, timezone.utc).isoformat(), "fills": fills,
        **mkt,
        "short": ks, "long": kl, "short_mark": ms, "long_mark": mlg, "short_delta": short["delta"],
        "short_iv": short["iv"], "sell_price": sell, "buy_price": buy,
        "credit": n["credit"], "fees": n["fees"], "width": n["width"], "max_loss": n["max_loss"],
        "lots": n["lots"], "max_loss_usd": n["max_loss_usd"], "max_profit_usd": n["max_profit_usd"],
        "exit_fees": out["exit_fees"], "fees_usd": (n["fees"] + out["exit_fees"]) * cv * n["lots"],
        "reason": out["reason"], "exit_time": datetime.fromtimestamp(out["exit_t"], timezone.utc).isoformat(),
        "default_stop": out["default_stop"], "exit_short": out["exit_short"], "exit_long": out["exit_long"],
        "settle": out["settle"], "settle_src": out["settle_src"], "pnl": pnl, "pnl_usd": pnl * cv * n["lots"],
        "r": pnl / n["max_loss"], "texp": d.texp,
        # "out": closed to roll; "in": the new spread of a roll
        "roll": roll, "roll_at_delta": out.get("roll_at_delta"),
        # the bid/ask half spreads paid per coin, at entry and at a stop's or roll's exit (display only: inside the P&L)
        "spread_cost": (ms - sell) + (buy - mlg) + out["spread_cost"],
    }


def simulate_day(u, day, s):
    """{"trades": [...], "skips": [...]} of one coin's expiry day, per coin and not sized yet (size_trades). A
    rolled spread carries "held": the same trade had it not been rolled."""
    d = TsDay(u, day)
    try:
        closes = d.perp()
        got = pick_entry(u, s, d.te, d.texp, closes, d.mark)
        ds = day.strftime("%Y-%m-%d")
        skips = [{"day": ds, "underlying": u, "rule": r, "reason": why} for r, why in got["skips"]]
        trades = []
        chk = got["checks"]
        settled = []

        def ending(stop):
            """How a spread ends without a roll: at its default stop, else settled at expiry."""
            if stop is not None:
                return {"reason": "DEFAULT_STOP", "exit_t": stop["exit_time"], "exit_short": stop["exit_short"],
                        "exit_long": stop["exit_long"], "exit_fees": stop["exit_fees"],
                        "spread_cost": stop["spread_cost"], "settle": None, "settle_src": None,
                        "default_stop": {k: stop[k] for k in ("level", "price", "atr_level", "chain_level")}}
            if not settled:
                settled.append(bt.settlement(u, day, chk["atm"], closes, d.texp))
            S_exp, src = settled[0]
            return {"reason": "EXPIRY", "exit_t": d.texp, "exit_short": None, "exit_long": None, "exit_fees": 0.0,
                    "spread_cost": 0.0, "settle": S_exp, "settle_src": src, "default_stop": None}

        mkt = {k: chk.get(k) for k in ("spot", "average_24h", "expected_move", "realized_move", "iv_rv")}
        for p in got["picks"]:
            typ, ks, kl = p["side"], p["short"]["strike"], p["long"]["strike"]
            ms, mlg = p["short"]["mark"], p["long"]["mark"]
            sell, buy = ms - bt.half_spread(u, ms), mlg + bt.half_spread(u, mlg)
            n = spread_numbers(u, chk["spot"], abs(kl - ks), sell, buy, s)
            if n["credit"] <= 0:
                skips.append({"day": ds, "underlying": u, "rule": p["rule"], "reason": "The spread pays no credit."})
                continue
            stop = default_stop(u, day, d, typ, ks, kl, n["credit"], chk["expected_move"], s)
            ro = roll_check(u, d, p["rule"], typ, ks, kl, stop, s)
            if ro is None:
                trades.append(_trade(u, d, ds, p["rule"], typ, ks, kl, ms, mlg, p["short"], sell, buy, n, d.te, mkt,
                                     ending(stop)))
                continue
            out = {"reason": "ROLLED", "exit_t": ro["t"], "exit_short": ro["exit_short"], "exit_long": ro["exit_long"],
                   "exit_fees": ro["exit_fees"], "spread_cost": ro["spread_cost"], "settle": None, "settle_src": None,
                   "default_stop": None, "roll_at_delta": ro["delta"]}
            args = (u, d, ds, p["rule"], typ, ks, kl, ms, mlg, p["short"], sell, buy, n, d.te, mkt)
            trades.append({**_trade(*args, out, "out"), "held": _trade(*args, ending(stop))})
            pk, n2 = ro["pick"], ro["n"]
            ks2, kl2 = pk["short"]["strike"], pk["long"]["strike"]
            stop2 = default_stop(u, day, d, typ, ks2, kl2, n2["credit"], pk["expected_move"], s, start=ro["t"])
            mkt2 = {**mkt, "spot": ro["spot"], "expected_move": pk["expected_move"], "realized_move": None,
                    "iv_rv": None}
            trades.append(_trade(u, d, ds, p["rule"], typ, ks2, kl2, pk["short"]["mark"], pk["long"]["mark"],
                                 pk["short"], ro["sell"], ro["buy"], n2, ro["t"], mkt2, ending(stop2), "in"))
        return {"trades": trades, "skips": skips}
    finally:
        d.save()


def backtest_days(from_date, to_date, now=None):
    """[UTC days] from from_date to to_date ('YYYY-MM-DD') whose 12:00 UTC expiry has settled."""
    now = now or time.time()
    d0 = datetime.strptime(max(from_date, MIN_DATE), "%Y-%m-%d").replace(tzinfo=timezone.utc)
    d1 = datetime.strptime(to_date, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    out, d = [], d0
    while d <= d1:
        if d.timestamp() + EXPIRY_HOUR * 3600 + SETTLE_WAIT <= now:
            out.append(d)
        d += timedelta(days=1)
    return out


RUN_LOCK = threading.Lock()   # one backtest at a time (its own page and the Combined backtest share the data cache)


def run_backtest(from_date, to_date, settings=None, progress=None, workers=4):
    """from/to: 'YYYY-MM-DD' (UTC expiry days, inclusive). Returns the report dict."""
    trades, skips, s, last = select_trades(from_date, to_date, settings, progress, workers)
    return report(trades, skips, s, from_date, last)


def size_trades(trades, s, capital, skips, view=None):
    """The trades (in day order) with their contracts and USD amounts. All of a day's spreads are sized from the
    balance at the start of that day ("sized_from"): capital + the days before. Too small for one contract: a skip;
    a roll whose new spread is too small: the old one is held instead ("held"), as live. view(s, rule): the settings
    a rule is sized with (Ladder spreads, whose late spreads have their own risk %); default s for every rule."""
    out, bal, days = [], float(capital), OrderedDict()
    for t in trades:
        days.setdefault(t["day"], []).append(t)

    def sized(t, lots):
        x = lots * bt.CONTRACT_VALUE[t["underlying"]]
        t = {k: v for k, v in t.items() if k != "held"}
        t.update(lots=lots, max_loss_usd=t["max_loss"] * x, max_profit_usd=(t["credit"] - t["fees"]) * x,
                 fees_usd=(t["fees"] + t["exit_fees"]) * x, pnl_usd=t["pnl"] * x, sized_from=start)
        return t

    for day, rows in days.items():
        start, i = bal, 0
        while i < len(rows):
            t, new = rows[i], rows[i + 1] if rows[i].get("roll") == "out" else None
            i += 1 if new is None else 2
            lots = lots_for(view(s, t["rule"]) if view else s, t["underlying"], t["max_loss"], start)
            if lots < 1:
                skips.append({"day": day, "underlying": t["underlying"], "rule": t["rule"],
                              "reason": "The risk per trade is too small for one contract."})
                continue
            lots2 = (lots_for(view(s, new["rule"]) if view else s, new["underlying"], new["max_loss"], start)
                     if new is not None else 0)
            if new is not None and lots2 < 1:
                got = [sized(t["held"], lots)]
            else:
                got = [sized(t, lots)] + ([sized(new, lots2)] if new is not None else [])
            out += got
            bal += sum(x["pnl_usd"] for x in got)
    return out


def select_trades(from_date, to_date, settings=None, progress=None, workers=4, capital=None, sized=True):
    """(trades, skips, settings, last day) of from/to, unrounded and already sized (size_trades) from capital
    (default the settings' capital_usd). The Combined backtest takes these as they are, or with sized=False as they
    are before size_trades (one shared pot)."""
    s = clean_settings(settings or {})
    days = backtest_days(from_date, to_date)
    jobs = [(u, d) for d in days for u in s["coins"]]
    results, done = {}, 0
    lock = threading.Lock()

    def one(job):
        nonlocal done
        u, d = job
        try:
            r = simulate_day(u, d, s)
        except Exception as e:
            r = {"trades": [], "skips": [{"day": d.strftime("%Y-%m-%d"), "underlying": u, "rule": "both",
                                          "reason": f"Data error: {e}"}]}
        with lock:
            done += 1
            if progress:
                progress(done, len(jobs))
        return job, r

    with ThreadPoolExecutor(max(1, int(workers))) as ex:
        for job, r in ex.map(one, jobs):
            results[job] = r
    trades, skips = [], []
    for job in jobs:
        trades += results[job]["trades"]
        skips += results[job]["skips"]
    last = days[-1].strftime("%Y-%m-%d") if days else to_date
    if sized:
        trades = size_trades(trades, s, float(s["capital_usd"]) if capital is None else float(capital), skips)
    return trades, skips, s, last


# ---------------------------------------------------------------- report
def _r2(x):
    return None if x is None else round(float(x), 2)


def _block(rows, capital):
    """Trades, win rate, P&L, return % and the largest drop (from `capital`, in order) of some trades."""
    pnl = [t["pnl_usd"] for t in rows]
    wins = sum(1 for x in pnl if x > 0)
    eq = peak = capital
    dd = dd_usd = 0.0
    for x in pnl:
        eq += x
        peak = max(peak, eq)
        dd_usd = max(dd_usd, peak - eq)
        dd = max(dd, (peak - eq) / peak if peak > 0 else 0.0)
    gw = sum(x for x in pnl if x > 0)
    gl = -sum(x for x in pnl if x < 0)
    return {"trades": len(rows), "wins": wins, "losses": len(rows) - wins,
            "win_rate": round(100 * wins / len(rows), 1) if rows else None,
            "pnl_usd": _r2(sum(pnl)), "return_pct": round(100 * sum(pnl) / capital, 1) if capital else None,
            "max_dd_pct": round(100 * dd, 1), "max_dd_usd": _r2(dd_usd),
            "profit_factor": round(gw / gl, 2) if gl > 0 else None,
            "fees_usd": _r2(sum(t["fees_usd"] for t in rows))}


def _bucket(reason, s):
    """A skip reason without the day's numbers, to count skips by reason."""
    if reason.startswith("IV/RV unknown"):
        return "IV/RV unknown"
    if reason.startswith("IV/RV "):
        return f"IV/RV under {s.get('min_iv_rv')}"
    if reason.startswith("No strike has a delta near"):
        return "No strike near the delta"
    if reason.startswith("Data error"):
        return "Data error"
    return reason


def report(trades, skips, s, from_date, to_date):
    capital = float(s["capital_usd"])
    trades = sorted(trades, key=lambda t: (t["texp"], t["pnl_usd"]))   # same expiry: losses first
    summ = _block(trades, capital)
    pnl = [t["pnl_usd"] for t in trades]
    wins = [x for x in pnl if x > 0]
    losses = [x for x in pnl if x <= 0]
    months, years, days_ = OrderedDict(), OrderedDict(), OrderedDict()
    for t in trades:
        months.setdefault(t["day"][:7], []).append(t)
        years.setdefault(t["day"][:4], []).append(t)
        days_[t["day"]] = days_.get(t["day"], 0.0) + t["pnl_usd"]

    def in_turn(groups):
        """_block of each period, from the balance it started with (the size compounds)."""
        bal = capital
        for k, v in groups.items():
            yield k, _block(v, bal)
            bal += sum(t["pnl_usd"] for t in v)
    by_month = [{"month": m, **b} for m, b in in_turn(months)]
    summ.update(
        avg_win=_r2(sum(wins) / len(wins)) if wins else None,
        avg_loss=_r2(sum(losses) / len(losses)) if losses else None,
        best_trade=_r2(max(pnl)) if pnl else None, worst_trade=_r2(min(pnl)) if pnl else None,
        worst_day_usd=_r2(min(days_.values())) if days_ else None,
        worst_month_usd=min((m["pnl_usd"] for m in by_month), default=None),
        losing_months=sum(1 for m in by_month if m["pnl_usd"] < 0), months=len(by_month),
        skipped=len(skips), capital_usd=capital, risk_pct_by_coin={u: s[f"{u.lower()}_risk_pct"] for u in s["coins"]},
        default_stop_exits=sum(1 for t in trades if t.get("reason") == "DEFAULT_STOP"),
        rolls=sum(1 for t in trades if t.get("roll") == "out"))
    eq, peak, curve = capital, capital, []
    for t in trades:
        eq += t["pnl_usd"]
        peak = max(peak, eq)
        curve.append({"t": datetime.fromtimestamp(t["texp"], timezone.utc).isoformat(), "equity": round(eq, 2),
                      "dd_pct": round(100 * (peak - eq) / peak, 2) if peak > 0 else 0.0})
    reasons = Counter(_bucket(x["reason"], s) for x in skips)
    rows = []
    for t in trades:
        rows.append({k: (_r2(v) if isinstance(v, float) and k not in ("iv_rv", "short_delta", "short_iv", "r",
                                                                      "roll_at_delta")
                         else (round(v, 3) if isinstance(v, float) else v))
                     for k, v in t.items() if k != "texp"})
        if t.get("default_stop"):
            rows[-1]["default_stop"] = {k: _r2(v) for k, v in t["default_stop"].items()}
    return {
        "from_date": from_date, "to_date": to_date, "settings": s, "summary": summ,
        "by_year": [{"year": y, **b} for y, b in in_turn(years)],
        "by_month": by_month,
        "by_coin": [{"underlying": u, **_block([t for t in trades if t["underlying"] == u], capital)}
                    for u in s["coins"]],
        # the new spreads of rolls apart ("roll"), so the rows add up to the whole
        "by_rule": [{"rule": r, "name": RULE_NAMES[r],
                     **_block([t for t in trades if t["rule"] == r and t.get("roll") != "in"], capital)}
                    for r in RULES if s.get(r)]
                   + ([{"rule": "roll", "name": "Rolled trend spread",
                        **_block([t for t in trades if t.get("roll") == "in"], capital)}]
                      if any(t.get("roll") == "in" for t in trades) else []),
        "by_exit": [{"reason": r, **_block([t for t in trades if t.get("reason") == r], capital)}
                    for r in ("EXPIRY", "DEFAULT_STOP", "ROLLED") if any(t.get("reason") == r for t in trades)],
        "skips_by_reason": [{"reason": k, "count": v} for k, v in reasons.most_common()],
        "equity_curve": curve, "trades": rows, "skips": skips,
    }


if __name__ == "__main__":   # python twin_spreads_bt.py 2025-01-01 2025-01-31 [workers]
    import json
    import sys
    a, b = sys.argv[1], sys.argv[2]
    w = int(sys.argv[3]) if len(sys.argv) > 3 else 4
    t0 = time.time()
    rep = run_backtest(a, b, progress=lambda i, n: print(f"\r{i}/{n}", end="", flush=True), workers=w)
    print(f"\n{time.time() - t0:.0f}s")
    print(json.dumps({k: rep[k] for k in ("summary", "by_year", "by_coin", "by_rule", "skips_by_reason")}, indent=1))
