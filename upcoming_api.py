"""The next scheduled entries of the options strategies (Open trades -> Next trades).

GET  /trading/upcoming-trades?n=5             (any signed-in user)
POST /trading/upcoming-trades/trade-now       (admins) Trade now: take a strategy's next entry early on one coin;
                                              the strategy's next pass opens it after the entry's checks (entry_now.py)
GET  /trading/upcoming-trades/trade-now/{id}  that request and its outcome

For each strategy, its next `n` entry times as the live loops will take them, with the option each entry sells and
what is already known about it:
  * dp    Daily premium, same-day spreads (daily_premium.run_pass): every saved entry hour (UTC, hh:00, 30-minute
          window) on each coin; today's option until its expiry (12:00 UTC), then the next day's.
  * ic    Iron condor section with structure "ic" (iron_condor_paper.SECTION): one entry a day at entry_hour_utc
          + 5 minutes; the option of that day, or the next day's from the expiry hour on.
  * fly   the same section with structure "fly" (Iron butterfly). The section trades ONE structure: the other one
          is listed with traded=false and no entries.
  * gc    Gold condor section (XAUT, expiry 16:00 UTC), same rules as the Iron condor section.
  * overnight  Daily premium Overnight ETH call spread (daily_premium_overnight, paper or live): 17:00, 17:30, 18:30 and
          20:30 UTC (30-minute windows) on the option that expires the next day at 12:00 UTC.
  * trend2130  Daily premium Trend 21:30 spreads (daily_premium_trend21, paper or live): BTC and ETH at 16:00 UTC
          (21:30 IST, 30-minute window) on the option that expires the next day at 12:00 UTC.
          Both run on their own switch: the same-day strategy's on/off, no-trade weekdays and losing-streak pause
          don't apply to them, so no skip is certain before their entry (the cheap-evening check, the trend side
          and the prices are known only then).
  * ts    Twin spreads (twin_spreads, paper or live, its own section): BTC and ETH at 10:00 UTC (15:30 IST, 30-minute
          window), two spreads per coin (trend + counter) on the option that expires the same day at 12:00 UTC.
          A coin lists both spreads already taken in the window under "trades" (rule, status, id, note) and the
          first of them under "trade". Its own switch and spread switches only: no pause or weekday skip applies.
  * ls    Ladder spreads (ladder_spreads, paper only, its own section): BTC and ETH at 10:00 UTC as Twin spreads, and a
          BTC call and put spread at 10:00, 10:15, 10:30, 10:45 and 11:00 UTC (15:30-16:30 IST, 12-minute windows); same
          "trades" list as Twin spreads.
Per entry: entry (start of its window), window_end, expiry, coins, and per coin a known outcome: a trade already
taken in this window (status, id, note) or a skip that is certain now (a no-trade weekday, the losing-streak pause
of that day). Whether the trade passes its market filters is known only at the entry: the frontend prices the next
one with the strategies' preview routes. Each coin of the next entry also carries "trade_now": its newest Trade now
request, when there is one.
"""
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import func, select

import auth
import daily_premium as dp
import entry_now as en
import daily_premium_bt as dbt
import daily_premium_overnight as ov
import daily_premium_trend21 as t21
import db
import gold_condor_paper as gcp
import iron_condor_paper as icp
import ladder_spreads as ls
import ladder_spreads_bt as lsbt
import twin_spreads as ts
import twin_spreads_bt as tsbt
from db import dp_trades, ls_trades, ts_trades

router = APIRouter(prefix="/trading", tags=["trading automation"])

STRUCT = {"ic": "Iron condor", "fly": "Iron butterfly"}


def _iso(t):
    return t.astimezone(timezone.utc).isoformat() if t else None


def dp_entries(n, now=None):
    """The next n Daily premium entry windows (same-day strategy)."""
    s = dp.get_settings()
    now = now or datetime.now(timezone.utc)
    hours = dp._hours(s)
    skip_days = {int(x) for x in (s.get("skip_weekdays") or [])}
    win = timedelta(minutes=dp.ENTRY_WINDOW_MIN)
    times = []
    day0 = now.replace(hour=0, minute=0, second=0, microsecond=0)
    for d in range(0, 8):
        for h in hours:
            t = day0 + timedelta(days=d, hours=h)
            if t + win > now:
                times.append(t)
        if len(times) >= n:
            break
    times = times[:n]
    days = sorted({t.strftime("%Y-%m-%d") for t in times})
    taken = {}
    if days:
        with db.begin() as conn:
            for r in conn.execute(select(dp_trades).where(
                    dp_trades.c.trade_day.in_(days), dp_trades.c.mode == s["mode"], dp_trades.c.strategy.is_(None))).all():
                taken[(r.trade_day, r.entry_hour, r.underlying)] = {"id": r.id, "status": r.status, "note": r.note}
    try:
        pause = dp.pause_now(s, start=False)
    except Exception:
        pause = None
    today = now.strftime("%Y-%m-%d")
    out = []
    for t in times:
        day = t.strftime("%Y-%m-%d")
        coins = {}
        for u in s["underlyings"]:
            exp = t.replace(hour=dbt.expiry_hour(u))
            if t >= exp:
                exp += timedelta(days=1)
            c = {"expiry": _iso(exp)}
            got = taken.get((day, t.hour, u))
            if got:
                c["trade"] = got
            elif t.weekday() in skip_days:
                c["skip"] = f"No trades on {dbt.WEEKDAYS[t.weekday()]} (UTC)."
            elif day == today and pause and pause.get("paused"):
                c["skip"] = pause.get("message")
            coins[u] = c
        out.append({"entry": _iso(t), "window_end": _iso(t + win), "entry_hour_utc": t.hour, "coins": coins})
    return {"key": "dp", "name": "Daily premium", "traded": True, "enabled": bool(s.get("enabled")),
            "mode": s["mode"], "structure": "spread", "coins": list(s["underlyings"]),
            "window_min": dp.ENTRY_WINDOW_MIN, "entries": out,
            "pause": pause.get("message") if pause and (pause.get("paused") or pause.get("computing")) else None}


def _dp_variant_taken(strategy, days):
    """The trades of a paper Daily premium variant (overnight, trend2130) on those expiry days (trade_day),
    {(trade_day, entry_hour, entry_minute, underlying): {id, status, note}}."""
    if not days:
        return {}
    with db.begin() as conn:
        rows = conn.execute(select(dp_trades.c.id, dp_trades.c.trade_day, dp_trades.c.entry_hour,
                                   func.coalesce(dp_trades.c.entry_minute, 0).label("entry_minute"),
                                   dp_trades.c.underlying, dp_trades.c.status, dp_trades.c.note).where(
            dp_trades.c.strategy == strategy, dp_trades.c.trade_day.in_(days))).all()
    return {(r.trade_day, r.entry_hour, int(r.entry_minute or 0), r.underlying):
            {"id": r.id, "status": r.status, "note": r.note} for r in rows}


def _variant_entries(times, win, coins, expiry_hour, strategy):
    """Entries of a paper DP variant: each sells the option of the next day at expiry_hour UTC (its trade_day)."""
    exps = [(t + timedelta(days=1)).replace(hour=expiry_hour, minute=0) for t in times]
    taken = _dp_variant_taken(strategy, sorted({e.strftime("%Y-%m-%d") for e in exps}))
    out = []
    for t, exp in zip(times, exps):
        day = exp.strftime("%Y-%m-%d")
        coins_out = {}
        for u in coins:
            c = {"expiry": _iso(exp)}
            got = taken.get((day, t.hour, t.minute, u))
            if got:
                c["trade"] = got
            coins_out[u] = c
        out.append({"entry": _iso(t), "window_end": _iso(t + win), "entry_hour_utc": t.hour,
                    "entry_minute_utc": t.minute, "coins": coins_out})
    return out


def _mode_note(s):
    return "Live: real Delta orders. " if s.get("mode") == "live" else "Paper. "


def overnight_entries(n, now=None):
    """The next n entries of the Daily premium Overnight ETH call spread (four a night, paper or live)."""
    s = ov.get_settings()
    now = now or datetime.now(timezone.utc)
    win = timedelta(minutes=ov.WINDOW_MIN)
    day0 = now.replace(hour=0, minute=0, second=0, microsecond=0)
    times = [t for d in range(n // len(ov.ENTRIES) + 2) for t in ov._entry_times(day0 + timedelta(days=d))
             if t + win > now][:n]
    return {"key": "overnight", "name": "DP Overnight", "traded": True, "enabled": bool(s.get("enabled")),
            "mode": s["mode"], "structure": "call_spread", "structure_name": "Call spread", "coins": [ov.U],
            "window_min": ov.WINDOW_MIN, "entries": _variant_entries(times, win, [ov.U], ov.EXPIRY_HOUR, ov.STRATEGY),
            "pause": None,
            "note": (f"{_mode_note(s)}Trades only on a cheap evening (checked at each entry); the night's risk is split "
                     f"over its {len(ov.ENTRIES)} entries, each held to expiry.")}


def trend21_entries(n, now=None):
    """The next n entries of the Daily premium Trend 21:30 spreads (one a day per coin, paper or live)."""
    s = t21.get_settings()
    now = now or datetime.now(timezone.utc)
    first = t21.next_entry(now)
    times = [first + timedelta(days=i) for i in range(n)]
    win = timedelta(minutes=t21.WINDOW_MIN)
    return {"key": "trend2130", "name": "DP Trend 21:30", "traded": True, "enabled": bool(s.get("enabled")),
            "mode": s["mode"], "structure": "trend_spread", "structure_name": "Put or call spread (trend)",
            "coins": list(t21.COINS), "window_min": t21.WINDOW_MIN,
            "entries": _variant_entries(times, win, list(t21.COINS), t21.EXPIRY_HOUR, t21.STRATEGY),
            "pause": None,
            "note": (f"{_mode_note(s)}Sells a put spread when the price is above its 24-hour average, else a call spread; "
                     f"take profit at {t21.TP_X * 100:g}% of the credit, stop at {t21.STOP_X:g}x the credit.")}


def ts_entries(n, now=None):
    """The next n entries of Twin spreads (one a day at 10:00 UTC, two spreads per coin, paper or live)."""
    s = ts.get_settings()
    now = now or datetime.now(timezone.utc)
    first = ts.next_entry(now)
    times = [first + timedelta(days=i) for i in range(n)]
    win = timedelta(minutes=ts.WINDOW_MIN)
    coins = [u for u in (s.get("coins") or []) if u in tsbt.COINS]
    rules = [r for r in tsbt.RULES if s.get(r)]
    days = sorted({t.strftime("%Y-%m-%d") for t in times})
    taken = {}
    with db.begin() as conn:
        for r in conn.execute(select(ts_trades.c.id, ts_trades.c.trade_day, ts_trades.c.underlying,
                                     ts_trades.c.rule, ts_trades.c.status, ts_trades.c.note)
                              .where(ts_trades.c.trade_day.in_(days)).order_by(ts_trades.c.id)).all():
            taken.setdefault((r.trade_day, r.underlying), []).append(
                {"id": r.id, "status": r.status, "note": r.note, "rule": r.rule,
                 "rule_name": tsbt.RULE_NAMES.get(r.rule, r.rule)})
    out = []
    for t in times:
        day = t.strftime("%Y-%m-%d")
        exp = t.replace(hour=ts.EXPIRY_HOUR)
        coins_out = {}
        for u in coins:
            c = {"expiry": _iso(exp)}
            got = taken.get((day, u))
            if got:
                c["trade"], c["trades"] = got[0], got
            coins_out[u] = c
        out.append({"entry": _iso(t), "window_end": _iso(t + win), "entry_hour_utc": t.hour, "coins": coins_out})
    names = " + ".join(tsbt.RULE_NAMES[r] for r in rules) or "no spread switched on"
    return {"key": "ts", "name": "Twin spreads", "section": "Twin spreads", "traded": True,
            "enabled": bool(s.get("enabled")) and bool(rules), "mode": s["mode"], "structure": "twin_spreads",
            "structure_name": "Two credit spreads (trend + counter)", "coins": coins, "window_min": ts.WINDOW_MIN,
            "entries": out, "pause": None,
            "note": (f"{_mode_note(s)}{names} per coin on the option expiring the same day at 12:00 UTC; skipped when "
                     f"IV/RV is under the minimum; held to expiry unless a stop closes it.")}


def ls_entries(n, now=None):
    """The next n entries of Ladder spreads (up to five a day, 10:00 to 11:00 UTC: the 15:30 IST spreads per coin and
    the BTC late pairs; paper only). An entry has only the coins it trades."""
    s = ls.get_settings()
    now = now or datetime.now(timezone.utc)
    times, first = [], ls.next_entry(now, s=s)
    if first:
        day0 = first.replace(hour=0, minute=0)
        ms = sorted({m for u in lsbt.COINS for m in ls.entries(u, s)})
        times = [t for t in (day0 + timedelta(days=d, minutes=m) for d in range(n + 1) for m in ms) if t >= first][:n]
    days = sorted({t.strftime("%Y-%m-%d") for t in times})
    taken = {}
    T = ls_trades.c
    with db.begin() as conn:
        for r in conn.execute(select(T.id, T.trade_day, T.underlying, T.rule, T.side, T.slot, T.status, T.note)
                              .where(T.trade_day.in_(days)).order_by(T.id)).all():
            x = f" {r.side}" if r.rule == "late" else ""
            taken.setdefault((r.trade_day, r.underlying, r.rule, r.slot), []).append(
                {"id": r.id, "status": r.status, "note": r.note, "rule": r.rule, "slot": r.slot,
                 "rule_name": lsbt.RULE_NAMES.get(r.rule, r.rule) + x})
    out = []
    for t in times:
        m, day = t.hour * 60 + t.minute, t.strftime("%Y-%m-%d")
        win, coins_out = 0, {}
        for u in lsbt.COINS:
            want = ls.spreads_at(u, m, s)
            if not want:
                continue
            win = max([win] + [ls.WAITS[rule][1] for rule, _, _ in want])
            c = {"expiry": _iso(t.replace(hour=ls.EXPIRY_HOUR, minute=0)),
                 "spreads": [lsbt.RULE_NAMES[rule] + (f" {side}" if side else "") for rule, side, _ in want]}
            got = [x for key in dict.fromkeys((rule, slot) for rule, _, slot in want)
                   for x in taken.get((day, u, *key), [])]
            if got:
                c["trade"], c["trades"] = got[0], got
            coins_out[u] = c
        out.append({"entry": _iso(t), "window_end": _iso(t + timedelta(minutes=win)), "entry_hour_utc": t.hour,
                    "coins": coins_out})
    rules = [r for r in lsbt.RULES if s.get(r)]
    names = " + ".join(lsbt.RULE_NAMES[r] for r in rules) or "no spread switched on"
    return {"key": "ls", "name": "Ladder spreads", "section": "Ladder spreads", "traded": True,
            "enabled": bool(s.get("enabled")) and bool(times), "mode": "paper", "paper_only": True,
            "structure": "ladder_spreads", "structure_name": "Same-day credit spreads in steps",
            "coins": lsbt.coins_of(s), "window_min": ls.WINDOW_MIN, "entries": out, "pause": None,
            "note": (f"{_mode_note({'mode': 'paper'})}{names}: the trend and counter spreads at 15:30 IST, the late spreads (a "
                     f"call and a put on {lsbt.LATE_COIN}) every 15 minutes from 15:30 to 16:30 IST, all on the option "
                     f"expiring the same day at 12:00 UTC; skipped when IV/RV is under the minimum.")}


def condor_entries(sec, n, now=None):
    """The next n entries of a condor section (one a day), its structure and on/off."""
    s = sec.get_settings()
    now = now or datetime.now(timezone.utc)
    first = sec.next_entry(s, now)
    win = timedelta(minutes=icp.WINDOW_MIN)
    times = [first + timedelta(days=i) for i in range(n)]
    exps = [sec.expiry_for(t) for t in times]
    days = sorted({e.strftime("%Y-%m-%d") for e in exps})
    T = sec.trades_t
    taken = {}
    with db.begin() as conn:
        for r in conn.execute(select(T).where(T.c.trade_day.in_(days))).all():
            taken[(r.trade_day, r.underlying)] = {"id": r.id, "status": r.status, "note": r.note,
                                                  "structure": r.structure}
    try:
        pause = sec.pause_now(s, first, start=False)
    except Exception:
        pause = None
    out = []
    for i, (t, exp) in enumerate(zip(times, exps)):
        day = exp.strftime("%Y-%m-%d")
        why = icp.weekday_skip(s, exp.date())
        coins = {}
        for u in [u for u in (s.get("coins") or sec.coins) if u in sec.coins]:   # the coins it trades (run_pass)
            c = {"expiry": _iso(exp)}
            got = taken.get((day, u))
            if got:
                c["trade"] = got
            elif why:
                c["skip"] = why
            elif i == 0 and pause and pause.get("paused"):
                c["skip"] = pause.get("message")
            coins[u] = c
        # the window opens at hh:00; the trade is placed at hh:05, when the hour's first 5-minute candle has closed
        start = t - timedelta(seconds=icp.ENTRY_DELAY)
        out.append({"entry": _iso(t), "window_end": _iso(start + win), "entry_hour_utc": t.hour, "coins": coins})
    return s, out, (pause.get("message") if pause and (pause.get("paused") or pause.get("computing")) else None)


def section_views(sec, n, now=None, split=False):
    """The section as strategies. split (the Iron condor section): one per structure, ic and fly, and the
    structure it trades gets the entries; else (Gold condor) one strategy whatever its structure."""
    s, entries, pause = condor_entries(sec, n, now)
    st = s.get("structure", "ic")
    base = {"section": sec.title, "enabled": bool(s.get("enabled")), "mode": s.get("mode") or "paper", "structure": st,
            "structure_name": STRUCT.get(st, st), "coins": [u for u in (s.get("coins") or sec.coins) if u in sec.coins],
            "window_min": icp.WINDOW_MIN}
    if not split:
        return [{**base, "key": "gc", "name": sec.title, "traded": True, "entries": entries, "pause": pause,
                 "note": None}]
    return [{**base, "key": k, "name": STRUCT[k], "traded": st == k,
             "entries": entries if st == k else [], "pause": pause if st == k else None,
             "note": None if st == k else (f"Not traded live: the {sec.title} section trades one structure, now "
                                           f"{STRUCT.get(st, st)} (its Structure setting).")}
            for k in ("ic", "fly")]


def _add_trade_now(views, now):
    """Each coin of each strategy's next entry gets "trade_now": its newest Trade now request (or nothing)."""
    firsts = []
    for v in views:
        e = next((x for x in v["entries"] if datetime.fromisoformat(x["window_end"]) > now), None)
        if e:
            firsts.append((v, e))
    try:
        got = en.latest_for([(v["key"], u, datetime.fromisoformat(e["entry"])) for v, e in firsts for u in e["coins"]])
    except Exception:
        return
    for v, e in firsts:
        for u, c in e["coins"].items():
            r = got.get((v["key"], u, datetime.fromisoformat(e["entry"])))
            if r:
                c["trade_now"] = r


@router.get("/upcoming-trades", summary="The next scheduled entries of Daily premium, Iron condor, Iron butterfly, "
                                         "Gold condor, DP Overnight, DP Trend 21:30, Twin spreads and Ladder spreads (n per strategy)")
def upcoming_trades(n: int = Query(5, ge=1, le=10)):
    now = datetime.now(timezone.utc)
    out, errors = [], {}
    try:
        out.append(dp_entries(n, now))
    except Exception as e:
        errors["dp"] = str(e)
    try:
        out += section_views(icp.SECTION, n, now, split=True)
    except Exception as e:
        errors["ic"] = str(e)
    try:
        out += section_views(gcp.SECTION, n, now)
    except Exception as e:
        errors["gc"] = str(e)
    try:
        out.append(overnight_entries(n, now))
    except Exception as e:
        errors["overnight"] = str(e)
    try:
        out.append(trend21_entries(n, now))
    except Exception as e:
        errors["trend2130"] = str(e)
    try:
        out.append(ts_entries(n, now))
    except Exception as e:
        errors["ts"] = str(e)
    try:
        out.append(ls_entries(n, now))
    except Exception as e:
        errors["ls"] = str(e)
    _add_trade_now(out, now)
    return {"now": _iso(now), "n": n, "strategies": out, "errors": errors}


# ---------------------------------------------------------------- Trade now
def _view(key, now):
    """The strategy's view (its next entry only) for a Next trades key."""
    if key == "dp":
        return dp_entries(1, now)
    if key in ("ic", "fly"):
        return next(v for v in section_views(icp.SECTION, 1, now, split=True) if v["key"] == key)
    if key == "gc":
        return section_views(gcp.SECTION, 1, now)[0]
    if key == "overnight":
        return overnight_entries(1, now)
    if key == "trend2130":
        return trend21_entries(1, now)
    if key == "ts":
        return ts_entries(1, now)
    if key == "ls":
        return ls_entries(1, now)
    raise ValueError(f"Unknown strategy {key!r}: one of {', '.join(en.NAMES)}.")


# condor sections place the entry at hh:05 (its window opens at hh:00): Trade now ends with the window's start
TRADE_NOW_EARLY_S = 30 * 60      # Trade now is offered from 30 minutes before the entry
_LEAD_S = {"ic": icp.ENTRY_DELAY, "fly": icp.ENTRY_DELAY, "gc": icp.ENTRY_DELAY}


class TradeNowIn(BaseModel):
    strategy: str = Field(..., description="dp / ic / fly / gc / overnight / trend2130 / ts / ls")
    underlying: str = Field(..., description="the coin, e.g. BTC")
    entry: str = Field(..., description="the next entry it takes early (ISO, as GET /trading/upcoming-trades gives it)")
    mode: str = Field(..., description="paper / live: the strategy's mode as the confirm box showed it")


@router.post("/upcoming-trades/trade-now", summary="Next trades -> Trade now: take a strategy's next entry early on one "
                                                    "coin (admins). The strategy's next pass opens it, after its checks")
def trade_now(body: TradeNowIn, user: dict = Depends(auth.current_user)):
    """Stores the request (entry_now.py); the strategy's own loop takes it on its next pass (about 15 s) with the same
    checks as the entry, at the prices of then, in the strategy's mode. Poll GET .../trade-now/{id} for the outcome."""
    now = datetime.now(timezone.utc)
    key, u = body.strategy.strip().lower(), body.underlying.strip().upper()
    try:
        v = _view(key, now)
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        raise HTTPException(502, f"Could not read the next entries: {e}")
    name = en.NAMES[key]
    if not v["traded"]:
        raise HTTPException(400, v.get("note") or f"{name} is not traded now.")
    if not v["enabled"]:
        raise HTTPException(400, f"{name} is off: turn it on first.")
    first = next((x for x in v["entries"] if datetime.fromisoformat(x["window_end"]) > now), None)
    if first is None:
        raise HTTPException(400, f"{name} has no next entry.")
    try:
        entry = datetime.fromisoformat(body.entry.replace("Z", "+00:00"))
    except ValueError:
        raise HTTPException(400, "entry must be an ISO date-time.")
    if entry.tzinfo is None:
        entry = entry.replace(tzinfo=timezone.utc)
    nxt = datetime.fromisoformat(first["entry"])
    if entry != nxt:
        raise HTTPException(409, f"The next {name} entry is now {nxt:%d %b %H:%M} UTC: refresh Next trades.")
    opens = nxt - timedelta(seconds=TRADE_NOW_EARLY_S)
    if now < opens:
        raise HTTPException(400, f"Trade now opens 30 minutes before the entry: at {opens:%d %b %H:%M} UTC.")
    if now >= nxt - timedelta(seconds=_LEAD_S.get(key, 0)):
        raise HTTPException(400, f"The {nxt:%H:%M} UTC entry's window is open: {name} takes it as scheduled.")
    c = first["coins"].get(u)
    if c is None:
        raise HTTPException(400, f"{name} does not trade {u}.")
    if c.get("trade"):
        raise HTTPException(400, f"The {nxt:%d %b %H:%M} UTC entry on {u} was already taken (#{c['trade']['id']}).")
    if c.get("skip"):
        raise HTTPException(400, f"The {nxt:%d %b %H:%M} UTC entry on {u} is skipped: {c['skip']}")
    if body.mode != v["mode"]:
        raise HTTPException(409, f"{name} is in {v['mode']} mode now, not {body.mode}: refresh Next trades.")
    try:
        return en.request(key, u, nxt, v["mode"], by=(user or {}).get("username"))
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.get("/upcoming-trades/trade-now/{rid}", summary="A Trade now request and its outcome (pending / done / "
                                                         "skipped / failed / expired)")
def trade_now_status(rid: int):
    r = en.get(rid)
    if r is None:
        raise HTTPException(404, f"No Trade now request #{rid}.")
    return r
