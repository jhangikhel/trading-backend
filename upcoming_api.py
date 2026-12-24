"""The next scheduled entries of the options strategies (Open trades -> Next trades).

GET /trading/upcoming-trades?n=5  (any signed-in user)

For each strategy, its next `n` entry times as the live loops will take them, with the option each entry sells and
what is already known about it:
  * dp    Daily premium, same-day spreads (daily_premium.run_pass): every saved entry hour (UTC, hh:00, 30-minute
          window) on each coin; today's option until its expiry (12:00 UTC), then the next day's.
  * ic    Iron condor section with structure "ic" (iron_condor_paper.SECTION): one entry a day at entry_hour_utc
          + 5 minutes; the option of that day, or the next day's from the expiry hour on.
  * fly   the same section with structure "fly" (Iron butterfly). The section trades ONE structure: the other one
          is listed with traded=false and no entries.
  * gc    Gold condor section (XAUT, expiry 16:00 UTC), same rules as the Iron condor section.
Per entry: entry (start of its window), window_end, expiry, coins, and per coin a known outcome: a trade already
taken in this window (status, id, note) or a skip that is certain now (a no-trade weekday, the losing-streak pause
of that day). Whether the trade passes its market filters is known only at the entry: the frontend prices the next
one with the strategies' preview routes.
"""
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Query
from sqlalchemy import select

import daily_premium as dp
import daily_premium_bt as dbt
import db
import gold_condor_paper as gcp
import iron_condor_paper as icp
from db import dp_trades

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
    base = {"section": sec.title, "enabled": bool(s.get("enabled")), "mode": "paper", "structure": st,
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


@router.get("/upcoming-trades", summary="The next scheduled entries of Daily premium, Iron condor, Iron butterfly "
                                         "and Gold condor (n per strategy)")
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
    return {"now": _iso(now), "n": n, "strategies": out, "errors": errors}
