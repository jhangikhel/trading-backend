"""
Backtest of the two evening strategies: DP Overnight (ETH call spreads) and DP 21:30 trend (BTC / ETH spreads)
==============================================================================================================
The rules of daily_premium_overnight.py and daily_premium_trend21.py - their own constants, read from those modules -
replayed on Delta's 5-minute mark candles, with the costs, settlement and default stop of the Daily premium
backtest (daily_premium_bt). Both open the evening before and settle at 12:00 UTC on the expiry day, the `day` of
a trade.

  ov   four ETH entries (ENTRIES): sells the call 0.5 x the expected move above the price and buys the one 1.25 x
       above it, only when that entry time's credit is below its median of the last 60 evenings; held to expiry
       unless the default stop (4 x ATR) is reached.
  t21  16:00 UTC, BTC and ETH: a put spread above the 24-hour average, a call spread below; take profit at half the
       credit, stop at a loss of 2 x the credit (half the bought option is kept to expiry), default stop 2 x ATR;
       saturday_x times the contracts on a Saturday expiry (size_up, before the caps).

settings = live_settings(key): the saved settings' sizes, the default stop's switch and the paper liquidation
estimate, as the paper and live trades use them; sizing(key, settings): daily_premium_bt.size_day's settings.
Up to now (asof, daily_premium_bt.asof_for): the entries made by then; one still running is reason "OPEN", valued at
the latest candle.
"""
import statistics
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import daily_premium_bt as bt
import daily_premium_overnight as ov
import daily_premium_trend21 as t21
import dp_stop

BAR = bt.BAR
KEYS = ("ov", "t21")
MODULE = {"ov": ov, "t21": t21}
COINS = {"ov": [ov.U], "t21": list(t21.COINS)}
ENTRIES_PER_DAY = {"ov": len(ov.ENTRIES), "t21": 1}   # the settings' sizes are for the whole evening
SIZE_KEYS = ("risk_pct", "max_loss_usd", "max_lots", "double_after_losses")
WARM_DAYS = 110          # evenings read before the first day: the cheap-evening check looks back Z_WINDOW of them


def live_settings(key):
    """The settings the strategy trades with now: its saved sizes, the default stop (0 = off) and the paper
    liquidation estimate."""
    import daily_premium as dp
    s = MODULE[key].get_settings()
    return {**{k: s[k] for k in SIZE_KEYS},
            **({"saturday_x": s["saturday_x"]} if key == "t21" else {}),
            "default_sl_atr": dp_stop.x_for(MODULE[key].STRATEGY, dp.get_settings().get("default_sl_atr")),
            "liq_close_at": bt.liq_close_at()}


def sizing(key, s):
    """daily_premium_bt.size_day's settings: each trade's share of the evening's risk, $ cap and contracts, as live."""
    n = ENTRIES_PER_DAY[key]
    return {"risk_pct": float(s["risk_pct"]) / n, "lots_cap": int(s["max_lots"]) // n,
            "max_risk_usd": float(s["max_loss_usd"]) / n if s.get("max_loss_usd") else None,
            "double_after_losses": bool(s.get("double_after_losses")), "skip_zero_lots": True}


# ---------------------------------------------------------------- one trade
def _trade(key, u, day, d, leg, a, b, te, em, spot, sp, s, asof):
    """The spread leg = (type "C" / "P", sold strike, bought strike) with 5-minute marks a / b, opened at the close
    of candle te and followed to its end. A trade (per 1 coin) or a skip."""
    typ, ks, kl = leg
    q, texp = (1 if typ == "C" else -1), d.texp
    settled = asof is None or asof >= texp + bt.SETTLE_WAIT
    hs, fee = bt.half_spread, bt.fee
    s_in, l_in = a[te] - hs(u, a[te]), b[te] + hs(u, b[te])
    credit, width = s_in - l_in, abs(kl - ks)
    fees = fee(spot, s_in, u) + fee(spot, l_in, u)
    if credit <= 0 or width <= credit - fees:
        return {"skip": "no credit after the spread"}
    spread_in = hs(u, a[te]) + hs(u, b[te])
    x = float(s.get("default_sl_atr") or 0)
    dsl = bt.DefaultStop(u, day, d, leg, credit, te, texp, em, x) if x > 0 else None
    liq = float(s.get("liq_close_at") or 0)      # the paper liquidation estimate, as daily_premium_bt.simulate_day
    liq_level = s_in + liq * (width - credit) if liq > 0 and width > credit else None

    def close(t, ps, pl, px, keep=0.0):
        """(cost to close, fees, half spreads, sold leg's price, bought leg's price) at marks ps / pl with the coin
        at px; keep: the share of the bought option that is not sold."""
        xs, xl = ps + hs(u, ps), max(pl - hs(u, pl), 0.0)
        return (xs - (1 - keep) * xl, fee(px, xs, u) + (1 - keep) * fee(px, xl, u),
                hs(u, ps) + (1 - keep) * min(hs(u, pl), pl), xs, xl)

    out, why, xt, keep, stop, last = None, "EXPIRY", texp, 0.0, None, te
    end = texp - BAR if asof is None else min(texp - BAR, asof - BAR + 1)
    for t in range(te + BAR, end, BAR):
        if t not in a or t not in b:
            continue
        last = t
        hit = dsl.hit(t) if dsl is not None else None
        if hit:
            lvl, px, la, lc = hit
            out, why, xt = close(t, *dsl.exit_prices(t, a[t], b[t], px), px), "DEFAULT_STOP", t + BAR
            stop = {"level": lvl, "price": px, "atr_level": la, "chain_level": lc}
            break
        if key == "t21":
            c = close(t, a[t], b[t], sp.get(t, spot))
            loss = c[0] + c[1] + fees - credit          # as t21.open_loss
            if -loss >= t21.TP_X * credit:
                out, why, xt = c, "TAKE_PROFIT", t + BAR
                break
            if loss >= t21.STOP_X * credit:             # part of the bought option is held to expiry
                keep = t21.KEEP
                out, why = close(t, a[t], b[t], sp.get(t, spot), keep), "STOP_LOSS"
                break
        if liq_level is not None and a[t] >= liq_level:
            out, why, xt = close(t, a[t], b[t], sp.get(t, spot)), "LIQ_GUARD", t + BAR
            break
    settle = src = mark_time = None
    if settled:
        settle, src = bt.settlement(u, day, ks, sp, texp)
    worth = lambda k: max(0.0, (settle - k) * q)
    if out is None and settled:
        out = (worth(ks) - worth(kl), 0.0, 0.0, worth(ks), worth(kl))
    elif out is None or (keep and not settled):          # still running: valued at the latest candle
        for t in range(last + BAR, end, BAR):
            last = t if t in a and t in b else last
        if out is None:
            out = close(last, a[last], b[last], sp.get(last, spot))
        else:
            xl = max(b[last] - hs(u, b[last]), 0.0)
            out = (out[0] - keep * xl, out[1], out[2], out[3], (1 - keep) * out[4] + keep * xl)
        why, mark_time = "OPEN", bt._iso(last + BAR)
    elif keep:
        out = (out[0] - keep * worth(kl), out[1], out[2], out[3], (1 - keep) * out[4] + keep * worth(kl))
    cost, exit_fees, spread_out, xs, xl = out
    max_loss, pnl = width - credit + fees, credit - fees - cost - exit_fees
    name = "call" if typ == "C" else "put"
    return {"underlying": u, "day": day.strftime("%Y-%m-%d"), "entry_time": bt._iso(te + BAR), "exit_time": bt._iso(xt),
            "spot": spot, "expected_move": em, "credit": credit, "credit_ratio": credit / width, "width": width,
            "fees": fees, "exit_fees": exit_fees, "spread_cost": spread_in + spread_out, "exit_cost": cost + exit_fees,
            "max_loss": max_loss, "size_loss": max_loss, "pnl": pnl, "r": pnl / max_loss, "reason": why, "sides": typ,
            "settle": settle, "settle_source": src, "default_stop": stop,
            "fills": [{"leg": f"short_{name}", "strike": ks, "action": "sell", "entry": s_in, "exit": xs},
                      {"leg": f"long_{name}", "strike": kl, "action": "buy", "entry": l_in, "exit": xl}],
            **({"mark_time": mark_time} if mark_time else {})}


# ---------------------------------------------------------------- one evening
def _nearest(d, u, typ, target, reach, te):
    """(strike, its marks): the listed strike nearest target, within reach (ov.pick)."""
    for k in sorted(bt.strike_candidates(u, target - reach, target + reach), key=lambda k: abs(k - target)):
        m = d.option(typ, k, need_from=te)
        if m and te in m:
            return k, m
    return None, None


def _ov_day(day, s, asof, trade=True):
    """{entry "HH:MM": trade / skip, with z (credit / expected move) when it could be measured}. The trade is made
    whether or not the evening is cheap (known once every evening is read). trade False: z only (the warm-up)."""
    u, out = ov.U, {}
    base = int((day - timedelta(days=1)).timestamp())
    times = {f"{h:02d}:{m:02d}": base + h * 3600 + m * 60 for h, m in ov.ENTRIES}
    if asof is not None and min(times.values()) > asof:
        return {k: {"future": True} for k in times}
    d = bt.Day(u, day)
    try:
        tv = base + ov.VOL_HOUR * 3600
        sp, texp = d.spot(need_from=tv - bt.VOL_DAYS * 86400), d.texp
        settled = asof is None or asof >= texp + bt.SETTLE_WAIT
        px = [sp[t] for t in sorted(sp) if tv - bt.VOL_DAYS * 86400 <= t < tv]
        hours = (texp - tv) / 3600
        em_v = bt.expected_move(px[-1], bt.realized_sigma(px), hours) if len(px) >= 100 else None
        for key, te0 in times.items():
            if asof is not None and te0 > asof:
                out[key] = {"future": True}
                continue
            te = te0 - BAR
            if em_v is None or te not in sp or (settled and texp - BAR not in sp):
                out[key] = {"skip": "no perp price"}
                continue
            em, spot = em_v * ((texp - te0) / 3600 / hours) ** 0.5, sp[te]
            k1, a = _nearest(d, u, "C", spot + ov.SHORT_AT * em, 0.3 * em, te)
            k2, b = _nearest(d, u, "C", spot + ov.LONG_AT * em, 0.3 * em, te)
            if k1 is None or k2 is None or k2 <= k1:
                out[key] = {"skip": "strikes not listed"}
                continue
            z = ov.premium_z({k1: a[te], k2: b[te]}, k1, k2, em)
            if z is None:
                out[key] = {"skip": "credit too small or too large"}
                continue
            if not trade:
                out[key] = {"skip": "warm-up", "z": z}
                continue
            k3, c = _nearest(d, u, "C", spot + ov.BUY_AT * em, 0.3 * em, te)
            if k3 is None or k3 <= k1 or ov.premium_z({k1: a[te], k3: c[te]}, k1, k3, em) is None:
                out[key] = {"skip": "credit too small or too large", "z": z}
                continue
            out[key] = {**_trade("ov", u, day, d, ("C", k1, k3), a, c, te, em, spot, sp, s, asof), "z": z}
        return out
    finally:
        d.save()


def _t21_day(u, day, s, asof):
    te0 = int((day - timedelta(days=1)).timestamp()) + t21.ENTRY_HOUR * 3600
    if asof is not None and te0 > asof:
        return {"future": True}
    d = bt.Day(u, day)
    try:
        te = te0 - BAR
        sp, texp = d.spot(need_from=te0 - 86400), d.texp
        if te not in sp or ((asof is None or asof >= texp + bt.SETTLE_WAIT) and texp - BAR not in sp):
            return {"skip": "no perp price"}
        before = [sp[t] for t in sp if te0 - 86400 <= t < te0]
        if len(before) < 144:
            return {"skip": "not enough history for the trend"}
        spot, em = sp[te], None
        for k in sorted(bt.strike_candidates(u, spot * 0.98, spot * 1.02), key=lambda k: abs(k - spot))[:16]:
            c, p = d.option("C", k, need_from=te), d.option("P", k, need_from=te)
            if c and p and te in c and te in p:
                em = (c[te] + p[te]) / dp_stop.EM_FACTOR
                break
        if em is None:
            return {"skip": "no at-the-money straddle"}
        typ, q = ("P", -1) if spot > sum(before) / len(before) else ("C", 1)
        ks, a = d.first_listed(typ, spot + q * t21.K * em, q, te, 40)
        kl, b = d.first_listed(typ, ks + q * max(bt.STEP[u], t21.W * em), q, te, 40) if ks is not None else (None, None)
        if kl is None:
            return {"skip": "strikes not listed"}
        r = _trade("t21", u, day, d, (typ, ks, kl), a, b, te, em, spot, sp, s, asof)
        up = t21.size_up(s, day)
        return r if "skip" in r or up == 1 else {**r, "size_up": up}
    finally:
        d.save()


# ---------------------------------------------------------------- the backtest
def _pool(fn, jobs, progress):
    """[fn(*job)], 4 at a time; an error is a skip."""
    done, lock = 0, threading.Lock()

    def one(job):
        nonlocal done
        try:
            r = fn(*job)
        except Exception as e:
            r = {"skip": f"data error: {e}"}
        with lock:
            done += 1
            if progress:
                progress(done, len(jobs))
        return r
    with ThreadPoolExecutor(4) as ex:
        return list(ex.map(one, jobs))


def select_trades(key, from_date, to_date, settings=None, progress=None, asof=None):
    """(trades per 1 coin before sizing, skips, settings, coins, last day 'YYYY-MM-DD') of "ov" / "t21", as
    daily_premium_bt.select_trades."""
    s = {**live_settings(key), **(settings or {})}
    d0 = datetime.strptime(from_date, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    d1, days = bt.backtest_days(d0, to_date, [bt.expiry_hour(u) for u in COINS[key]], asof)
    trades, skips = [], []

    def keep(r, u, day):
        if r.get("future"):
            return
        if "skip" in r:
            skips.append({"day": day.strftime("%Y-%m-%d"), "underlying": u, "reason": r["skip"],
                          "entry_hour": r.get("hour", t21.ENTRY_HOUR)})
        else:
            trades.append(r)
    if key == "t21":
        jobs = [(u, day) for day in days for u in COINS[key]]
        for (u, day), r in zip(jobs, _pool(lambda u, day: _t21_day(u, day, s, asof), jobs, progress)):
            keep(r, u, day)
    elif days:
        run = [d0 - timedelta(days=i) for i in range(WARM_DAYS, 0, -1)] + days
        found = _pool(lambda day: _ov_day(day, s, asof, trade=day >= d0), [(x,) for x in run], progress)
        for h, m in ov.ENTRIES:
            hist = []                                   # this entry time's z of every evening so far
            for day, got in zip(run, found):
                r = got if "skip" in got else got[f"{h:02d}:{m:02d}"]
                before = hist[-ov.Z_WINDOW:]
                if r.get("z") is not None:
                    hist.append(r["z"])
                    if "skip" not in r and not (len(before) >= ov.Z_MIN and r["z"] < statistics.median(before)):
                        r = {"skip": "options not cheap at this entry"}
                if day >= d0:
                    keep({**r, "hour": h} if "skip" in r else r, ov.U, day)
    trades.sort(key=lambda t: (t["day"], t["entry_time"], t["underlying"]))
    return trades, skips, s, COINS[key], to_date if asof is not None else d1.strftime("%Y-%m-%d")


def run_backtest(key, from_date, to_date, settings=None, start_capital=1000.0, progress=None, upto_now=False):
    """The strategy's own backtest (daily_premium_bt._report's report); start_capital = its capital."""
    asof = bt.asof_for(to_date) if upto_now else None
    trades, skips, s, coins, to_day = select_trades(key, from_date, to_date, settings, progress, asof)
    return bt._report(trades, skips, sizing(key, s), coins, start_capital, from_date, to_day, asof=asof)
