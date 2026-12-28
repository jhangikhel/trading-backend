"""
Iron Condor section - backtest of iron_condor_paper.py's rules
==============================================================
Real Delta 5-minute option marks (the same data and cache as
daily_premium_bt.py). Fills at the mark -/+ half the usual bid/ask spread, plus
Delta's option fees (on the fill price, as the paper trade books them); one
trade per coin per day, priced at the close of the entry hour's first 5-minute
candle (hh:05, when the paper trade enters), checked once per 5-minute candle
for take profit, stop and the tested-side close, otherwise settled at Delta's
own settlement price (settlement: read from Delta's settled options, as the
paper trade does) with the fee on the options that expire in the money.
Sizing: daily_premium_bt._report (max loss at entry = risk % of the balance at
the start of the day, compounding as the account does; of the start capital when
account_usd fixes the amount; capped in contracts, and in USD when set); a trade too
small for one contract is a skipped day, as in the paper trade.
Strikes are picked the way the paper trade picks them from the live chain
(iron_condor_paper.pick): the at-the-money strike is the listed strike nearest
the price with both a call and a put mark (at most 2% away), and each wing is
the nearest listed strike at or beyond its target, searched on Delta's finest
strike grid (daily_premium_bt.STEP: BTC 200, ETH 10, Gold 10) plus the strikes
it lists between that grid's points (daily_premium_bt.OFF_GRID: BTC's every 500).

The engine is research/dp_condor_fly.py (the condor / butterfly study) reduced
to the rules the paper trade can run.

Rules taken over from Daily Premium (see iron_condor_paper.DEFAULTS): the
option-price filter (min_iv_rv / max_iv_rv), the "price already moved a lot
today" skip (max_pre_move) and the losing-streak pause (pause_days). The
quiet-day skip (min_quiet_range / quiet_hours) is a setting, off by default.
IV sizing (iron_condor_paper.iv_size_rule): every trade carries its at-the-money
IV, IV rank (vs the entry IVs of the 30 days before, read for the days before
from_date too) and IV / 24-hour realized volatility; trades the rule picks take
iv_size x the contracts, after every cap (size_mult, see daily_premium_bt._report).
Research only, not in the paper trade (they did not help in 2025-2026): the
24-hour trend tilt (tilt: the side the trend moves away from comes closer, the
other goes further out) and the stop with part of the bought options held to
expiry (sl + sl_keep).
"""
import json
import math
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import daily_premium_bt as bt
import delta_costs
import iron_condor_paper as icp
import trail_rules
from iron_condor_paper import IV_RANK_DAYS, LAST_HOUR, RV_HOURS, atm_iv, iv_rank, iv_size_rule, market_filters, quiet_range
from iron_condor_paper import PAUSE_LOOKBACK_DAYS, PAUSE_LOOKBACK_MAX_DAYS, delta_settlement, index_settlement, price_from_settled

BAR = bt.BAR
ATM_LIMIT = 0.02     # the at-the-money strike is at most this share of the price away (iron_condor_paper.pick)
LIST_TRIES = 30      # bt.STEP grid strikes looked at beyond a target (and the OFF_GRID ones among them) before it counts as not listed


class Book:
    """Cached option lookups + fill prices of one coin-day (expiry day)."""

    def __init__(self, u, day, frm, look_hours=24):
        self.u, self.d, self.frm = u, bt.Day(u, day), frm
        self.sp = self.d.spot(need_from=frm - max(24, look_hours) * 3600)
        self.memo = {}
        self.S_exp = self.S_src = None    # settlement price and its source (one_day sets them)
        self.asof, self.settled = None, True   # a backtest up to now: prices read up to asof (one_day sets them)

    def opt(self, typ, k):
        if (typ, k) not in self.memo:
            self.memo[(typ, k)] = self.d.option(typ, k, need_from=self.frm) or {}
        return self.memo[(typ, k)]

    def listed(self, typ, start, dr, t, tries=LIST_TRIES):
        """The nearest strike at or beyond `start` (dr: +1 up, -1 down) with a mark at t, or None - as the paper
        trade picks a leg from the live chain (iron_condor_paper.pick), on Delta's finest grid (bt.STEP) and
        the strikes it lists between that grid's points (bt.OFF_GRID)."""
        step = bt.STEP[self.u]
        if dr > 0:                                      # pick's own test: at or beyond the target
            ks = bt.strike_candidates(self.u, start, math.ceil(start / step) * step + (tries - 1) * step)
        else:
            ks = bt.strike_candidates(self.u, math.floor(start / step) * step - (tries - 1) * step, start)[::-1]
        for k in ks:
            if t in self.opt(typ, k):
                return k
        return None

    def atm(self, spot, t):
        """The strike nearest `spot` with both a call and a put mark at t, at most ATM_LIMIT of the price away,
        or None - as iron_condor_paper.pick picks it from the live chain (on the bt.STEP grid and bt.OFF_GRID;
        a price exactly halfway between two such strikes takes the lower one)."""
        lim = ATM_LIMIT * spot
        for k in sorted(bt.strike_candidates(self.u, spot - lim, spot + lim), key=lambda x: abs(x - spot)):
            if t in self.opt("C", k) and t in self.opt("P", k):
                return k
        return None

    def spread(self, typ, target, width, t, short=None):
        """(typ, short, long) with the short at/beyond `target` (or at `short`), or None."""
        dr = 1 if typ == "C" else -1
        ks = short if short is not None else self.listed(typ, target, dr, t)
        if ks is None:
            return None
        kl = self.listed(typ, ks + dr * max(bt.STEP[self.u], width), dr, t)
        return None if kl is None else (typ, ks, kl)

    def fill(self, typ, k, t, sell_now):
        """(price, half spread, fee) for selling (sell_now) or buying one option at t; None without a mark."""
        m, S = self.opt(typ, k).get(t), self.sp.get(t)
        if m is None or S is None:
            return None
        h = bt.half_spread(self.u, m)
        px = max(m - h, 0.0) if sell_now else m + h
        return px, h, bt.fee(S, px, self.u)      # fee on the fill price, as the paper trade books it


def settle(s, S):
    typ, ks, kl = s
    return max(0.0, min(abs(kl - ks), (S - ks) if typ == "C" else (ks - S)))


def intrinsic(typ, k, S):
    return max((S - k) if typ == "C" else (k - S), 0.0)


_settle = {"data": {}}
_settle_lock = threading.Lock()


def _settle_file(u):
    return os.path.join(bt.CACHE, f"ic_settlement_{u}.json")


def settlement(u, day, k):
    """(price, source) the coin's daily option of expiry day `day` settled at: "delta" = Delta's own
    settlement, worked out from the settled value of its call or put at strike k (the strike must have been
    listed), as the paper trade reads it (iron_condor_paper.settle_legs); without them "index" = Delta's rule
    from its index (iron_condor_paper.index_settlement); (None, None) without either. Cached per coin in
    CACHE/ic_settlement_<coin>.json (an index value only once the day is 3 days old, so a value Delta had not
    published yet is read again)."""
    key = day.strftime("%Y-%m-%d")
    with _settle_lock:
        got = _settle["data"].get(u)
        if got is None:
            try:
                with open(_settle_file(u)) as f:
                    got = json.load(f)
            except Exception:
                got = {}
            _settle["data"][u] = got
        if key in got:
            return tuple(got[key])
    texp = int(day.timestamp()) + bt.expiry_hour(u) * 3600
    S, src, sure = None, None, True
    try:
        vc = delta_settlement(bt.option_symbol(u, "C", k, day))
        vp = None if vc else delta_settlement(bt.option_symbol(u, "P", k, day))
        if vc:
            S = price_from_settled(k, "call", vc)
        elif vp:
            S = price_from_settled(k, "put", vp)
        elif vc == 0 and vp == 0:
            S = float(k)
        src = "delta" if S is not None else None
    except Exception:
        sure = False                                    # network: not cached, read again next time
    if S is None:
        try:
            S = index_settlement(u, texp)
            src = "index" if S is not None else None
        except Exception:
            sure = False
    if S is not None and sure and (src == "delta" or texp < time.time() - 3 * 86400):
        with _settle_lock:
            got = _settle["data"][u]
            got[key] = [S, src]
            try:                                        # a failed write only means it is read again next time
                os.makedirs(bt.CACHE, exist_ok=True)
                tmp = _settle_file(u) + f".{threading.get_ident()}.tmp"
                with open(tmp, "w") as f:
                    json.dump(got, f)
                os.replace(tmp, _settle_file(u))
            except OSError:
                pass
    return S, src


def short_distances(s, up):
    """(call k, put k) in EM: the trend tilt brings the side the price moves away from closer
    (the put side in an up trend) and moves the other side further out."""
    k, tilt = float(s["k"]), float(s.get("tilt") or 0)
    if not tilt or up is None:
        return k, k
    return (k + tilt, max(0.1, k - tilt)) if up else (max(0.1, k - tilt), k + tilt)


def entry(bk, s, te, em, atm, up=None):
    S = bk.sp[te]
    w = float(s["w"]) * em
    if s["structure"] == "fly":
        sides = [bk.spread("C", atm, w, te, short=atm), bk.spread("P", atm, w, te, short=atm)]
    else:
        kc, kp = short_distances(s, up)
        sides = [bk.spread("C", S + kc * em, w, te), bk.spread("P", S - kp * em, w, te)]
    return None if None in sides else sides


def tested(s, sides, S, em):
    """The side (spread tuple) to close now, or None."""
    if len(sides) < 2:
        return None
    c = next(x for x in sides if x[0] == "C")
    p = next(x for x in sides if x[0] == "P")
    trig = float(s["trigger"]) * em
    if s["structure"] == "fly":
        if abs(S - c[1]) < trig:
            return None
        return c if S > c[1] else p
    if S >= c[1] - trig:
        return c
    if S <= p[1] + trig:
        return p
    return None


def _ist(ts):
    return datetime.fromtimestamp(ts + 19800, timezone.utc).strftime("%H:%M")


def simulate(bk, s, te, em, atm, up=None):
    """One trade (dict for daily_premium_bt._report) or {"skip": reason}."""
    sides = entry(bk, s, te, em, atm, up)
    if sides is None:
        return {"skip": "strikes not listed"}
    cash = credit = fees = spr = 0.0
    fills = []
    # paper liquidation estimate (liq_guard): each sold leg's margin = its spread's width less the credit; the
    # whole trade closes once a sold leg's mark has risen liq_close_at of that from its fill
    liq_at, liq_levels = float(s.get("liq_close_at") or 0), {}
    for typ, ks, kl in sides:
        a, b = bk.fill(typ, ks, te, True), bk.fill(typ, kl, te, False)
        margin = max(abs(kl - ks) - (a[0] - b[0]), 0.0)
        if liq_at > 0 and margin > 0:
            liq_levels[(typ, ks)] = a[0] + liq_at * margin
        cash += a[0] - b[0] - a[2] - b[2]
        credit += a[0] - b[0]
        fees += a[2] + b[2]
        spr += a[1] + b[1]
        fills += [{"leg": f"short_{'call' if typ == 'C' else 'put'}", "strike": ks, "action": "sell", "entry": a[0]},
                  {"leg": f"long_{'call' if typ == 'C' else 'put'}", "strike": kl, "action": "buy", "entry": b[0]}]
    width = max(abs(x[2] - x[1]) for x in sides)
    if credit <= 0 or width <= cash:
        return {"skip": "no usable credit"}
    risk, texp = width - cash, bk.d.texp
    # the loss if the price ends beyond a wing, with Delta's fee at settlement: both options of that side then expire
    # in the money and each pays the fee, at most Delta's taker rate x the price (taken at the wing strike); risk
    # (sizing, R) leaves it out, as the paper trade's max loss at entry does
    risk_settled = risk + max(2 * delta_costs.option_rates(bk.u)[0] * kl for _, _, kl in sides)
    tp, sl = float(s["tp"] or 0), float(s["sl"] or 0)
    keep = min(max(float(s.get("sl_keep") or 0), 0.0), 1.0) if sl else 0.0
    adjust = s["adjust"] == "close"
    # the optional profit lock (trail_rules.py), only with both a take-profit and a stop, as live
    plock, lock_best = bool(s.get("profit_lock") and tp and sl), None
    exits = {}                     # (typ, strike) -> exit price
    adj_note, reason, t_exit = None, "EXPIRY", texp
    held = []                      # bought options (typ, strike) kept after the stop, `keep` of a contract each

    def close_cost(side, t):
        """(cost incl. fees, half spreads, {strike: price}) of buying the spread back at t, None without a price."""
        a, b = bk.fill(side[0], side[1], t, False), bk.fill(side[0], side[2], t, True)
        if a is None or b is None:
            return None
        return a[0] - b[0] + a[2] + b[2], a[1] + b[1], a[2] + b[2], {side[1]: a[0], side[2]: b[0]}

    # every 5-minute candle that closes before expiry: live checks the one closing at expiry only once the options
    # have expired (the trade then settles), so it is not checked here either; up to now: every candle closed by asof
    end = texp - BAR if bk.asof is None else min(texp - BAR, bk.asof - BAR + 1)
    last_ok = None                 # the latest candle with every price of the sides still open
    for t in range(te + BAR, end, BAR):
        cc = [close_cost(x, t) for x in sides]
        if None in cc:
            continue
        last_ok = t
        pnl = cash - sum(c[0] for c in cc)
        hit = "TAKE_PROFIT" if tp and pnl >= tp * credit else "STOP_LOSS" if sl and pnl <= -sl * credit else None
        if not hit and plock:      # after the take-profit and the stop, as live (CondorSection._manage)
            lock_best, locked = trail_rules.lock_check(pnl, credit, lock_best)
            if locked:
                hit = "PROFIT_LOCK"
        if not hit and liq_levels and any(bk.opt(x[0], x[1]).get(t, 0.0) >= liq_levels.get((x[0], x[1]), math.inf)
                                          for x in sides):
            hit = "LIQ_GUARD"
        if hit:
            for x, c in zip(sides, cc):
                exits.update({(x[0], k): v for k, v in c[3].items()})
                spr += c[1]
                fees += c[2]
            cash, reason, t_exit = pnl, hit, t + BAR
            if hit == "STOP_LOSS" and keep:   # part of each bought option is not sold but held to expiry
                for x in sides:
                    b = bk.fill(x[0], x[2], t, True)
                    cash -= keep * (b[0] - b[2])
                    spr -= keep * b[1]
                    fees -= keep * b[2]
                    held.append((x[0], x[2]))
                adj_note, t_exit = f"stop {_ist(t + BAR)}, {keep:.0%} of the bought options held", texp
            sides = []
            break
        if adjust and texp - t > LAST_HOUR:
            x = tested(s, sides, bk.sp[t], em)
            if x is not None:
                c = cc[sides.index(x)]
                cash -= c[0]
                spr += c[1]
                fees += c[2]
                exits.update({(x[0], k): v for k, v in c[3].items()})
                sides = [y for y in sides if y != x]
                adj_note = f"{'call' if x[0] == 'C' else 'put'} side closed {_ist(t + BAR)}"
    mark_time = None
    if not bk.settled and t_exit == texp:
        # still running (a backtest up to now): what is still held is valued at the latest candle with every price,
        # as if closed then (sides bought back, kept options sold, fees included); listed open, not counted
        t_mark = last_ok if sides and last_ok is not None else te
        if not sides:              # only the options kept after the stop: their latest candle (else the entry's)
            t_mark = max([t for t in range(te, end, BAR)
                          if all(bk.fill(typ, k, t, True) is not None for typ, k in held)] or [te])
        for x in sides:
            c = close_cost(x, t_mark) or close_cost(x, te)
            cash -= c[0]
            spr += c[1]
            fees += c[2]
            exits.update({(x[0], k): v for k, v in c[3].items()})
        for typ, k in held:
            b = bk.fill(typ, k, t_mark, True) or (0.0, 0.0, 0.0)
            cash += keep * (b[0] - b[2])
            spr += keep * b[1]
            fees += keep * b[2]
            exits[(typ, k)] = b[0]
        held, sides, reason, mark_time = [], [], "OPEN", bt._iso(t_mark + BAR)
    S = None if not bk.settled else bk.S_exp if bk.S_exp is not None else bk.sp[texp - BAR]
    for typ, k in held:            # Delta's fee on an option that expires in the money, as the paper trade books it
        v = intrinsic(typ, k, S)
        cash += keep * (v - bt.fee(S, v, bk.u))
        fees += keep * bt.fee(S, v, bk.u)
    if sides:                      # held to expiry
        cash -= sum(settle(x, S) for x in sides)
        for typ, ks, kl in sides:
            for k in (ks, kl):
                exits[(typ, k)] = intrinsic(typ, k, S)
                cash -= bt.fee(S, exits[(typ, k)], bk.u)
                fees += bt.fee(S, exits[(typ, k)], bk.u)
    for f in fills:
        f["exit"] = exits.get(("C" if f["leg"].endswith("call") else "P", f["strike"]))
    day = datetime.fromtimestamp(texp, timezone.utc).strftime("%Y-%m-%d")
    return {"day": day, "underlying": bk.u, "structure": s["structure"],
            "entry_time": bt._iso(te), "exit_time": bt._iso(t_exit), "spot": bk.sp[te], "em": em,
            "credit": credit, "fees": fees, "spread_cost": spr, "max_loss": risk, "max_loss_settled": risk_settled,
            "pnl": cash, "r": cash / risk,
            "reason": reason, "adjusted": adj_note, "fills": fills, "credit_ratio": credit / width,
            "settle_price": S if t_exit == texp and S is not None else None,
            "settle_source": bk.S_src if t_exit == texp and S is not None else None} \
        | ({"mark_time": mark_time} if mark_time else {})


def market(bk, te, em, trend_hours=24, quiet_hours=12):
    """{iv_rv, pre_move, up, quiet_range} at the entry, as Daily Premium measures them: the straddle's
    expected move / the move the last VOL_DAYS days of 5-minute swings imply; the move since 00:00 UTC in
    EM; price above (True) / below (False) its trend_hours average, None without enough history; the
    price range of the last quiet_hours hours in EM (iron_condor_paper.quiet_range)."""
    S = bk.sp[te]
    sig = bt.realized_sigma([bk.sp[t] for t in sorted(bk.sp) if te - bt.VOL_DAYS * 86400 <= t < te])
    em_real = bt.expected_move(S, sig, (bk.d.texp - te - BAR) / 3600) if sig else None   # from the candle's close
    th = int(trend_hours or 24)
    hist = [bk.sp[t] for t in sorted(bk.sp) if te - th * 3600 <= t < te]
    t0 = bk.sp.get(te - te % 86400)
    qh = int(quiet_hours or 12)
    return {"iv_rv": em / em_real if em_real else None,
            "pre_move": abs(S - t0) / em if t0 else 0.0,
            "up": (S > sum(hist) / len(hist)) if len(hist) >= th * 6 else None,
            "quiet_range": quiet_range([bk.sp[t] for t in bk.sp if te - qh * 3600 <= t < te], em, qh),
            "rv24": bt.realized_sigma([bk.sp[t] for t in sorted(bk.sp) if te - RV_HOURS * 3600 <= t < te])}


def market_skip(s, m, day=None):
    """The Daily Premium entry filters (iron_condor_paper.market_filters): a skip reason, or None."""
    why = market_filters(s, m, day)
    if why:
        return why
    if s.get("tilt") and s["structure"] == "ic" and m["up"] is None:
        return "not enough history for the trend"
    return None


def one_day(u, day, s, variants=None, asof=None):
    """One coin-day. variants: list of settings dicts simulated on the same prices (research); returns
    a list then, one result per variant, with the market filters NOT applied (iv_rv / pre_move / up are
    on each trade, to filter afterwards). asof (a backtest up to now, bt.data_end()): prices read only up to
    it - an entry whose candle has not closed by then is {"future": True}, and a trade still running whose
    options have not settled (asof < expiry + bt.SETTLE_WAIT) comes back open (reason "OPEN", valued at the
    latest candle: simulate). Without asof the day must have settled (the old behaviour)."""
    h = int(s["entry_hour_utc"])
    rel = h if h < bt.expiry_hour(u) else h - 24    # hours from 00:00 UTC of the expiry day
    te = int(day.timestamp()) + rel * 3600
    if asof is not None and te + BAR > asof:
        return {"future": True}    # not entered yet: the entry candle (te to te + 5 min) has not closed
    bk = Book(u, day, te, max(bt.VOL_DAYS * 24, int(s.get("trend_hours") or 24), int(s.get("quiet_hours") or 12)))
    bk.asof = asof
    bk.settled = asof is None or asof >= bk.d.texp + bt.SETTLE_WAIT
    try:
        if (bk.settled and bk.d.texp - BAR not in bk.sp) or te not in bk.sp:
            return {"skip": "no price data"}
        atm = bk.atm(bk.sp[te], te)
        if atm is None:
            return {"skip": "no at-the-money straddle"}
        em = (bk.opt("C", atm)[te] + bk.opt("P", atm)[te]) / 0.8
        m = market(bk, te, em, s.get("trend_hours"), s.get("quiet_hours"))
        iv = atm_iv(bk.sp[te], atm, (bk.d.texp - te - BAR) / 3600, bk.opt("C", atm)[te], bk.opt("P", atm)[te])
        ivx = {"iv_atm": iv, "iv_rv24": iv / m["rv24"] if iv and m["rv24"] else None}
        if variants is None:
            why = market_skip(s, m, day)
            if why:
                return {"skip": why, **ivx}
        if bk.settled:
            bk.S_exp, bk.S_src = settlement(u, day, atm)
        if bk.settled and bk.S_exp is None:   # neither Delta's settlement nor its index: the perp's last 30 minutes
            px = [bk.sp[t] for t in range(bk.d.texp - 1800, bk.d.texp, BAR) if t in bk.sp]
            if not px:
                return {"skip": "no settlement price", **ivx}
            bk.S_exp, bk.S_src = sum(px) / len(px), "perp"
        out = []
        for v in (variants or [s]):
            r = simulate(bk, v, te, em, atm, m["up"])
            r.update(entry_hour=h, iv_rv=m["iv_rv"], pre_move=m["pre_move"],
                     trend=None if m["up"] is None else "up" if m["up"] else "down", **ivx)
            out.append(r)
        return out if variants is not None else out[0]
    finally:
        bk.d.save()


def entry_iv(u, day, hour):
    """The at-the-money IV (iron_condor_paper.atm_iv) at the entry hour of this expiry day; None without
    prices. Read only for settled days (the cache keeps whatever it fetched)."""
    h = int(hour)
    te = int(day.timestamp()) + (h if h < bt.expiry_hour(u) else h - 24) * 3600
    bk = Book(u, day, te)
    try:
        S = bk.sp.get(te)
        atm = bk.atm(S, te) if S else None
        if atm is None:
            return None
        return atm_iv(S, atm, (bk.d.texp - te - BAR) / 3600, bk.opt("C", atm)[te], bk.opt("P", atm)[te])
    finally:
        bk.d.save()


def size_by_iv(s, trades, ivs):
    """Puts iv_rank, size_mult and size_note on each trade. ivs: {(coin, 'YYYY-MM-DD'): entry IV} of every
    coin-day with prices (skipped days too), including the IV_RANK_DAYS before the first trade."""
    for t in trades:
        d = datetime.strptime(t["day"], "%Y-%m-%d")
        hist = [ivs.get((t["underlying"], (d - timedelta(days=i)).strftime("%Y-%m-%d"))) for i in range(1, IV_RANK_DAYS + 1)]
        rank = iv_rank(t.get("iv_atm"), hist)
        mult, why = iv_size_rule(s, rank, t.get("iv_rv24"))
        t.update(iv_rank=rank, size_mult=mult, size_note=why)
    return trades


def _days(from_date, to_date, expiry_hour, asof=None):
    """(first day, last day, [days]) of the expiry days from/to ('YYYY-MM-DD', inclusive) that have settled
    (expiry_hour: the section's expiry, UTC); with asof (a backtest up to now) up to tomorrow's expiry, whose
    entry may already be open (bt.backtest_days)."""
    d0 = datetime.strptime(from_date, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    d1, days = bt.backtest_days(d0, to_date, [expiry_hour], asof)
    return d0, d1, days


def _section(settings, section):
    """(section, settings, coins) of a run: section's defaults under the given settings, its coins only."""
    sec = section or icp.SECTION
    s = {**sec.defaults, **(settings or {})}
    if s.get("liq_close_at") is None:
        s["liq_close_at"] = bt.liq_close_at()   # the paper liquidation estimate, from the risk settings
    if s.get("profit_lock") is None:           # the optional profit lock: the saved setting, as live
        s["profit_lock"] = trail_rules.enabled(sec.key)
    return sec, s, [u for u in s["coins"] if u in sec.coins] or list(sec.coins)


def collect_trades(from_date, to_date, settings=None, section=None):
    """The trades (one_day, the market filters applied; no pause, no sizing, no skip_weekdays) of the expiry
    days from/to: what the losing-streak pause measures (iron_condor_paper.CondorSection._compute_pause, and
    run_backtest's warm-up). section: as run_backtest."""
    sec, s, coins = _section(settings, section)
    jobs = [(u, d) for d in _days(from_date, to_date, sec.expiry_hour)[2] for u in coins]

    def one(job):
        try:
            return one_day(*job, s)
        except Exception as e:
            return {"skip": f"data error: {e}"}
    with ThreadPoolExecutor(4) as ex:
        return [r for r in ex.map(one, jobs) if "skip" not in r and not r.get("future")]


def settled_days(trades, before_day):
    """How many UTC days trades settled on before `before_day` ('YYYY-MM-DD'): the points of the losing-streak
    pause's running result (daily_premium_bt.results_curve)."""
    return len({t["exit_time"][:10] for t in trades if t["exit_time"][:10] < before_day})


def _older_trades(trades, to_day, before_day, n, settings, section, back):
    """trades (the expiry days after to_day - back days) plus older ones, PAUSE_LOOKBACK_DAYS at a time, until they
    hold n settled days before before_day or reach PAUSE_LOOKBACK_MAX_DAYS. Returns the trades."""
    while settled_days(trades, before_day) < int(n) and back < PAUSE_LOOKBACK_MAX_DAYS:
        more = min(PAUSE_LOOKBACK_DAYS, PAUSE_LOOKBACK_MAX_DAYS - back)
        trades = collect_trades((to_day - timedelta(days=back + more)).strftime("%Y-%m-%d"),
                                (to_day - timedelta(days=back + 1)).strftime("%Y-%m-%d"), settings, section) + trades
        back += more
    return trades


def pause_history(to_date, day, n, settings=None, section=None):
    """The trades the losing-streak pause for entries on `day` ('YYYY-MM-DD', UTC) measures, the expiry days up
    to to_date: from PAUSE_LOOKBACK_DAYS before `day`, and further back while they hold fewer than n settled days
    before `day` (up to PAUSE_LOOKBACK_MAX_DAYS). The pause's result depends only on its last n points, so once
    there are n it equals that of the whole history - as run_backtest's warm-up, which looks back the same way.
    Live's pause (iron_condor_paper.CondorSection._compute_pause)."""
    d = datetime.strptime(day, "%Y-%m-%d")
    trades = collect_trades((d - timedelta(days=PAUSE_LOOKBACK_DAYS)).strftime("%Y-%m-%d"), to_date, settings, section)
    return _older_trades(trades, d, day, n, settings, section, PAUSE_LOOKBACK_DAYS)


def run_backtest(from_date, to_date, settings=None, start_capital=1000.0, progress=None, section=None,
                 upto_now=False):
    """from/to: 'YYYY-MM-DD' expiry days (inclusive). section: the iron_condor_paper.CondorSection whose coins
    and defaults apply (default: the BTC/ETH Iron Condor). Returns the report dict (daily_premium_bt._report format).
    No-trade weekdays (skip_weekdays) are dropped after the losing-streak pause, which still counts them.
    upto_now: a to_date of today runs up to now (bt.asof_for: the entries made so far, the running ones listed
    open in "open_trades" and not counted); else only settled expiry days."""
    asof = bt.asof_for(to_date) if upto_now else None
    trades, skips, s, coins, to_day = select_trades(from_date, to_date, settings, progress, section, asof=asof)
    rep = bt._report(trades, skips, sizing_settings(s, coins), coins, start_capital, from_date, to_day, asof=asof)
    sm = rep["summary"]
    sm["stop_loss_exits"] = sum(1 for t in rep["trades"] if t["reason"] == "STOP_LOSS")
    sm["liq_guard_exits"] = sum(1 for t in rep["trades"] if t["reason"] == "LIQ_GUARD")
    sm["profit_lock_exits"] = sum(1 for t in rep["trades"] if t["reason"] == "PROFIT_LOCK")
    sm["adjusted_trades"] = sum(1 for t in rep["trades"] if t.get("adjusted"))
    sm["iv_sized_trades"] = sum(1 for t in rep["trades"] if t.get("size_mult", 1) < 1)
    sm["settled_on_index"] = sum(1 for t in rep["trades"] if t.get("settle_source") in ("index", "perp"))
    rep["settings"] = s
    return rep


def sizing_settings(s, coins):
    """The settings daily_premium_bt sizes a condor with: max_loss_usd is its $ cap per trade; sized from
    the balance at the start of the day, as the paper trade follows the account's balance - or from the start
    capital when a fixed amount is set (account_usd); a trade too small for one contract is skipped, as in the paper trade."""
    return {**s, "underlyings": coins, "max_risk_usd": s.get("max_loss_usd"), "size_from_start": bool(s.get("account_usd")),
            "skip_zero_lots": True}


def select_trades(from_date, to_date, settings=None, progress=None, section=None, asof=None):
    """The trades the section's rules take, in per-coin units, before sizing (every filter here works in R;
    the losing-streak pause with its warm-up and the no-trade weekdays applied). Returns (trades, skips,
    settings, coins, last expiry day 'YYYY-MM-DD'). Shared with the combined backtest (combo_bt), which
    sizes them from one pot. asof (bt.asof_for): up to now - the entries made by then, the trades still
    running open (one_day), and to_date as the last day."""
    sec, s, coins = _section(settings, section)
    d0, d1, days = _days(from_date, to_date, sec.expiry_hour, asof)
    jobs = [(u, d) for d in days for u in coins]
    # the IV rank needs the entry IVs of the IV_RANK_DAYS before the first day
    pre = [(u, d0 - timedelta(days=i)) for i in range(IV_RANK_DAYS, 0, -1) for u in coins] \
        if s.get("iv_rank_below") and days else []
    # the losing-streak pause measures the trades of the PAUSE_LOOKBACK_DAYS before the first day too, as live,
    # and older ones until they hold its settled days (pause_history)
    warm = [(u, d0 - timedelta(days=i)) for i in range(PAUSE_LOOKBACK_DAYS, 0, -1) for u in coins] \
        if s.get("pause_days") and days else []
    results, ivs, done = {}, {}, 0
    warm_trades = []
    lock = threading.Lock()

    def tick():
        nonlocal done
        with lock:
            done += 1
            if progress:
                progress(done, len(jobs) + len(pre) + len(warm))

    def one_iv(job):
        try:
            v = entry_iv(job[0], job[1], s["entry_hour_utc"])
        except Exception:
            v = None
        tick()
        return job, v

    def one(job):
        try:
            r = one_day(*job, s, asof=asof)
        except Exception as e:
            r = {"skip": f"data error: {e}"}
        tick()
        return job, r

    with ThreadPoolExecutor(4) as ex:          # one phase at a time: the phases share cached days
        for (u, d), v in ex.map(one_iv, pre):
            ivs[(u, d.strftime("%Y-%m-%d"))] = v
        warm_trades = [r for _, r in ex.map(one, warm) if "skip" not in r and not r.get("future")]
        for job, r in ex.map(one, jobs):
            results[job] = r
            ivs[(job[0], job[1].strftime("%Y-%m-%d"))] = r.get("iv_atm")
    trades, skips = [], []
    for d in days:
        for u in coins:
            r = results[(u, d)]
            if r.get("future"):        # up to now: not entered yet
                continue
            if "skip" in r:
                skips.append({"day": d.strftime("%Y-%m-%d"), "underlying": u, "entry_hour": s["entry_hour_utc"],
                              "reason": r["skip"]})
            else:
                trades.append(r)
    size_by_iv(s, trades, ivs)
    if s.get("pause_days"):
        if warm:   # the pause's points before the first entry (the evening before the first expiry day at the latest)
            warm_trades = _older_trades(warm_trades, d0, (d0 - timedelta(days=1)).strftime("%Y-%m-%d"),
                                        s["pause_days"], s, sec, PAUSE_LOOKBACK_DAYS)
        paused = []
        kept = bt.pause_below_average(warm_trades + trades, s["pause_days"], paused)
        trades = [t for t in kept if t["day"] >= from_date]
        skips += [x for x in paused if x["day"] >= from_date]
    if s.get("skip_weekdays"):
        keep = []
        for t in trades:
            why = icp.weekday_skip(s, t["day"])
            if why:
                skips.append({"day": t["day"], "underlying": t["underlying"], "entry_hour": t.get("entry_hour"),
                              "reason": why})
            else:
                keep.append(t)
        trades = keep
    return trades, skips, s, coins, to_date if asof is not None else d1.strftime("%Y-%m-%d")
