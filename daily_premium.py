"""
Daily Premium - live/paper trading of the same-day option credit spread
=======================================================================
Rules and backtest: daily_premium_bt.py (strike selection is the same
function in both). This module runs inside the price-monitor loop (api.py
adds monitor_pass to price_triggers.EXTRA_PASSES), so it works whenever the
API is up - independent of the futures strategy scheduler.

Each pass (at most every CHECK_SECONDS):
  1. Bookkeeping: a trade whose leg positions are all closed/expired is
     finished; its P&L = the legs' realized P&L - fees.
  2. Take profit: when buying the spread back (ask of the short - bid of the
     longs) costs <= (1 - TP) x the credit received, the shorts are bought
     back first, then the longs sold.
  3. Entry (strikes: strike_rule "premium" sells the option priced about short_premium x the
     expected move; "em" sells K x EM away. Strikes are picked from mark prices as in the backtest;
     the leg sold needs a bid and the leg bought an offer): if enabled, between ENTRY_HOUR:00 and ENTRY_HOUR:ENTRY_WINDOW_MIN
     UTC for each entry hour (default 02:00, 04:00, 05:00, 06:00, 07:00), one credit spread per
     underlying - skipped while that coin's earlier trade is still open (the side away from the
     24-hour trend; iron condors have their own section, iron_condor_paper.py) on the option
     expiring at 12:00 UTC the same day (an evening entry hour, 13-17 UTC, comes
     after that expiry and takes the next day's option). Lots: max loss <= risk_pct of the strategy capital
     (capital_usd + this strategy's own P&L of the days before today, as the backtest compounds; not set:
     capital_pct of the account equity), capped by max_lots (its own setting;
     the shared max_option_contracts is for manual trades only). Skipped when options are cheap: the straddle's expected
     move below min_iv_rv x the move the last 3 days' price swings imply, and when they are
     expensive: above max_iv_rv x that move. No entries on skip_weekdays (UTC; default Sunday).
     Calm market (the straddle's annual IV <= low_iv): low_iv_size x the lots; at 0 no orders - the trade
     is kept as "tracking" with 0 lots until it would take profit or expire, so it holds the coin's
     slot and counts toward max_trades_per_day exactly like the backtest (it also ends at the default
     stop-loss). Default stop-loss on the coin price (dp_stop, default_sl_atr; every Daily Premium
     strategy): the farther of the option chain's stop and the sold strike +/- 1 x ATR(14) of 1-hour
     candles (Overnight 4 x, 21:30 trend 2 x), worked out every 5 minutes and watched by trade_controls. Paused for the day
    (losing streak) when the strategy's running result is below its average of the last
    pause_below_avg_days settled days: worked out once a UTC day in a background thread by
    simulating every trade of the last PAUSE_LOOKBACK_DAYS days with the backtest (so the
    skipped trades still count and the pause ends when they recover). Longs (protection) are bought first,
     then the shorts sold; if any leg fails every filled leg is undone.
Expired legs are settled by options_trading.settle_expired (same loop) at Delta's own settlement price, as the
backtest settles them.

The strategy has its OWN mode (paper / live), independent of the futures
account mode. Live needs the phrase "SELL OPTIONS" when switched on.
"""
import json
import math
import threading
import time
import traceback
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select

import app_logger
import credential_store as cs
import daily_premium_bt as bt
import dp_stop
import db
import loss_double as ld
import option_capital
import options_market as om
import options_trading as ot
import risk_manager as rm
import trail_rules
from db import dp_settings, dp_trades, option_positions
from delta_broker import DeltaBroker

CHECK_SECONDS = 15
ENTRY_WINDOW_MIN = 30
SOURCE = "daily_premium"
LIVE_PHRASE = "SELL OPTIONS"
SETTLED = ("take_profit", "stop_loss", "expired", "closed")   # dp_trades statuses of a trade that has ended

SETTING_DEFAULTS = {**bt.DEFAULTS, "enabled": False, "mode": "paper", "max_lots": 1000,
                    "capital_usd": None,     # the strategy's own capital (USD) on capital_since; sizes from it + its own P&L
                    "capital_since": None}   # UTC day capital_usd was set (set by save_settings)
LIMITS = {"entry_hour_utc": (0, 17), "k": (0.25, 3.0), "short_premium": (0.03, 0.5), "w": (0.25, 4.0), "tp": (0.0, 0.95),
          "risk_pct": (0.5, 50.0), "trend_hours": (2, 66), "capital_pct": (1.0, 100.0), "max_lots": (1, 10000),
          "max_trades_per_day": (1, 20), "pause_below_avg_days": (2, 30), "low_iv_size": (0.0, 1.0),
          "default_sl_atr": (0.5, 5.0)}
SIZE_RULES = 2   # 2: sized as a % of the capital only (risk_pct 2, no $ cap); older saved sizes take the new defaults once
SIZE_KEYS = ("risk_pct", "max_risk_usd")
PAUSE_LOOKBACK_DAYS = bt.PAUSE_LOOKBACK_DAYS   # days of simulated trades behind the losing-streak pause (40)

_lock = threading.Lock()
_last = {"at": 0.0, "error": None, "checked_at": None}


# ---------------------------------------------------------------- settings
def get_settings():
    with db.begin() as conn:
        row = conn.execute(select(dp_settings.c.settings).where(dp_settings.c.id == 1)).first()
    s = dict(SETTING_DEFAULTS)
    if row and isinstance(row.settings, dict):
        saved = dp_stop.upgrade_saved(row.settings, 2.0, dp_stop.ATR_X)
        old_size = int(row.settings.get("size_rules") or 1) < SIZE_RULES
        s.update({k: v for k, v in saved.items() if k in SETTING_DEFAULTS and not (old_size and k in SIZE_KEYS)})
    return s


def _stored(s):
    """The settings as saved, marked with the default stop's rules version (dp_stop.upgrade_saved) and the
    size rules' (SIZE_RULES)."""
    return {**s, "stop_rules": dp_stop.RULES_VERSION, "size_rules": SIZE_RULES}


def save_settings(updates, phrase=None):
    cur = get_settings()
    new = dict(cur)
    for k, v in (updates or {}).items():
        if k not in SETTING_DEFAULTS or v is None and k not in ("max_credit_ratio", "max_pre_move", "max_risk_usd", "min_iv_rv", "max_iv_rv", "pause_below_avg_days", "low_iv", "skip_weekdays", "capital_usd", "default_sl_atr"):
            continue
        if k == "capital_since":
            continue   # set together with capital_usd
        if k == "capital_usd":
            v = None if v in (None, "", 0) else float(v)
            if v is not None and v < 10:
                raise ValueError("capital_usd must be at least 10 USD (or empty: a share of the account)")
            if v != cur.get("capital_usd"):
                new["capital_since"] = datetime.now(timezone.utc).strftime("%Y-%m-%d") if v is not None else None
            new[k] = v
            continue
        if k in ("pause_below_avg_days", "default_sl_atr") and v in (None, "", 0):   # off
            new[k] = None
            continue
        if k == "skip_weekdays":
            v = sorted({int(x) for x in (v or [])})
            if any(not 0 <= x <= 6 for x in v):
                raise ValueError("skip_weekdays: 0 (Monday) to 6 (Sunday)")
            new[k] = v
            continue
        if k in LIMITS:
            lo, hi = LIMITS[k]
            v = float(v)
            if not lo <= v <= hi:
                raise ValueError(f"{k} must be between {lo} and {hi}")
            v = int(v) if k in ("entry_hour_utc", "max_lots", "trend_hours", "max_trades_per_day", "pause_below_avg_days") else v
        elif k == "mode":
            if v not in ("paper", "live"):
                raise ValueError("mode must be paper or live")
        elif k == "underlyings":
            v = [u for u in v if u in bt.UNDERLYINGS]
            if not v:
                raise ValueError("choose at least one of BTC, ETH")
        elif k == "entry_hours_utc":
            v = bt.check_entry_hours(v)
        elif k in ("k_by_coin", "w_by_coin"):
            if not isinstance(v, dict):
                raise ValueError(f"{k} must be an object like {{\"XAUT\": 0.5}}")
            v = {c: float(x) for c, x in v.items() if c in bt.UNDERLYINGS and 0.25 <= float(x) <= 4.0}
        elif k == "em_source":
            if v not in ("straddle", "realized"):
                raise ValueError("em_source must be straddle or realized")
        elif k in ("max_credit_ratio", "max_pre_move", "max_risk_usd", "min_iv_rv", "max_iv_rv", "low_iv"):
            if v in (None, "", 0):
                v = None
            else:
                v = float(v)
                if v <= 0:
                    raise ValueError(f"{k} must be positive (or empty for off)")
        elif k == "strike_rule":
            if v not in ("em", "premium"):
                raise ValueError("strike_rule must be em or premium")
        elif k in ("enabled", "size_from_em_strikes", "double_after_losses"):
            v = bool(v)
        new[k] = v
    going_live = new["mode"] == "live" and new["enabled"] and not (cur["mode"] == "live" and cur["enabled"])
    if going_live:
        if (phrase or "").strip().upper() != LIVE_PHRASE:
            raise PermissionError(f"Live trading sells real options. Type '{LIVE_PHRASE}' to confirm.")
        if not cs.load_credentials():
            raise ValueError("No exchange API key saved - add it on the Exchange settings page first.")
    with db.begin() as conn:
        done = conn.execute(dp_settings.update().where(dp_settings.c.id == 1)
                            .values(settings=_stored(new), updated_at=db.now_utc())).rowcount
        if not done:
            conn.execute(dp_settings.insert().values(id=1, settings=_stored(new), updated_at=db.now_utc()))
    changed = {k: new[k] for k in new if new[k] != cur.get(k)}
    if changed:
        rm.log_decision("OPTIONS", "DAILY_PREMIUM_SETTINGS", f"Daily Premium settings changed: {changed}", changed,
                        strategy="daily_premium")
    return new


def reset_to_defaults():
    """Every setting back to the tested defaults - except On/Off and Paper/Live,
    which stay as they are (a reset must never start or stop real trading)."""
    cur = get_settings()
    new = {**SETTING_DEFAULTS, "enabled": cur["enabled"], "mode": cur["mode"],
           "capital_usd": cur.get("capital_usd"), "capital_since": cur.get("capital_since")}   # the capital record stays
    with db.begin() as conn:
        done = conn.execute(dp_settings.update().where(dp_settings.c.id == 1)
                            .values(settings=_stored(new), updated_at=db.now_utc())).rowcount
        if not done:
            conn.execute(dp_settings.insert().values(id=1, settings=_stored(new), updated_at=db.now_utc()))
    changed = {k: new[k] for k in new if new[k] != cur.get(k)}
    rm.log_decision("OPTIONS", "DAILY_PREMIUM_SETTINGS", f"Daily Premium settings reset to defaults: {changed or 'no change'}",
                    changed, strategy="daily_premium")
    return new


# ---------------------------------------------------------------- equity
def account_equity(mode):
    """(balance, source) of the account now. Paper: the paper balance with all the strategies' settled results;
    live: the USD available. The strategies' own capital: option_capital.capital."""
    cfg = rm.get_config()
    if mode == "paper":
        own = sum(x["pnl"] for x in rm.paper_strategy_results())
        return float(cfg["paper_starting_equity"]) + rm.total_paper_pnl() + own, "paper"
    w, why = live_wallet()
    return (None, why) if w is None else (w["available"], "live")


def live_wallet():
    """({available, total, environment} of the live account's USD, None) or (None, reason)."""
    creds = cs.load_credentials()
    if not creds:
        return None, "no API key"
    try:
        broker = DeltaBroker(creds["api_key"], creds["api_secret"], creds["environment"])
        for b in broker.get_balances():
            if b.get("asset_symbol") in ("USD", "USDT"):
                free = float(b.get("available_balance") or b.get("balance") or 0)
                return {"available": free, "total": float(b.get("balance") or free),
                        "environment": creds["environment"]}, None
        return None, "no USD balance"
    except Exception as e:
        return None, f"balance error: {e}"


def strategy_capital(s, mode, day=None):
    """The capital trades are sized from, as the backtest compounds it: capital_usd (set on
    capital_since) + the P&L of this strategy's trades that expired before `day` (the trade's expiry
    day, default today: the backtest sizes all of a day's trades from the balance at the start of that
    day). Real money: never more than the account's available balance. capital_usd not set: capital_pct
    of the starting account + its own results (option_capital). Returns (capital or None, info)."""
    today = day or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if not s.get("capital_usd"):
        return option_capital.capital(s["capital_pct"], mode, dp_trades, today, None)
    since = s.get("capital_since") or today
    with db.begin() as conn:
        pnl = conn.execute(select(func.coalesce(func.sum(dp_trades.c.pnl_usd), 0.0)).where(
            dp_trades.c.strategy.is_(None), dp_trades.c.mode == mode, dp_trades.c.pnl_usd.isnot(None),
            dp_trades.c.trade_day >= since, dp_trades.c.trade_day < today)).scalar()
    cap = float(s["capital_usd"]) + float(pnl or 0)
    info = {"source": "strategy", "start": float(s["capital_usd"]), "since": since, "pnl": round(float(pnl or 0), 2)}
    if mode == "live":
        eq, src = account_equity("live")
        info["equity"] = eq
        if eq is None:
            info["source"] = src
            return None, info
        if eq < cap:
            info["capped_by_balance"] = eq
            cap = eq
    return cap, info


# ---------------------------------------------------------------- planning
def _next_expiry(u, now=None):
    """The daily option to trade now: today's until it expires, then tomorrow's."""
    now = now or datetime.now(timezone.utc)
    exp = now.replace(hour=bt.expiry_hour(u), minute=0, second=0, microsecond=0)
    if now >= exp:
        exp += timedelta(days=1)
    for e in om.expiries(u):
        t = datetime.fromisoformat(e["expiry"].replace("Z", "+00:00"))
        if t == exp:
            return e["expiry"], t
    return None, exp


def _recent_closes(u, end, hours=bt.VOL_DAYS * 24):
    """The perp's 5-minute closes {candle start: close} of the `hours` before `end` (a candle start): finished
    candles only, as the backtest reads them (candles [entry - hours, entry))."""
    rows = bt._candles(bt.PERP[u], end - hours * 3600, end)
    return {t: c for t, c in rows.items() if end - hours * 3600 <= t < end}


def _quoted(legs):
    """Every leg can be traded now: a bid on what is sold, an offer on what is bought."""
    return all(q.get("bid" if a == "sell" else "ask") for _, q, a, _ in legs)


def double_now(u, s, mode, hour):
    """2x after 3 losses (loss_double, setting double_after_losses): True when the same-day strategy's trade on
    coin u at entry hour `hour` (UTC) takes 2x the contracts, from that slot's earlier trades in this mode."""
    if not s.get("double_after_losses") or hour is None:
        return False
    T = dp_trades
    with db.begin() as conn:
        rows = conn.execute(select(T.c.lots, T.c.status, T.c.pnl_usd, T.c.loss_double).where(
            T.c.underlying == u, T.c.mode == mode, T.c.strategy.is_(None), T.c.entry_hour == int(hour),
            T.c.lots >= 1, T.c.status.in_(SETTLED + ("open", "opening")))
            .order_by(T.c.opened_at.desc(), T.c.id.desc()).limit(20)).all()
    return ld.next_doubled(ld.live_history(rows[::-1], SETTLED))


def plan(u, s=None, mode=None, hour=None, double=False):
    """Today's condor at live prices (no orders). Returns a dict with
    `ok`, legs, credit, lots and the reasons when it can't trade. hour: the entry hour (UTC) of an entry - the
    price history then ends at that hour's start, as in the backtest; without it (a preview), at the last
    finished 5-minute candle. double (double_now): 2x the risk-based contracts before the caps (loss_double,
    lots_1x and double_note in the plan)."""
    s = s or get_settings()
    mode = mode or s["mode"]
    out = {"underlying": u, "ok": False, "problems": [], "mode": mode}
    expiry, exp_t = _next_expiry(u)
    out["expiry"] = expiry or exp_t.isoformat()
    if not expiry:
        out["problems"].append(f"No option expiring {exp_t:%d %b %H:%M} UTC is listed.")
        return out
    hours = (exp_t - datetime.now(timezone.utc)).total_seconds() / 3600
    out["hours_to_expiry"] = round(hours, 2)
    if hours < 0.75:
        out["problems"].append("Less than 45 minutes to expiry.")
        return out
    ch = om.chain(u, expiry)
    spot = ch.get("spot")
    out["spot"] = spot
    # strikes are picked from mark prices, as the backtest does (its option history is mark prices);
    # bid / ask are checked only on the legs actually traded (sell at the bid, buy at the ask)
    calls = {r["strike"]: r["call"] for r in ch["rows"] if r.get("call") and r["call"].get("mark")}
    puts = {r["strike"]: r["put"] for r in ch["rows"] if r.get("put") and r["put"].get("mark")}
    now_ts = int(time.time())
    end = now_ts // bt.BAR * bt.BAR   # the running candle's start: it has not closed yet
    if hour is not None:
        h0 = datetime.now(timezone.utc).replace(hour=int(hour), minute=0, second=0, microsecond=0)
        if h0.timestamp() <= now_ts:
            end = int(h0.timestamp())   # the entry hour's start, as the backtest's entry time
    th = int(s.get("trend_hours", 24))
    rows = _recent_closes(u, end, max(bt.VOL_DAYS * 24, th))
    sigma = bt.realized_sigma([rows[t] for t in sorted(rows) if t >= end - bt.VOL_DAYS * 86400])
    em_real = bt.expected_move(spot, sigma, hours) if sigma else None
    step = bt.STEP[u]
    atm = round(spot / step) * step   # as the backtest: the strike nearest the price, call and put both listed
    em_mkt = (calls[atm]["mark"] + puts[atm]["mark"]) / 0.8 if atm in calls and atm in puts else None
    em = em_mkt if s.get("em_source", "straddle") == "straddle" else em_real
    out.update(sigma=sigma, expected_move=em, em_market=em_mkt, em_realized=em_real)
    if not em:
        out["problems"].append("Can't measure the expected move (no at-the-money quotes / no price history).")
        return out
    if em_mkt and em_real:
        out["iv_rv"] = em_mkt / em_real
        if s.get("min_iv_rv") and out["iv_rv"] < float(s["min_iv_rv"]):
            out["problems"].append(f"Options are cheap vs the last {bt.VOL_DAYS} days' moves (priced move "
                                   f"{out['iv_rv']:.2f}x the recent move, needs {float(s['min_iv_rv']):g}x) - skipped.")
            return out
        if s.get("max_iv_rv") and out["iv_rv"] > float(s["max_iv_rv"]):
            out["problems"].append(f"Options are expensive vs the last {bt.VOL_DAYS} days' moves (priced move "
                                   f"{out['iv_rv']:.2f}x the recent move, max {float(s['max_iv_rv']):g}x) - skipped.")
            return out
    k_, w_ = bt.coin_kw(s, u)
    premium = s.get("strike_rule", "em") == "premium"
    # The K x EM spread must be listed (both sides), also under the premium rule, as the backtest:
    # a chain too short to reach it skips the day. Listed = has a mark price; the same search as the
    # backtest's (bt.first_listed_strike: the strikes Delta may list, at most 12 steps past the target).
    k = {"short_call": bt.first_listed_strike(u, spot + k_ * em, +1, lambda x: x in calls),
         "short_put": bt.first_listed_strike(u, spot - k_ * em, -1, lambda x: x in puts)}
    if k["short_call"] is not None and k["short_put"] is not None:
        k.update(long_call=bt.first_listed_strike(u, k["short_call"] + max(step, w_ * em), +1, lambda x: x in calls),
                 long_put=bt.first_listed_strike(u, k["short_put"] - max(step, w_ * em), -1, lambda x: x in puts))
    if None in (k.get("short_call"), k.get("short_put"), k.get("long_call"), k.get("long_put")):
        out["problems"].append("The option chain doesn't reach the needed strikes.")
        return out
    legs = [("long_put", puts[k["long_put"]], "buy", k["long_put"]), ("long_call", calls[k["long_call"]], "buy", k["long_call"]),
            ("short_put", puts[k["short_put"]], "sell", k["short_put"]), ("short_call", calls[k["short_call"]], "sell", k["short_call"])]
    widths = {"put": k["short_put"] - k["long_put"], "call": k["long_call"] - k["short_call"]}
    hist = [rows[t] for t in sorted(rows) if t >= end - th * 3600]   # the trend_hours before the entry
    if len(hist) < th * 6:
        out["problems"].append("Not enough price history for the trend.")
        return out
    avg = sum(hist) / len(hist)
    side = "put" if spot > avg else "call"
    out.update(trend="up" if side == "put" else "down", trend_average=avg, side=side)
    legs = [l for l in legs if l[0].endswith(side)]
    widths = {side: widths[side]}
    cv = bt.CONTRACT_VALUE[u]
    size_per_lot = None   # premium rule: contracts counted from the K x EM spread (same size as before)
    if premium and s.get("size_from_em_strikes", True):
        if not _quoted(legs):
            out["problems"].append("No bid / offer on the K x EM spread that sets the size.")
            return out
        em_credit = sum(q["bid"] if a == "sell" else -q["ask"] for _, q, a, _ in legs)
        em_fees = sum(bt.fee(spot, q["bid"] if a == "sell" else q["ask"], u) for _, q, a, _ in legs)
        size_per_lot = (max(widths.values()) - em_credit + em_fees) * cv
        out["em_strikes"] = {n: st for n, _, _, st in legs}
    if premium:
        p_ = float(s.get("short_premium") or 0.16)
        longs, shorts, widths = [], [], {}
        for side_ in [x for x in ("put", "call") if any(l[0].endswith(x) for l in legs)]:
            book, q_ = (calls, 1) if side_ == "call" else (puts, -1)
            # the backtest's search: from the K x EM short, the strikes Delta may list (bt.walk_marks), then the
            # out-of-the-money one priced nearest the target and the first listed wing beyond it
            marks = bt.walk_marks(u, k[f"short_{side_}"], q_, spot, p_ * em,
                                  lambda x: book[x]["mark"] if x in book else None)
            ks = bt.premium_short(spot, em, marks, q_, p_)
            if ks is None:
                out["problems"].append(f"No {side_} option priced near {p_:g} x the expected move "
                                       f"({p_ * em:.2f}).")
                return out
            kl = bt.first_listed_strike(u, ks + q_ * max(step, w_ * em), q_, lambda x: x in book)
            if kl is None:
                out["problems"].append(f"The option chain doesn't reach the {side_} wing strike.")
                return out
            longs.append((f"long_{side_}", book[kl], "buy", kl))
            shorts.append((f"short_{side_}", book[ks], "sell", ks))
            widths[side_] = abs(kl - ks)
        legs = longs + shorts   # longs first: a short is never held uncovered
    if not _quoted(legs):
        out["legs"] = [{"leg": n, "symbol": q["symbol"], "strike": st, "action": a, "bid": q.get("bid"), "ask": q.get("ask"),
                        "mark": q.get("mark")} for n, q, a, st in legs]
        out["problems"].append("No bid on the option to sell or no offer on the option to buy: "
                               + ", ".join(f"{a} {st:g}" for _, q, a, st in legs if not q.get("bid" if a == "sell" else "ask")) + ".")
        return out
    credit = sum(q["bid"] if a == "sell" else -q["ask"] for _, q, a, _ in legs)
    width = max(widths.values())
    fees = sum(bt.fee(spot, q["bid"] if a == "sell" else q["ask"], u) for _, q, a, _ in legs)
    out["legs"] = [{"leg": n, "symbol": q["symbol"], "strike": st, "action": a, "bid": q["bid"], "ask": q["ask"],
                    "mark": q.get("mark")} for n, q, a, st in legs]
    out.update(credit=credit, width=width, credit_ratio=credit / width if width else None,
               pre_move=None, fees_per_lot=fees * cv)
    if credit <= 0:
        out["problems"].append("No net credit at the current bid/ask.")
        return out
    if s.get("max_credit_ratio") and credit / width > float(s["max_credit_ratio"]):
        out["problems"].append("Credit too rich: the market expects a big move today - skipped.")
        return out
    capital, cinfo = strategy_capital(s, mode, exp_t.strftime("%Y-%m-%d"))
    out.update(equity=cinfo.get("equity"), equity_source=cinfo.get("source"), capital_info=cinfo)
    if capital is None:
        out["problems"].append(f"Capital unavailable ({cinfo.get('source')}).")
        return out
    per_lot = (width - credit) * cv + fees * cv
    sz = size_per_lot if size_per_lot and size_per_lot > 0 else per_lot
    lots_1x = int(capital * float(s["risk_pct"]) / 100 // sz) if sz > 0 else 0
    lots = lots_1x * (ld.FACTOR if double else 1)    # 2x after 3 losses: 2x before the caps
    cap = int(s["max_lots"])
    if s.get("max_risk_usd") and sz > 0:   # $ cap: the trade's max loss never above max_risk_usd
        cap = min(cap, int(float(s["max_risk_usd"]) // sz))
    out.update(capital=capital, max_loss_per_lot=per_lot, size_loss_per_lot=sz, lots_by_risk=lots, lots_cap=cap)
    lots, lots_1x = min(lots, cap), min(lots_1x, cap)
    out["atm_iv"] = bt.annual_iv(em_mkt, spot, hours)
    size = bt.iv_size(s, out["atm_iv"])
    if size <= 0:   # calm market, no trade: followed with 0 lots (holds the coin's slot, as in the backtest)
        out.update(lots=0, lots_full=lots, track_only=True, ok=True,
                   size_note=(f"Calm market (annual IV {out['atm_iv'] * 100:.0f}% <= {float(s['low_iv']) * 100:g}%): "
                              f"no trade - followed with 0 lots until it would take profit or expire."))
        return out
    if size < 1:   # calm market: most of the big losses came there
        out["lots_full"] = lots
        lots, lots_1x = int(lots * size), int(lots_1x * size)
        out["size_note"] = (f"Calm market (annual IV {out['atm_iv'] * 100:.0f}% <= {float(s['low_iv']) * 100:g}%): "
                            f"{size:g}x size, {lots} of {out['lots_full']} lots.")
    out["lots"] = lots
    if lots < 1:
        out["problems"].append(f"One lot risks {per_lot:.2f} USD - more than {s['risk_pct']}% of the strategy capital "
                               f"({capital:.2f} USD)" + (f" or the {float(s['max_risk_usd']):g} USD cap" if s.get("max_risk_usd") else "") + ".")
        return out
    if double:
        out.update(loss_double=True, lots_1x=lots_1x, double_note=ld.lots_note(lots, lots_1x))
    out.update(max_profit_usd=credit * cv * lots, max_loss_usd=per_lot * lots, ok=True)
    return out


# ---------------------------------------------------------------- orders
def _insert_trade(u, day, mode, status, p, note=None, hour=None):
    with db.begin() as conn:
        r = conn.execute(dp_trades.insert().values(
            underlying=u, trade_day=day, mode=mode, status=status, entry_hour=hour,
            expiry=datetime.fromisoformat(p["expiry"].replace("Z", "+00:00")) if p.get("expiry") else None,
            lots=p.get("lots"), spot=p.get("spot"), expected_move=p.get("expected_move"),
            legs=p.get("legs"), credit=p.get("credit"), max_loss_usd=p.get("max_loss_usd"),
            max_profit_usd=p.get("max_profit_usd"), capital_usd=p.get("capital"),
            note=" ".join(x for x in (note, p.get("double_note")) if x) or None, opened_at=db.now_utc(),
            plock=trail_rules.enabled("daily_premium"), loss_double=True if p.get("loss_double") else None))
        return r.inserted_primary_key[0]


def _update_trade(tid, **values):
    with db.begin() as conn:
        conn.execute(dp_trades.update().where(dp_trades.c.id == tid).values(**values))


def open_today(u, s=None, hour=None):
    s = s or get_settings()
    mode, day = s["mode"], datetime.now(timezone.utc).strftime("%Y-%m-%d")
    p = plan(u, s, mode, hour, double=double_now(u, s, mode, hour))
    if not p["ok"]:
        text = f"Daily Premium {u} {day}: no trade - " + "; ".join(p["problems"])
        _insert_trade(u, day, mode, "skipped", p, note="; ".join(p["problems"]), hour=hour)
        rm.log_decision(u, "DAILY_PREMIUM_SKIP", text, {"plan": _brief(p)}, strategy="daily_premium")
        return {"ok": False, "message": text, "plan": p}
    return _open_plan(u, s, p, day, hour)


def _open_plan(u, s, p, day, hour, note=None):
    """Open the plan p (ok) as the trade of trade_day `day`, entry hour `hour`: orders in the strategy's mode, longs
    first, every filled leg undone if one fails. note (Trade now) is kept with the trade."""
    mode = s["mode"]
    if p.get("track_only"):   # calm market: no orders, 0 lots, followed until take profit / expiry
        legs = [{**l, "contracts": 0, "price": l["bid"] if l["action"] == "sell" else l["ask"]} for l in p["legs"]]
        tid = _insert_trade(u, day, mode, "tracking", {**p, "legs": legs},
                            note=" ".join(x for x in (note, p["size_note"]) if x), hour=hour)
        text = f"Daily Premium {u} {day}: {p['size_note']}"
        rm.log_decision(u, "DAILY_PREMIUM_SKIP", text, {"trade_id": tid, "plan": _brief(p)}, strategy="daily_premium")
        return {"ok": False, "message": text, "trade_id": tid, "tracking": True}
    if mode == "live":   # an option another trade holds live would net into it: nothing is sent
        import live_options as lo
        why = lo.conflict(p["legs"], p["lots"])
        if not why:      # the sold options' leverage, so the liquidation guard doesn't close the trade after the fill
            try:
                levs = lo.set_leverage([{**l, "price": l["bid"] if l["action"] == "sell" else l["ask"]}
                                        for l in p["legs"]], p["lots"])
                p = {**p, "legs": [{**l, "leverage": levs[l["symbol"]]} if l["symbol"] in levs else l
                                   for l in p["legs"]]}
            except lo.LiveSkip as e:
                why = str(e)
        if why:
            text = f"Daily Premium {u} {day}: no trade - {why}"
            # a Trade now that was skipped does not take the entry's place: its scheduled time still trades
            tid = _insert_trade(u, day, mode, "skipped", p, note=" ".join(x for x in (note, why) if x),
                                hour=None if note else hour)
            rm.log_decision(u, "DAILY_PREMIUM_SKIP", text, {"trade_id": tid, "plan": _brief(p)}, strategy="daily_premium")
            return {"ok": False, "message": text, "trade_id": tid}
    tid = _insert_trade(u, day, mode, "opening", p, hour=hour, note=note)
    filled, failure = [], None
    for leg in p["legs"]:   # longs first: a short is never held uncovered
        try:
            r = ot.place_order(leg["symbol"], leg["action"], p["lots"], source=SOURCE, mode=mode,
                               note=f"Daily Premium {u} {leg['leg']}", skip_confirmation=True, slippage_pct=10)
        except ot.OptionsError as e:
            failure = f"{leg['leg']} {leg['symbol']}: {e}"
            break
        f = r.get("fill")
        got = int((f or {}).get("contracts") or 0)
        if got:
            filled.append({**leg, "contracts": got, "price": f.get("price"),
                           "position_id": (r.get("position") or {}).get("id")})
        if got < p["lots"]:
            failure = f"{leg['leg']} {leg['symbol']}: {got} of {p['lots']} filled"
            break
    if failure is None:
        credit = sum(l["price"] if l["action"] == "sell" else -l["price"] for l in filled)
        cv = bt.CONTRACT_VALUE[u]
        _update_trade(tid, status="open", legs=filled, credit=credit, max_profit_usd=credit * cv * p["lots"],
                      max_loss_usd=(p["width"] - credit) * cv * p["lots"])
        legs_txt = ", ".join(f"{l['action']} {l['strike']:g}{'P' if 'put' in l['leg'] else 'C'}" for l in p["legs"])
        text = (f"{mode.upper()} Daily Premium {u} x{p['lots']} ({p.get('side')} spread): {legs_txt} "
                f"(expires {p['expiry']}) - credit {credit * cv * p['lots']:.2f} USD, "
                f"max loss {(p['width'] - credit) * cv * p['lots']:.2f} USD"
                + (f" - {p['size_note']}" if p.get("size_note") else ""))
        rm.log_decision(u, "DAILY_PREMIUM_OPENED", text, {"trade_id": tid, "plan": _brief(p)}, strategy="daily_premium")
        app_logger.log_info("daily_premium", text)
        return {"ok": True, "message": text, "trade_id": tid}
    undone, errs = _close_legs(list(reversed(filled)), mode, why="undo")
    text = (f"Daily Premium {u} not opened - {failure}. Undid {len(undone)} leg(s)."
            + (f" COULD NOT UNDO: {'; '.join(errs)} - close these on the Options page." if errs else ""))
    # a Trade now (note) that failed does not take the entry's place: its scheduled time still trades
    _update_trade(tid, status="failed", legs=filled, note=" ".join(x for x in (note, text) if x),
                  closed_at=db.now_utc(), **({"entry_hour": None} if note else {}))
    rm.log_decision(u, "DAILY_PREMIUM_FAILED", text, {"trade_id": tid}, strategy="daily_premium")
    (app_logger.log_error if errs else app_logger.log_warning)("daily_premium", text)
    return {"ok": False, "message": text, "trade_id": tid}


def _close_legs(legs, mode, why):
    done, errs = [], []
    for leg in legs:
        back = "sell" if leg["action"] == "buy" else "buy"
        n = int(leg.get("contracts") or 0)
        if n <= 0:
            continue
        try:
            r = ot.place_order(leg["symbol"], back, n, source=SOURCE, mode=mode, skip_confirmation=True,
                               note=f"Daily Premium {why} {leg['leg']}", slippage_pct=20)
            if (r.get("fill") or {}).get("contracts"):
                done.append(leg["symbol"])
            else:
                errs.append(f"{leg['symbol']}: {r.get('message')}")
        except ot.OptionsError as e:
            errs.append(f"{leg['symbol']}: {e}")
    return done, errs


def _brief(p):
    keys = ("underlying", "expiry", "spot", "expected_move", "credit", "width", "lots", "capital",
            "max_profit_usd", "max_loss_usd", "problems")
    return {k: p.get(k) for k in keys}


def _leg_positions(t):
    ids = [l.get("position_id") for l in (t.legs or []) if l.get("position_id")]
    if not ids:
        return []
    with db.begin() as conn:
        return conn.execute(select(option_positions).where(option_positions.c.id.in_(ids))).all()


def close_trade(tid, why="manual"):
    with db.begin() as conn:
        t = conn.execute(select(dp_trades).where(dp_trades.c.id == tid)).first()
    if t is None:
        raise LookupError(f"Daily Premium trade #{tid} not found")
    if t.status != "open" and not (t.strategy == "trend2130" and t.status == "stop_hedge"):
        raise ValueError(f"Trade #{tid} is {t.status}")
    if t.strategy == "overnight":
        import daily_premium_overnight as ov
        return ov.close_trade(t, why)
    if t.strategy == "trend2130":
        import daily_premium_trend21 as t21
        return t21.close_trade(t, why)
    if t.expiry and (t.expiry if t.expiry.tzinfo else t.expiry.replace(tzinfo=timezone.utc)) <= datetime.now(timezone.utc):
        raise ValueError("The option has expired; the trade settles by itself at Delta's settlement price within a few minutes.")
    pos = {p.id: p for p in _leg_positions(t)}
    legs = []
    # shorts first (buy back), then longs
    for l in sorted(t.legs or [], key=lambda l: 0 if l["action"] == "sell" else 1):
        p = pos.get(l.get("position_id"))
        if p is not None and p.status == "open" and p.contracts > 0:
            legs.append({**l, "contracts": p.contracts})
    done, errs = _close_legs(legs, t.mode, why)
    text = f"Daily Premium {t.underlying} #{tid} {why}: closed {len(done)} leg(s)" + (f"; errors: {'; '.join(errs)}" if errs else "")
    rm.log_decision(t.underlying, "DAILY_PREMIUM_CLOSE", text, {"trade_id": tid, "why": why}, strategy="daily_premium")
    _finish_if_done(tid, "take_profit" if why in ("take profit", "profit lock") else "closed")
    return {"ok": not errs, "message": text}


def _finish_if_done(tid, status_if_closed="closed"):
    with db.begin() as conn:
        t = conn.execute(select(dp_trades).where(dp_trades.c.id == tid)).first()
    if t is None or t.status != "open":
        return
    ps = _leg_positions(t)
    if not ps or any(p.status == "open" and p.contracts > 0 for p in ps):
        return
    pnl = sum((p.realized_pnl or 0) - (p.fees or 0) for p in ps)
    fees = sum(p.fees or 0 for p in ps)
    status = "expired" if all(p.status == "expired" for p in ps) else status_if_closed
    _update_trade(tid, status=status, pnl_usd=pnl, fees_usd=fees, closed_at=db.now_utc())
    rm.log_decision(t.underlying, "DAILY_PREMIUM_DONE", f"Daily Premium {t.underlying} #{tid} {status}: P&L {pnl:.2f} USD",
                    {"trade_id": tid, "pnl": pnl}, strategy="daily_premium")


def _cost_to_close(t):
    q = om.tickers(t.underlying)
    cost = 0.0
    for l in t.legs or []:
        x = q.get(l["symbol"]) or {}
        if l["action"] == "sell":
            if not x.get("ask"):
                return None
            cost += x["ask"]
        else:
            cost -= x.get("bid") or 0.0
    return cost


# ---------------------------------------------------------------- profit lock (optional, trail_rules.py)
_plock_bar = {}     # trade id -> the 5-minute candle the lock last checked


def _profit_lock(t, cost):
    """The optional profit lock of a same-day trade (t.plock, taken at the entry), checked once per 5-minute
    candle, after the take-profit, as the backtest (daily_premium_bt.simulate_day) checks it at each candle close:
    profit = credit - the cost to close now. Keeps the best share in plock_best. Returns the note when the trade
    must close now, else None."""
    if not getattr(t, "plock", None) or cost is None or not t.credit:
        return None
    bar = int(time.time()) // trail_rules.BAR_SEC
    if _plock_bar.get(t.id) == bar:
        return None
    _plock_bar[t.id] = bar
    best, close = trail_rules.lock_check(t.credit - cost, t.credit, t.plock_best)
    if best != t.plock_best:
        _update_trade(t.id, plock_best=best)
    return trail_rules.lock_text(best, (t.credit - cost) / t.credit) if close else None


# ---------------------------------------------------------------- losing-streak pause
_pause = {"key": None, "state": None, "running": False, "error_at": 0.0}


def _pause_key(s, day):
    keep = {k: s.get(k) for k in bt.DEFAULTS if k not in ("pause_below_avg_days", "double_after_losses")}   # size only
    return (day + json.dumps(keep, sort_keys=True, default=str) + str(s.get("pause_below_avg_days"))
            + str(bt.liq_close_at())    # the backtest's paper liquidation estimate
            + str(trail_rules.enabled("daily_premium")))   # and the optional profit lock


def _compute_pause(s, day, key):
    try:
        n = int(s["pause_below_avg_days"])
        d = datetime.strptime(day, "%Y-%m-%d")
        frm = (d - timedelta(days=PAUSE_LOOKBACK_DAYS)).strftime("%Y-%m-%d")
        to = (d - timedelta(days=1)).strftime("%Y-%m-%d")
        # every trade counts, also the ones skipped for the weekday or followed with 0 lots in a calm
        # market (as in the backtest); the pause reads each trade's R, not its size
        rep = bt.run_backtest(frm, to, {k: s[k] for k in bt.DEFAULTS if k in s}
                              | {"pause_below_avg_days": None, "skip_weekdays": None, "low_iv_size": None})
        paused, gap = bt.pause_check(rep["trades"], n, day)
        if gap is None:
            msg = f"Not enough settled days yet for the {n}-day pause - trading."
        elif paused:
            msg = (f"Paused (losing streak): the strategy's running result is {-gap:.2f} R below its {n}-day average "
                   f"(R = one trade's max loss). Skipped trades are still tracked; trading resumes once they recover.")
        else:
            msg = f"Not paused: the strategy's running result is {gap:.2f} R above its {n}-day average."
        _pause["state"] = {"day": day, "paused": bool(paused), "gap_r": None if gap is None else round(gap, 3),
                           "days": n, "trades": len(rep["trades"]), "message": msg,
                           "worked_out_at": datetime.now(timezone.utc).isoformat(), "key": key}
        rm.log_decision("OPTIONS", "DAILY_PREMIUM_PAUSE", f"Daily Premium {day}: {msg}",
                        {"gap_r": gap, "days": n}, strategy="daily_premium")
    except Exception as e:
        _pause["error_at"] = time.time()
        _pause["state"] = {"day": day, "paused": False, "error": str(e), "key": key,
                           "message": f"Could not work out the losing-streak pause ({e}) - trading as normal, retrying."}
        app_logger.log_error("daily_premium", f"Daily Premium pause check failed: {e}", {"traceback": traceback.format_exc()})
    finally:
        _pause["running"] = False


def pause_now(s, start=True):
    """Today's losing-streak pause: None = rule off, {"computing": True} = being worked out,
    else {"paused": bool, "message": ...}. start=False only reads."""
    if not s.get("pause_below_avg_days"):
        return None
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    key = _pause_key(s, day)
    st = _pause["state"]
    fresh = st is not None and st.get("key") == key and not (st.get("error") and time.time() - _pause["error_at"] > 600)
    if fresh:
        return {k: v for k, v in st.items() if k != "key"}
    if start and not _pause["running"]:
        _pause["running"] = True
        threading.Thread(target=_compute_pause, args=(dict(s), day, key), daemon=True, name="dp-pause").start()
    return {"computing": True, "day": day, "message": "Working out today's losing-streak pause..."}


# ---------------------------------------------------------------- loop
def monitor_pass(prices_for=None):
    if time.time() - _last["at"] < CHECK_SECONDS or not _lock.acquire(blocking=False):
        return
    try:
        _last["at"] = time.time()
        _pass()
        _last.update(error=None, checked_at=datetime.now(timezone.utc).isoformat())
    except Exception as e:
        _last["error"] = str(e)
        app_logger.log_error("daily_premium", f"Daily Premium pass failed: {e}", {"traceback": traceback.format_exc()})
    finally:
        _lock.release()


def _overnight_pass():
    """The overnight ETH trade (paper or live, its own setting); an error there must not stop this strategy."""
    try:
        import daily_premium_overnight as ov
        ov.run_pass()
    except Exception as e:
        app_logger.log_error("daily_premium", f"Overnight ETH trade pass failed: {e}", {"traceback": traceback.format_exc()})


def _trend21_pass():
    """The 21:30 IST trend spreads (paper or live, their own setting); an error there must not stop this strategy."""
    try:
        import daily_premium_trend21 as t21
        t21.run_pass()
    except Exception as e:
        app_logger.log_error("daily_premium", f"21:30 trend spread pass failed: {e}", {"traceback": traceback.format_exc()})


def _pass():
    _overnight_pass()
    _trend21_pass()
    with db.begin() as conn:
        open_rows = conn.execute(select(dp_trades).where(dp_trades.c.status == "open", dp_trades.c.strategy.is_(None))).all()
    s = get_settings()
    for t in open_rows:
        _finish_if_done(t.id)
    with db.begin() as conn:
        open_rows = conn.execute(select(dp_trades).where(dp_trades.c.status == "open", dp_trades.c.strategy.is_(None))).all()
    for t in open_rows:
        if t.expiry and t.expiry <= datetime.now(timezone.utc) + timedelta(minutes=2):
            continue  # settles at expiry
        cost = _cost_to_close(t)
        tp = float(s.get("tp") or 0)
        if tp and cost is not None and t.credit and cost <= (1 - tp) * t.credit:
            close_trade(t.id, "take profit")
            continue
        locked = _profit_lock(t, cost)
        if locked:
            _update_trade(t.id, note=f"{t.note or ''} {locked}.".strip())
            close_trade(t.id, "profit lock")
    _follow_tracking(s)
    _entry_now_pass(s)
    if not s["enabled"]:
        return
    pause = pause_now(s)
    now = datetime.now(timezone.utc)
    day = now.strftime("%Y-%m-%d")
    for h in _hours(s):
        start = now.replace(hour=h, minute=0, second=0, microsecond=0)
        if not start <= now < start + timedelta(minutes=ENTRY_WINDOW_MIN):
            continue
        for u in s["underlyings"]:
            with db.begin() as conn:
                seen = conn.execute(select(dp_trades.c.id).where(
                    dp_trades.c.underlying == u, dp_trades.c.trade_day == day, dp_trades.c.mode == s["mode"],
                    dp_trades.c.entry_hour == h, dp_trades.c.strategy.is_(None))).first()
                busy = conn.execute(select(dp_trades.c.id).where(
                    dp_trades.c.underlying == u, dp_trades.c.mode == s["mode"], dp_trades.c.strategy.is_(None),
                    dp_trades.c.status.in_(("open", "opening", "tracking")))).first()
            if seen is not None:
                continue
            if now.weekday() in {int(x) for x in (s.get("skip_weekdays") or [])}:
                msg = f"No trades on {bt.WEEKDAYS[now.weekday()]} (UTC)."
                _insert_trade(u, day, s["mode"], "skipped", {}, note=msg, hour=h)
                rm.log_decision(u, "DAILY_PREMIUM_SKIP", f"Daily Premium {u} {day}: {msg}", {}, strategy="daily_premium")
                continue
            limit = int(s.get("max_trades_per_day") or 0)
            if limit:
                with db.begin() as conn:
                    opened = conn.execute(select(dp_trades.c.id).where(
                        dp_trades.c.trade_day == day, dp_trades.c.mode == s["mode"], dp_trades.c.strategy.is_(None),
                        dp_trades.c.status.in_(("open", "opening", "take_profit", "expired", "closed", "tracking", "tracked")))).all()
                if len(opened) >= limit:
                    _insert_trade(u, day, s["mode"], "skipped", {}, note=f"{limit} trades already today.", hour=h)
                    continue
            if busy is not None:   # one trade per coin at a time
                _insert_trade(u, day, s["mode"], "skipped", {}, note="Earlier trade on this coin is still open.", hour=h)
                continue
            if pause and pause.get("computing"):
                continue   # decided on a later pass, once today's pause is known
            if pause and pause.get("paused"):
                _insert_trade(u, day, s["mode"], "skipped", {}, note=pause["message"], hour=h)
                rm.log_decision(u, "DAILY_PREMIUM_SKIP", f"Daily Premium {u} {day}: no trade - {pause['message']}",
                                {}, strategy="daily_premium")
                continue
            open_today(u, s, h)


def _entry_now_pass(s):
    """Next trades -> Trade now requests of this strategy; an error there must not stop the scheduled entries."""
    try:
        import entry_now as en
        en.process({"dp": lambda r, now, age: _entry_now(r, s, now, age)})
    except Exception as e:
        app_logger.log_error("daily_premium", f"Trade now pass failed: {e}", {"traceback": traceback.format_exc()})


def _entry_now(r, s, now, age):
    """Next trades -> Trade now (entry_now.py): this coin's next entry (r.entry) taken now, at the prices of now (the
    preview's), with the entry's checks. Recorded as that entry (its trade day and hour), so it is not taken again
    at its time - unless the option sold now is not that entry's (today's, before 12:00 UTC, while the next entry
    is tomorrow's): then it is an extra trade of today and the next entry still runs. (status, message, trade ids)."""
    import entry_now as en
    u, slot = r.underlying, en._utc(r.entry)
    if not s["enabled"]:
        return "skipped", "Daily premium is off: nothing was opened.", None
    mode = s["mode"]
    if r.mode != mode:
        return "skipped", (f"Daily premium is in {mode} mode now, not {r.mode} as confirmed: nothing was opened. "
                           f"Press Trade now again."), None
    if u not in s["underlyings"]:
        return "skipped", f"Daily premium no longer trades {u}: nothing was opened.", None
    if now >= slot + timedelta(minutes=ENTRY_WINDOW_MIN):
        return "skipped", f"The {slot:%d %b %H:%M} UTC entry is over: nothing was opened.", None
    if now >= slot:
        return "skipped", f"The {slot:%H:%M} UTC entry's window is open: the strategy takes it as scheduled.", None
    if slot.hour not in _hours(s):
        return "skipped", f"{slot:%H:%M} UTC is no longer an entry hour: nothing was opened.", None

    def option_of(t):          # the option an entry at t sells (as Next trades shows it)
        e = t.replace(hour=bt.expiry_hour(u), minute=0, second=0, microsecond=0)
        return e if t < e else e + timedelta(days=1)
    exp_slot, exp_now = option_of(slot), option_of(now)
    replaces = exp_now == exp_slot
    at = slot if replaces else now
    day, hour = at.strftime("%Y-%m-%d"), at.hour
    with db.begin() as conn:
        seen = conn.execute(select(dp_trades.c.id).where(
            dp_trades.c.underlying == u, dp_trades.c.trade_day == slot.strftime("%Y-%m-%d"), dp_trades.c.mode == mode,
            dp_trades.c.entry_hour == slot.hour, dp_trades.c.strategy.is_(None))).first()
        busy = conn.execute(select(dp_trades.c.id).where(
            dp_trades.c.underlying == u, dp_trades.c.mode == mode, dp_trades.c.strategy.is_(None),
            dp_trades.c.status.in_(("open", "opening", "tracking")))).first()
        opened = conn.execute(select(func.count()).select_from(dp_trades).where(
            dp_trades.c.trade_day == day, dp_trades.c.mode == mode, dp_trades.c.strategy.is_(None),
            dp_trades.c.status.in_(("open", "opening", "take_profit", "expired", "closed", "tracking",
                                    "tracked")))).scalar() or 0
    if replaces and seen is not None:
        return "skipped", f"The {slot:%d %b %H:%M} UTC entry was already taken (#{seen.id}): nothing was opened.", None
    if at.weekday() in {int(x) for x in (s.get("skip_weekdays") or [])}:
        return "skipped", f"No trades on {bt.WEEKDAYS[at.weekday()]} (UTC): nothing was opened.", None
    limit = int(s.get("max_trades_per_day") or 0)
    if limit and opened >= limit:
        return "skipped", f"{limit} trades already on {day}: nothing was opened.", None
    if busy is not None:
        return "skipped", f"The earlier trade on {u} (#{busy.id}) is still open (one trade per coin at a time).", None
    pause = pause_now(s)
    if pause and pause.get("computing"):
        raise en.Retry("today's losing-streak pause is still being worked out.")
    if pause and pause.get("paused"):
        return "skipped", f"Not opened - {pause['message']}", None
    try:
        # No hour, as the preview behind "Would trade now": priced on the latest prices.
        # The hour form ends the history at today's hh:00, wrong for an entry not reached yet.
        p = plan(u, s, mode, double=double_now(u, s, mode, hour))
    except Exception as e:     # network, a price not out: tried again on the next pass
        raise en.Retry(f"no usable prices ({e}).")
    if not p["ok"]:
        return "skipped", "Not opened - " + "; ".join(p["problems"]), None
    got = datetime.fromisoformat(str(p["expiry"]).replace("Z", "+00:00"))
    if got != exp_now:
        return "skipped", f"The option priced now expires {got:%d %b %H:%M} UTC, not {exp_now:%d %b %H:%M}: " \
                          f"nothing was opened.", None
    who = f"by {r.requested_by}, " if r.requested_by else ""
    note = (f"Trade now ({who}{now:%d %b %H:%M} UTC): the {slot:%d %b %H:%M} UTC entry taken early." if replaces
            else f"Trade now ({who}{now:%d %b %H:%M} UTC): an extra trade on the {exp_now:%d %b} option; the "
                 f"{slot:%d %b %H:%M} UTC entry (the {exp_slot:%d %b} option) still runs.")
    res = _open_plan(u, s, p, day, hour, note=note)
    ids = [res["trade_id"]] if res.get("trade_id") else None
    if res.get("ok"):
        return "done", f"{note} {res['message']}", ids
    if res.get("tracking"):
        return "done", f"{note} {res['message']} (calm market: kept with 0 lots, as the entry would be).", ids
    return "failed", res["message"], ids


def _follow_tracking(s):
    """Calm-market trades kept with 0 lots: end them when they would take profit or at expiry."""
    with db.begin() as conn:
        rows = conn.execute(select(dp_trades).where(dp_trades.c.status == "tracking", dp_trades.c.strategy.is_(None))).all()
    tp = float(s.get("tp") or 0)
    for t in rows:
        why = None
        if t.expiry and t.expiry <= datetime.now(timezone.utc):
            why = "expired"
        else:
            cost = _cost_to_close(t)
            if tp and cost is not None and t.credit and cost <= (1 - tp) * t.credit:
                why = "would have taken profit"
            elif _profit_lock(t, cost):
                why = "would have locked profit (profit lock)"
        if why:
            end_tracking(t, why)


def end_tracking(t, why):
    """End a calm-market trade kept with 0 lots: booked as tracked, P&L 0, the reason added to its note. Also used
    by the default stop-loss (trade_controls). False when it was no longer tracking."""
    with db.begin() as conn:
        n = conn.execute(dp_trades.update().where(dp_trades.c.id == t.id, dp_trades.c.status == "tracking").values(
            status="tracked", pnl_usd=0.0, closed_at=db.now_utc(), note=f"{t.note or ''} Ended: {why}.".strip())).rowcount
    return bool(n)


def _hours(s):
    return sorted({int(h) for h in (s.get("entry_hours_utc") or [s.get("entry_hour_utc", 6)])})


def recover_interrupted():
    with db.begin() as conn:
        conn.execute(dp_trades.update().where(dp_trades.c.status == "opening").values(
            status="failed", note="Interrupted by a restart while opening - check option positions",
            closed_at=db.now_utc()))


# ---------------------------------------------------------------- views
def _trade_view(r):
    d = dict(r._mapping)
    for k in ("expiry", "opened_at", "closed_at", "margin_at"):
        d[k] = db.iso(d.get(k))
    return d


def trades(limit=200):
    with db.begin() as conn:
        rows = conn.execute(select(dp_trades).order_by(dp_trades.c.id.desc()).limit(limit)).all()
    return [_trade_view(r) for r in rows]


def status():
    import daily_premium_overnight as ov
    import daily_premium_trend21 as t21
    s = get_settings()
    now = datetime.now(timezone.utc)
    cands = []
    for h in _hours(s):
        t = now.replace(hour=h, minute=0, second=0, microsecond=0)
        cands.append(t if t + timedelta(minutes=ENTRY_WINDOW_MIN) > now else t + timedelta(days=1))
    nxt = min(cands)
    with db.begin() as conn:
        done = conn.execute(select(dp_trades).where(dp_trades.c.status.in_(("take_profit", "expired", "closed")),
                                                    dp_trades.c.mode == s["mode"], dp_trades.c.strategy.is_(None))).all()
    pnls = [r.pnl_usd or 0 for r in done]
    try:
        cap, cinfo = strategy_capital(s, s["mode"])
    except Exception as e:
        cap, cinfo = None, {"source": f"error: {e}"}
    return {"settings": s, "defaults": SETTING_DEFAULTS, "capital": {"usd": None if cap is None else round(cap, 2), **cinfo}, "next_entry": nxt.isoformat(), "last_check": _last.get("checked_at"),
            "last_error": _last.get("error"), "account_mode": rm.get_mode(), "pause": pause_now(s, start=False), "overnight": ov.info(), "trend2130": t21.info(),
            "stats": {"trades": len(pnls), "wins": sum(1 for x in pnls if x > 0),
                      "win_rate": round(100 * sum(1 for x in pnls if x > 0) / len(pnls), 1) if pnls else None,
                      "pnl": round(sum(pnls), 2)}}
