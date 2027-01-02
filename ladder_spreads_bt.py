"""
Ladder spreads - the rules (shared with the paper strategy, ladder_spreads.py) and the backtest
===============================================================================================
Same-day credit spreads that expire at 12:00 UTC (17:30 IST), in two parts:
  * The 15:30 spreads: Twin spreads' rules in full (twin_spreads_bt: a trend and a counter spread on BTC and ETH at
    10:00 UTC, the default stop-loss, the trend spread's roll) at half of Twin spreads' size.
  * The late spreads, BTC only: at 10:00, 10:15, 10:30, 10:45 and 11:00 UTC (15:30, 15:45, 16:00, 16:15, 16:30 IST)
    one call spread and one put spread. Sold strike: the out-of-the-money one whose delta is nearest 0.30; bought
    strike: the first listed one at least 1.0 x the expected move further out (the expected move at that entry).
    Skipped when IV/RV is under 0.65 at that entry. Held to the settlement: no stop, no roll.
    The side the price is running at is skipped (late_max_move): no more call spreads once the coin has risen, and no
    more put spreads once it has fallen, over 0.5 x the expected move since 15:30 (late_move). Empty or 0 = off.
Many small spreads at different times and strikes, so one bad moment costs less than it costs Twin spreads.

Size: each spread's most loss, fees included, is a % of the strategy capital: btc_risk_pct / eth_risk_pct for the
15:30 spreads, late_risk_pct for each late spread, at most max_lots contracts. The capital is Twin spreads': the
backtest starts from capital_usd and compounds, all of a day's spreads are sized from the balance at its start; the
paper strategy sizes from capital_pct of the account plus its own results. The 15:30 defaults are half of Twin
spreads' (6.3% / 1.1%); the study's sizes were $47.50 / $22.50 / $14, against Twin spreads' $95 / $45.

Study (Dec 2026, fixed sizes on $1,000, 2024-01-01 to 2026-12-28, against Twin spreads over the same days): +$7,104
against +$6,538; largest drop from the peak $254 against $294 in 2025-2026 and $169 against $204 in 2024. The mix was
chosen after seeing all three years, so there is no unseen test of it: watch the paper results.

Prices, costs, settlement and data guards are Twin spreads'; the options' prices are kept in its cache folder, so the
two share what they fetch (and RUN_LOCK: one backtest of either at a time).
"""
import math
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import daily_premium_bt as bt
import twin_spreads_bt as tb

COINS = tb.COINS
LATE_COIN = "BTC"
TWIN_RULES = tb.RULES                     # the 15:30 spreads
RULES = TWIN_RULES + ("late",)
RULE_NAMES = {**tb.RULE_NAMES, "late": "Late spread"}
ENTRY_HOUR, EXPIRY_HOUR, BAR, YEAR = tb.ENTRY_HOUR, tb.EXPIRY_HOUR, tb.BAR, tb.YEAR
VOL_DAYS, MIN_DATE, ROLL_FIRST, ROLL_LAST = tb.VOL_DAYS, tb.MIN_DATE, tb.ROLL_FIRST, tb.ROLL_LAST
SLOTS = (600, 615, 630, 645, 660)         # the late entries, minutes after 00:00 UTC
SIDES = ("C", "P")
RUN_LOCK = tb.RUN_LOCK

DEFAULTS = {"enabled": True, "coins": ["BTC", "ETH"], "trend": True, "counter": True, "late": True,
            "btc_risk_pct": 3.15, "eth_risk_pct": 0.55, "late_risk_pct": 0.69, "capital_pct": 20.0, "max_lots": 500,
            "min_iv_rv": 0.65, "trend_delta": 0.20, "trend_wing": 0.5, "counter_delta": 0.35, "counter_wing": 1.5,
            "late_delta": 0.30, "late_wing": 1.0, "late_max_move": 0.5, "default_sl_atr": 4.0, "roll_delta": 0.05, "capital_usd": 1000.0}
LIMITS = {**tb.LIMITS, "late_risk_pct": (0.05, 20.0), "late_delta": (0.05, 0.45), "late_wing": (0.1, 5.0), "late_max_move": (0.1, 5.0)}
LABELS = {**tb.LABELS, "btc_risk_pct": "Max loss per 15:30 BTC spread (%)",
          "eth_risk_pct": "Max loss per 15:30 ETH spread (%)", "late_risk_pct": "Max loss per late spread (%)",
          "late_delta": "Late sold delta", "late_wing": "Late width", "late_max_move": "Late: most move toward the sold side"}
OPTIONAL = tb.OPTIONAL + ("late_max_move",)     # empty = off
# late_max_move (Jan 2027, big moves study): on the worst days of 2024-2026 one fast BTC move hit every spread on one side.
# 0.3 to 0.7 all lowered each year's largest drop for a little less profit; settings saved before it get the default.
# Version 2 (29 Dec 2026), as Twin spreads': counter delta 0.30 -> 0.35 and 1.25 x the size. On $200, 2024 / 2025 / the last
# 12 months: return 114% / 98% / 61% -> 187% / 155% / 93%, largest drop 4.5% / 4.5% / 6.2% -> 5.4% / 5.9% / 7.9%.
# Version 3 (29 Dec 2026), as Twin spreads': 1.25 x the size again, the same trades.
# Version 4 (2 Jan 2027), as Twin spreads': risk moved from ETH to BTC (2.35 / 1.1 -> 3.15 / 0.55), late spreads as before. On
# $1,000, 2025 / the last 12 months: profit $2,586 / $1,400 -> $3,222 / $1,765, largest drop 7.8% / 10.5% -> 8.2% / 11.6%.
RULES_VERSION = 4
OLD_DEFAULTS = {1: {"btc_risk_pct": 1.5, "eth_risk_pct": 0.7, "late_risk_pct": 0.44, "counter_delta": 0.30},
                2: {"btc_risk_pct": 1.875, "eth_risk_pct": 0.875, "late_risk_pct": 0.55},     # as twin_spreads_bt's
                3: {"btc_risk_pct": 2.35, "eth_risk_pct": 1.1}}


def slot_name(m):
    """'15:45': a late entry's time in India, how it is named everywhere (m: minutes after 00:00 UTC)."""
    m = (m + 330) % 1440
    return f"{m // 60:02d}:{m % 60:02d}"


def clean_settings(updates, base=None):
    """base (default DEFAULTS) with the given updates, checked. Raises ValueError with a readable message."""
    s = {**DEFAULTS, **(base or {})}
    for k, v in (updates or {}).items():
        if k not in DEFAULTS:
            continue
        if k in ("enabled", "trend", "counter", "late"):
            s[k] = bool(v)
        elif k == "coins":
            coins = [str(c).upper() for c in (v or [])]
            if not coins or any(c not in COINS for c in coins):
                raise ValueError(f"Coins must be one or both of {', '.join(COINS)}.")
            s[k] = [c for c in COINS if c in coins]
        elif v is None or v == "" or (k in ("default_sl_atr", "roll_delta", "late_max_move") and v == 0):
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
    if not (s["trend"] or s["counter"] or s["late"]):
        raise ValueError("Switch on at least one of the three spreads.")
    return s


def coins_of(s):
    """The coins these settings trade: the 15:30 spreads' coins, and BTC for the late ones."""
    twin = s["coins"] if s["trend"] or s["counter"] else []
    return [u for u in COINS if u in twin or (s["late"] and u == LATE_COIN)]


def rule_view(s, rule):
    """The settings a rule is sized with by Twin spreads' helpers: a late spread's risk is late_risk_pct."""
    return {**s, f"{LATE_COIN.lower()}_risk_pct": s["late_risk_pct"]} if rule == "late" else s


# ---------------------------------------------------------------- the late spreads
def late_move(te, texp, closes, spot, em):
    """The coin's move since the 15:30 close, in expected moves over the two hours from 15:30 (em, this entry's, scaled
    up to them): > 0 = up. None without the 15:30 price; 0 at 15:30 itself."""
    start = texp - (EXPIRY_HOUR - ENTRY_HOUR) * 3600
    first = closes.get(start - BAR)
    if not first or not em or texp <= te:
        return None
    return (spot - first) / (em * math.sqrt((texp - start) / (texp - te)))


def pick_late(u, s, te, texp, closes, price):
    """The call and the put spread of the late entry at te (UTC timestamp), as twin_spreads_bt.pick_entry:
    {"checks", "picks": [{rule, side, short, long}], "skips": [(side, reason)]}. price(typ, k): each option's
    mark at te. Shared by the backtest and the paper strategy."""
    out = {"checks": {}, "picks": [], "skips": []}

    def skip_all(why):
        out["skips"] = [(typ, why) for typ in SIDES]
        return out

    chk, why = tb.market_checks(te, texp, closes)
    if chk is None:
        return skip_all(why)
    out["checks"] = chk
    S, T = chk["spot"], (texp - te) / YEAR
    atm = tb.find_atm(u, S, price)
    if atm is None:
        return skip_all("No at-the-money options have a price.")
    em = (atm[1] + atm[2]) / 0.8
    iv_rv = em / chk["realized_move"] if chk["realized_move"] else None
    chk.update(atm=atm[0], atm_call=atm[1], atm_put=atm[2], expected_move=em, iv_rv=iv_rv)
    lim = s.get("min_iv_rv")
    if lim:
        if iv_rv is None:
            return skip_all("IV/RV unknown (not enough price history for the realized volatility).")
        if iv_rv < float(lim):
            return skip_all(f"IV/RV {iv_rv:.2f} is under {float(lim):g}: options are cheap against the price's moves.")
    most = s.get("late_max_move")
    move = chk["move_since_1530"] = late_move(te, texp, closes, S, em)
    for typ in SIDES:
        if most and move is not None and (move if typ == "C" else -move) > float(most):
            out["skips"].append((typ, f"The price {'rose' if typ == 'C' else 'fell'} {abs(move):.2f} x the expected move "
                                      f"since 15:30 (most {float(most):g}): no more {'call' if typ == 'C' else 'put'} spreads."))
            continue
        short, why = tb.pick_delta(u, typ, S, T, float(s["late_delta"]), price)
        if short is None:
            out["skips"].append((typ, why))
            continue
        kl, ml = tb.beyond(u, typ, short["strike"], float(s["late_wing"]) * em, price)
        if kl is None:
            out["skips"].append((typ, "The bought strike for this width is not listed."))
            continue
        out["picks"].append({"rule": "late", "side": typ, "short": short, "long": {"strike": kl, "mark": ml}})
    return out


# ---------------------------------------------------------------- backtest
def simulate_late(day, s):
    """{"trades", "skips"} of the day's five late entries, per coin and not sized yet."""
    u = LATE_COIN
    d = tb.TsDay(u, day)
    ds = day.strftime("%Y-%m-%d")
    trades, skips = [], []
    try:
        closes, settled = d.perp(), None
        for m in SLOTS:
            te = d.t0 + m * 60

            def price(typ, k, key=te - BAR):
                ser = d.option(typ, k)
                v = ser.get(key) if ser else None
                return v if v and v > 0 else None

            def skip(typ, why, slot=slot_name(m)):
                skips.append({"day": ds, "underlying": u, "rule": "late", "slot": slot,
                              "side": "call" if typ == "C" else "put", "reason": why})

            got = pick_late(u, s, te, d.texp, closes, price)
            chk = got["checks"]
            for typ, why in got["skips"]:
                skip(typ, why)
            mkt = {k: chk.get(k) for k in ("spot", "average_24h", "expected_move", "realized_move", "iv_rv")}
            for p in got["picks"]:
                typ, ks, kl = p["side"], p["short"]["strike"], p["long"]["strike"]
                ms, ml = p["short"]["mark"], p["long"]["mark"]
                sell, buy = ms - bt.half_spread(u, ms), ml + bt.half_spread(u, ml)
                n = tb.spread_numbers(u, chk["spot"], abs(kl - ks), sell, buy, s)
                if n["credit"] <= 0:
                    skip(typ, "The spread pays no credit.")
                    continue
                if settled is None:
                    settled = bt.settlement(u, day, chk["atm"], closes, d.texp)
                end = {"reason": "EXPIRY", "exit_t": d.texp, "exit_short": None, "exit_long": None, "exit_fees": 0.0,
                       "spread_cost": 0.0, "settle": settled[0], "settle_src": settled[1], "default_stop": None}
                trades.append({**tb._trade(u, d, ds, "late", typ, ks, kl, ms, ml, p["short"], sell, buy, n, te, mkt,
                                           end), "slot": slot_name(m)})
        return {"trades": trades, "skips": skips}
    finally:
        d.save()


def simulate_day(u, day, s):
    """{"trades", "skips"} of one coin's day: Twin spreads' own simulate_day, then the late spreads (BTC)."""
    out = {"trades": [], "skips": []}
    parts = []
    if u in s["coins"] and (s["trend"] or s["counter"]):
        parts.append(tb.simulate_day(u, day, s))
    if s["late"] and u == LATE_COIN:
        parts.append(simulate_late(day, s))
    for p in parts:
        out["trades"] += p["trades"]
        out["skips"] += p["skips"]
    return out


def run_backtest(from_date, to_date, settings=None, progress=None, workers=4):
    """from/to: 'YYYY-MM-DD' (UTC expiry days, inclusive). Returns the report dict."""
    trades, skips, s, last = select_trades(from_date, to_date, settings, progress, workers)
    return report(trades, skips, s, from_date, last)


def select_trades(from_date, to_date, settings=None, progress=None, workers=4, capital=None, sized=True):
    """(trades, skips, settings, last day) of from/to, unrounded and already sized from capital (default the
    settings' capital_usd). The Combined backtest takes these as they are, or with sized=False as they are before
    size_trades (one shared pot)."""
    s = clean_settings(settings or {})
    days = tb.backtest_days(from_date, to_date)
    jobs = [(u, d) for d in days for u in coins_of(s)]
    done, lock = [0], threading.Lock()

    def one(job):
        u, d = job
        try:
            r = simulate_day(u, d, s)
        except Exception as e:
            r = {"trades": [], "skips": [{"day": d.strftime("%Y-%m-%d"), "underlying": u, "rule": "all",
                                          "reason": f"Data error: {e}"}]}
        with lock:
            done[0] += 1
            if progress:
                progress(done[0], len(jobs))
        return r

    trades, skips = [], []
    with ThreadPoolExecutor(max(1, int(workers))) as ex:
        for r in ex.map(one, jobs):
            trades += r["trades"]
            skips += r["skips"]
    last = days[-1].strftime("%Y-%m-%d") if days else to_date
    if sized:
        trades = tb.size_trades(trades, s, float(s["capital_usd"]) if capital is None else float(capital), skips,
                                view=rule_view)
    return trades, skips, s, last


def report(trades, skips, s, from_date, to_date):
    """Twin spreads' report with the late spreads in by_coin / by_rule, and by_slot (the late entries by time)."""
    rep = tb.report(trades, skips, s, from_date, to_date)
    capital = float(s["capital_usd"])
    order = sorted(trades, key=lambda t: (t["texp"], t["pnl_usd"]))
    late = [t for t in order if t["rule"] == "late"]
    rep["by_coin"] = [{"underlying": u, **tb._block([t for t in order if t["underlying"] == u], capital)}
                      for u in coins_of(s)]
    if s["late"]:
        rep["by_rule"].append({"rule": "late", "name": RULE_NAMES["late"], **tb._block(late, capital)})
        rep["by_slot"] = [{"slot": slot_name(m), **tb._block([t for t in late if t["slot"] == slot_name(m)], capital)}
                          for m in SLOTS]
    else:
        rep["by_slot"] = []
    rep["summary"]["late_risk_pct"] = s["late_risk_pct"] if s["late"] else None
    return rep


if __name__ == "__main__":   # python ladder_spreads_bt.py 2025-01-01 2025-01-31 [workers]
    import json
    import sys
    a, b = sys.argv[1], sys.argv[2]
    w = int(sys.argv[3]) if len(sys.argv) > 3 else 4
    t0 = time.time()
    rep = run_backtest(a, b, progress=lambda i, n: print(f"\r{i}/{n}", end="", flush=True), workers=w)
    print(f"\n{time.time() - t0:.0f}s")
    print(json.dumps({k: rep[k] for k in ("summary", "by_year", "by_coin", "by_rule", "by_slot", "skips_by_reason")},
                     indent=1))
