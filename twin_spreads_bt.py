"""
Twin spreads - the rules (shared with the paper strategy, twin_spreads.py) and the backtest
==========================================================================================
Two same-day credit spreads per coin (BTC, ETH), entered at 10:00 UTC (15:30 IST) on the option that
expires at 12:00 UTC (17:30 IST) the same day, held to expiry unless the default stop closes it first:
  * Trend spread: the price above its 24-hour average (perp 5-minute closes) = sell a put spread, else a
    call spread. Sold strike: the out-of-the-money one whose delta is nearest 0.20; bought strike: the
    first listed one at least 0.5 x the expected move further out.
  * Counter spread: the other side (call spread when the price is above its average). Sold strike nearest
    delta 0.30; bought strike at least 1.5 x the expected move further out.
  * Expected move (EM) = at-the-money call + put / 0.8. Realized move = price x the realized volatility of
    the last 3 days' 5-minute closes x sqrt(time to expiry). Both trades are skipped when EM / realized
    move (IV/RV) is under 0.65: options cheap against how much the price is moving.
  * Size: fixed dollar risk per trade, set per coin (btc_risk_usd $95, eth_risk_usd $45 by default: the most
    the spread can lose, fees included), at most max_lots contracts. No compounding.
  * Default stop-loss (default_sl_atr, Daily premium's rule, dp_stop / daily_premium_bt.DefaultStop): the farther
    of the option chain's stop and the sold strike +/- default_sl_atr x ATR(14) of 1-hour perp candles. Checked
    at every 5-minute close from 10:05 to 11:55 UTC; on a hit both legs are bought / sold back at their marks
    repriced at that price (Black-Scholes at each leg's own vol) less / plus the half spread, with Delta's fee on
    both legs. Empty or 0 = off (held to expiry). Live: trade_controls.default_stop_pass (kind "ts").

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

DEFAULTS = {"enabled": True, "coins": ["BTC", "ETH"], "trend": True, "counter": True,
            "btc_risk_usd": 95.0, "eth_risk_usd": 45.0, "max_lots": 500, "min_iv_rv": 0.65,
            "trend_delta": 0.20, "trend_wing": 0.5, "counter_delta": 0.30, "counter_wing": 1.5,
            "default_sl_atr": dp_stop.ATR_X, "capital_usd": 1000.0}
LIMITS = {"btc_risk_usd": (5.0, 100000.0), "eth_risk_usd": (5.0, 100000.0), "max_lots": (1, 5000), "min_iv_rv": (0.1, 5.0),
          "trend_delta": (0.05, 0.45), "counter_delta": (0.05, 0.45),
          "trend_wing": (0.1, 5.0), "counter_wing": (0.1, 5.0), "default_sl_atr": (0.5, 5.0),
          "capital_usd": (10.0, 10_000_000.0)}
LABELS = {"btc_risk_usd": "Max loss per BTC spread", "eth_risk_usd": "Max loss per ETH spread",
          "max_lots": "Max contracts", "min_iv_rv": "Min IV/RV",
          "trend_delta": "Trend sold delta", "counter_delta": "Counter sold delta",
          "trend_wing": "Trend width", "counter_wing": "Counter width", "default_sl_atr": "Default stop (x ATR)",
          "capital_usd": "Capital"}
OPTIONAL = ("min_iv_rv", "default_sl_atr")   # empty = off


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
        elif v is None or v == "" or (k == "default_sl_atr" and v == 0):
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


def risk_for(s, u):
    """Coin u's fixed risk per spread (the most it can lose, fees included): btc_risk_usd / eth_risk_usd."""
    return float(s[f"{u.lower()}_risk_usd"])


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


def spread_numbers(u, spot, width, sell_px, buy_px, s):
    """Credit, fees and the most the spread can lose per coin, and the size for the coin's risk setting."""
    fees = bt.fee(spot, sell_px, u) + bt.fee(spot, buy_px, u)
    credit = sell_px - buy_px
    ml = width - credit + fees
    cv = bt.CONTRACT_VALUE[u]
    lots = int(min(int(s["max_lots"]), math.floor(risk_for(s, u) / (ml * cv)))) if ml > 0 else 0
    return {"credit": credit, "fees": fees, "width": width, "max_loss": ml, "lots": max(lots, 0),
            "max_loss_usd": ml * cv * max(lots, 0), "max_profit_usd": (credit - fees) * cv * max(lots, 0),
            "fees_usd": fees * cv * max(lots, 0)}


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


def default_stop(u, day, d, typ, ks, kl, credit, em, s):
    """Daily Premium's default stop-loss (dp_stop, setting default_sl_atr) on one spread, exactly as
    daily_premium_bt.simulate_day applies it: the farther of the option chain's stop and the sold strike +/- x
    ATR(14) of the perp's 1-hour candles, worked out again for each 5-minute candle from what is known when it
    opens, hit when the candle's mark high (call spread) / low (put spread) reaches it. Checked on every candle
    from the one opening at entry to the one closing 5 minutes before expiry that has both legs' marks. On a
    hit both legs are closed at the stop's price (Black-Scholes at each leg's own vol): the sold one bought back
    at the offer, the bought one sold at the bid, Delta's fee on each. None when it is off or not hit."""
    x = float(s.get("default_sl_atr") or 0)
    if x <= 0:
        return None
    a, b = d.option(typ, ks), d.option(typ, kl)
    if not a or not b:
        return None
    key_te = d.te - BAR                  # the entry prices' candle (daily_premium_bt's te)
    dsl = bt.DefaultStop(u, day, d, (typ, ks, kl, a, b), credit, key_te, d.texp, em, x)
    for t in range(d.te, d.texp - BAR, BAR):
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


def simulate_day(u, day, s):
    """{"trades": [...], "skips": [...]} of one coin's expiry day (per-coin numbers and the size)."""
    d = TsDay(u, day)
    try:
        closes = d.perp()
        got = pick_entry(u, s, d.te, d.texp, closes, d.mark)
        ds = day.strftime("%Y-%m-%d")
        skips = [{"day": ds, "underlying": u, "rule": r, "reason": why} for r, why in got["skips"]]
        trades = []
        chk = got["checks"]
        settle = None
        for p in got["picks"]:
            typ, ks, kl = p["side"], p["short"]["strike"], p["long"]["strike"]
            ms, mlg = p["short"]["mark"], p["long"]["mark"]
            sell, buy = ms - bt.half_spread(u, ms), mlg + bt.half_spread(u, mlg)
            n = spread_numbers(u, chk["spot"], abs(kl - ks), sell, buy, s)
            if n["credit"] <= 0:
                skips.append({"day": ds, "underlying": u, "rule": p["rule"], "reason": "The spread pays no credit."})
                continue
            if n["lots"] < 1:
                skips.append({"day": ds, "underlying": u, "rule": p["rule"],
                              "reason": "The risk per trade is too small for one contract."})
                continue
            stop = default_stop(u, day, d, typ, ks, kl, n["credit"], chk["expected_move"], s)
            if stop is not None:
                S_exp = src = None
                exit_fees = stop["exit_fees"]
                pnl = n["credit"] - n["fees"] - (stop["exit_short"] - stop["exit_long"] + exit_fees)
                reason, exit_t = "DEFAULT_STOP", stop["exit_time"]
            else:
                if settle is None:
                    settle = bt.settlement(u, day, chk["atm"], closes, d.texp)
                S_exp, src = settle
                pay = intrinsic(typ, ks, S_exp) - intrinsic(typ, kl, S_exp)
                exit_fees = 0.0
                pnl = n["credit"] - n["fees"] - pay
                reason, exit_t = "EXPIRY", d.texp
            cv = bt.CONTRACT_VALUE[u]
            side = "call" if typ == "C" else "put"
            # the two legs as filled (display only: the Combined backtest's Sold / Bought columns)
            fills = [{"leg": f"short_{side}", "strike": ks, "action": "sell", "entry": round(sell, 4),
                      "exit": round(stop["exit_short"] if stop else intrinsic(typ, ks, S_exp), 4)},
                     {"leg": f"long_{side}", "strike": kl, "action": "buy", "entry": round(buy, 4),
                      "exit": round(stop["exit_long"] if stop else intrinsic(typ, kl, S_exp), 4)}]
            trades.append({
                "day": ds, "underlying": u, "rule": p["rule"], "side": side,
                "entry_time": datetime.fromtimestamp(d.te, timezone.utc).isoformat(), "fills": fills,
                "spot": chk["spot"], "average_24h": chk["average_24h"], "expected_move": chk["expected_move"],
                "realized_move": chk["realized_move"], "iv_rv": chk["iv_rv"],
                "short": ks, "long": kl, "short_mark": ms, "long_mark": mlg, "short_delta": p["short"]["delta"],
                "short_iv": p["short"]["iv"], "sell_price": sell, "buy_price": buy,
                "credit": n["credit"], "fees": n["fees"], "width": n["width"], "max_loss": n["max_loss"],
                "lots": n["lots"], "max_loss_usd": n["max_loss_usd"], "max_profit_usd": n["max_profit_usd"],
                "exit_fees": exit_fees, "fees_usd": (n["fees"] + exit_fees) * cv * n["lots"],
                "reason": reason, "exit_time": datetime.fromtimestamp(exit_t, timezone.utc).isoformat(),
                "default_stop": {k: stop[k] for k in ("level", "price", "atr_level", "chain_level")} if stop else None,
                "exit_short": stop["exit_short"] if stop else None, "exit_long": stop["exit_long"] if stop else None,
                "settle": S_exp, "settle_src": src, "pnl": pnl, "pnl_usd": pnl * cv * n["lots"],
                "r": pnl / n["max_loss"], "texp": d.texp,
                # the bid/ask half spreads paid per coin, at entry and at a stop's exit (display only: inside the P&L)
                "spread_cost": (ms - sell) + (buy - mlg) + (stop["spread_cost"] if stop else 0.0),
            })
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


def select_trades(from_date, to_date, settings=None, progress=None, workers=4):
    """(trades, skips, settings, last day) of from/to, unrounded and already sized (contracts in each trade:
    the fixed risk per spread). The Combined backtest takes these as they are."""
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
    by_month = [{"month": m, **_block(v, capital)} for m, v in months.items()]
    summ.update(
        avg_win=_r2(sum(wins) / len(wins)) if wins else None,
        avg_loss=_r2(sum(losses) / len(losses)) if losses else None,
        best_trade=_r2(max(pnl)) if pnl else None, worst_trade=_r2(min(pnl)) if pnl else None,
        worst_day_usd=_r2(min(days_.values())) if days_ else None,
        worst_month_usd=min((m["pnl_usd"] for m in by_month), default=None),
        losing_months=sum(1 for m in by_month if m["pnl_usd"] < 0), months=len(by_month),
        skipped=len(skips), capital_usd=capital, risk_usd_by_coin={u: risk_for(s, u) for u in s["coins"]},
        default_stop_exits=sum(1 for t in trades if t.get("reason") == "DEFAULT_STOP"))
    eq, peak, curve = capital, capital, []
    for t in trades:
        eq += t["pnl_usd"]
        peak = max(peak, eq)
        curve.append({"t": datetime.fromtimestamp(t["texp"], timezone.utc).isoformat(), "equity": round(eq, 2),
                      "dd_pct": round(100 * (peak - eq) / peak, 2) if peak > 0 else 0.0})
    reasons = Counter(_bucket(x["reason"], s) for x in skips)
    rows = []
    for t in trades:
        rows.append({k: (_r2(v) if isinstance(v, float) and k not in ("iv_rv", "short_delta", "short_iv", "r")
                         else (round(v, 3) if isinstance(v, float) else v))
                     for k, v in t.items() if k != "texp"})
        if t.get("default_stop"):
            rows[-1]["default_stop"] = {k: _r2(v) for k, v in t["default_stop"].items()}
    return {
        "from_date": from_date, "to_date": to_date, "settings": s, "summary": summ,
        "by_year": [{"year": y, **_block(v, capital)} for y, v in years.items()],
        "by_month": by_month,
        "by_coin": [{"underlying": u, **_block([t for t in trades if t["underlying"] == u], capital)}
                    for u in s["coins"]],
        "by_rule": [{"rule": r, "name": RULE_NAMES[r], **_block([t for t in trades if t["rule"] == r], capital)}
                    for r in RULES if s.get(r)],
        "by_exit": [{"reason": r, **_block([t for t in trades if t.get("reason") == r], capital)}
                    for r in ("EXPIRY", "DEFAULT_STOP") if any(t.get("reason") == r for t in trades)],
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
