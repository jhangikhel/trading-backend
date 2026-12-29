"""
Trading journal
===============
Every signed-in user keeps a private journal for each section (Daily premium, Iron condor, Gold condor,
Twin spreads, Ladder spreads, Price Action patterns, Zones) and one for all of them together, one entry per IST calendar day:

  - written by the user: followed the plan (yes / partly / no), discipline 1-5, emotions, mistake tags,
    what went well / wrong, lessons, notes; and a note plus mistake tags on any trade of the day (a trade's
    note is shared by its section's journal and the combined one)
  - filled in by the app: the day's trades (opened, closed or still open that day) with how each one ended
    (by the bot's rules, by hand, by a level the user set), and the decision-log events of the day (settings
    changes, one-side closes, levels hit, loss e-mails, skips...) with the manual ones flagged
  - an AI analysis of one day, and an AI review of the last 7 / 30 / 90 / 365 days that looks for the
    mistakes that keep coming back and what they cost - through the provider, model and key saved on the
    AI settings page (trade_controls.ask)

Days are IST calendar days (00:00-24:00 Asia/Kolkata), as the dashboard shows every time. A trade counts on
the day it closed (its realized P&L), or the day it opened while still open. Every query is limited to the
caller's user id: nobody sees another user's journal.
"""
import json
import re
from datetime import datetime, timedelta, timezone

from sqlalchemy import and_, delete, insert, or_, select, update

import contracts
import db
import pattern_trades_bt as pt
import trade_controls as tc
from db import (decisions, dp_trades, gc_trades, ic_trades, journal_entries, journal_reviews, journal_trade_notes,
                ls_trades, positions, pp_trades, trade_controls, trades, ts_trades)

IST = timezone(timedelta(hours=5, minutes=30))
SECTIONS = {"dp": "Daily premium", "ic": "Iron condor", "gc": "Gold condor", "ts": "Twin spreads", "ls": "Ladder spreads",
            "pp": "Price Action patterns", "zones": "Zones", "all": "All strategies"}
NOTE_SECTIONS = ("dp", "ic", "gc", "ts", "ls", "pp", "zones", "futures")         # a trade's own section (futures = not Zones)
PERIODS = (7, 30, 90, 365)
PLAN = ("yes", "partly", "no")
TEXT_FIELDS = ("went_well", "went_wrong", "lessons", "notes")
MAX_TEXT = 4000
MAX_NOTE = 2000
MAX_TAGS = 20
TAG_LEN = 40
MAX_EVENTS = 300
KEEP_REVIEWS = 30                                             # per user and section; older ones are dropped

# Default mistake tags (id, label, what it means). The user can add tags in their own words too.
MISTAKES = [
    ("closed_early", "Closed too early", "Took a trade off before its plan said so, out of fear of giving the profit back."),
    ("held_loser", "Held a loser too long", "Let a losing trade run past its stop or plan, hoping it comes back."),
    ("moved_stop", "Moved / removed the stop", "Widened or removed a stop-loss level after entry."),
    ("overrode_bot", "Overrode the bot", "Closed or changed a strategy's trade without a rule-based reason."),
    ("broke_rules", "Broke my rules", "Traded outside the entry window, the setup or the checklist."),
    ("oversized", "Position too big", "Size above the risk plan."),
    ("revenge", "Revenge trade", "Traded to win back a loss."),
    ("fomo", "FOMO / chased", "Entered late, chasing a move that had already happened."),
    ("overtrading", "Overtrading", "Too many trades or too many interventions."),
    ("settings_impulse", "Changed settings on impulse", "Changed a strategy's settings during the day without testing them."),
    ("ignored_alert", "Ignored an alert", "Ignored a loss e-mail, a level or a warning."),
    ("no_levels", "No stop / levels set", "Left a trade without a stop or an exit plan."),
    ("skipped_signal", "Skipped a valid trade", "Did not take, or switched off, a trade the plan said to take."),
    ("no_prep", "No preparation", "Did not check the market, news or volatility first."),
]
MISTAKE_LABEL = {m[0]: m[1] for m in MISTAKES}
EMOTIONS = ["calm", "confident", "focused", "anxious", "fearful", "greedy", "frustrated", "impatient", "bored", "tired",
            "overconfident"]

OPTION_TABLES = {"dp": dp_trades, "ic": ic_trades, "gc": gc_trades, "ts": ts_trades, "ls": ls_trades}
LIVE = ("open", "stop_hedge")                                 # stop_hedge: a Trend 21:30 trade still holding its hedge
NOT_TRADED = ("skipped", "failed", "tracking", "tracked")       # rows for days without a real trade
DP_NAMES = {None: "Daily premium same-day", "overnight": "Daily premium overnight", "trend2130": "Daily premium trend 21:30"}
STRUCTURES = {"ic": "Iron condor", "fly": "Iron butterfly"}
FUT_NAMES = {"zones": "Zones", "price_action": "Price Action", "smc": "SMC", "price_trigger": "Price trigger",
             "breakout": "Breakout", "buildup": "Build-up break", "ask_ai": "Ask AI"}
EVENT_STRATEGY = {"dp": "daily_premium", "ic": "iron_condor", "gc": "gold_condor", "ts": "twin_spreads",
                  "ls": "ladder_spreads", "pp": "pattern_trades", "zones": "zones"}
QUIET_ACTIONS = ("HOLD", "NO_SIGNAL", "SKIP")                  # the futures scheduler's every-bar rows
MANUAL_ACTIONS = ("TRADE_CONTROL", "TRIGGER_CREATED", "TRIGGER_CANCELLED", "OPTION_CONDOR_OPENED", "CONDOR_CLOSED")
KEY_RE = re.compile(r"^(?:(?:dp|ic|gc|ts|ls|pp):\d{1,18}|fut:[A-Za-z0-9_.-]{1,24}:[0-9T:+.-]{10,40})$")


class JournalError(ValueError):
    """Bad request: the API returns its message as a 400."""


class NotFound(Exception):
    """The API returns its message as a 404 (not LookupError: a stray KeyError must stay a 500-type error)."""


# ---------------------------------------------------------------- days
def today():
    return datetime.now(IST).strftime("%Y-%m-%d")


def _ist_day(dt):
    return dt.astimezone(IST).strftime("%Y-%m-%d") if dt else None


def _check_day(day):
    try:
        datetime.strptime(day, "%Y-%m-%d")
    except (TypeError, ValueError):
        raise JournalError("day must be a date as YYYY-MM-DD")
    if day > today():
        raise JournalError("That day has not come yet.")
    return day


def _check_section(section, allowed=SECTIONS):
    if section not in allowed:
        raise JournalError(f"section must be one of {list(allowed)}")
    return section


def _window(first_day, last_day=None):
    """UTC [start, end) of IST days first_day..last_day."""
    a = datetime.strptime(first_day, "%Y-%m-%d").replace(tzinfo=IST)
    b = datetime.strptime(last_day or first_day, "%Y-%m-%d").replace(tzinfo=IST) + timedelta(days=1)
    return a.astimezone(timezone.utc), b.astimezone(timezone.utc)


def _days_back(n):
    """(first, last) IST days of the last n days, today included."""
    t = datetime.now(IST)
    return (t - timedelta(days=n - 1)).strftime("%Y-%m-%d"), t.strftime("%Y-%m-%d")


def _num(v, nd=2):
    return None if v is None else round(float(v), nd)


# ---------------------------------------------------------------- trades of a window
def _structure(r):
    if getattr(r, "structure", None):
        return STRUCTURES.get(r.structure, r.structure)
    names = " ".join(l.get("leg", "") for l in r.legs or [])
    c, p = "call" in names, "put" in names
    return "Iron condor" if c and p else "Call spread" if c else "Put spread" if p else None


def _how(status, level_hit, live, manual_status="closed"):
    if live:
        return "open"
    if status in NOT_TRADED:
        return status
    if level_hit:
        return "level"
    if status == manual_status:
        return "hand"
    return "bot"


def _option_trades(kind, start, end):
    T = OPTION_TABLES[kind]
    cond = or_(and_(T.c.opened_at >= start, T.c.opened_at < end),
               and_(T.c.closed_at >= start, T.c.closed_at < end),
               and_(T.c.status.in_(LIVE), T.c.opened_at < end))
    with db.begin() as conn:
        rows = conn.execute(select(T).where(cond).order_by(T.c.opened_at, T.c.id)).all()
        ctl = {}
        if rows:
            C = trade_controls
            ctl = {c.trade_id: c for c in conn.execute(select(C).where(
                C.c.kind == kind, C.c.trade_id.in_([r.id for r in rows]))).all()}
    out = []
    for r in rows:
        c = ctl.get(r.id)
        live = r.status in LIVE
        rules = {k: v for k, v in ((c.rules or {}) if c else {}).items()
                 if k in ("sl_above", "sl_below", "tp_above", "tp_below", "trail_usd", "trail_dir")} or None
        out.append({
            "key": f"{kind}:{r.id}", "kind": kind, "id": r.id, "section": kind,
            "strategy": DP_NAMES.get(r.strategy, f"Daily premium {r.strategy}") if kind == "dp" else SECTIONS[kind],
            "symbol": r.underlying, "structure": _structure(r), "side": "sell", "mode": r.mode, "status": r.status,
            "how": _how(r.status, c.triggered if c else None, live),
            "opened_at": db.iso(r.opened_at), "closed_at": None if live else db.iso(r.closed_at),
            "size": r.lots, "entry_price": _num(r.spot), "credit": _num(r.credit, 4),
            "max_profit": _num(r.max_profit_usd), "max_loss": _num(r.max_loss_usd),
            "pnl": None if live else _num(r.pnl_usd), "fees": _num(r.fees_usd), "note": r.note,
            "levels": rules, "level_hit": c.triggered if c else None, "ai_levels": bool(c and c.ai),
            "day": _ist_day(r.opened_at if live or not r.closed_at else r.closed_at),
        })
    return out


def _pattern_trades(start, end):
    """Price Action patterns' trades (futures on paper, in their own table) opened, closed or open in the window."""
    T = pp_trades
    cond = or_(and_(T.c.opened_at >= start, T.c.opened_at < end), and_(T.c.closed_at >= start, T.c.closed_at < end),
               and_(T.c.status == "open", T.c.opened_at < end))
    with db.begin() as conn:
        rows = conn.execute(select(T).where(cond).order_by(T.c.opened_at, T.c.id)).all()
    out = []
    for r in rows:
        live, st = r.status == "open", (r.details or {}).get("state") or {}
        parts, sg = st.get("exits") or [], 1 if r.side == "BUY" else -1
        by_hand = any(x["reason"] == "MANUAL" for x in parts)       # status "closed" is also the 7-day limit's
        out.append({
            "key": f"pp:{r.id}", "kind": "pp", "id": r.id, "section": "pp", "strategy": SECTIONS["pp"],
            "symbol": r.symbol,
            "structure": f"{'Long' if sg > 0 else 'Short'} · {pt.PATTERNS.get(r.pattern, r.pattern)}",
            "side": r.side.lower(), "mode": r.mode, "status": r.status,
            "how": _how(r.status, None, live, "closed" if by_hand else None),
            "opened_at": db.iso(r.opened_at), "closed_at": None if live else db.iso(r.closed_at),
            "size": _num(r.units, 6), "entry_price": _num(r.entry_price, 6),
            "stop_loss": _num(st.get("current_sl") if live else r.sl, 6),
            # each part's P&L is before fees; "pnl" below is after them
            "exits": [{"reason": x["reason"], "price": _num(x["price"], 6), "size": _num(r.units * x["fraction"], 6),
                       "pnl": _num(sg * (x["price"] - r.entry_price) * r.units * x["fraction"]), "at": x["time"]}
                      for x in parts],
            "max_profit": None, "max_loss": _num(r.risk_usd),
            "pnl": None if live else _num(r.pnl_usd), "fees": _num(r.fees_usd), "note": r.note,
            "levels": None, "level_hit": None, "ai_levels": False,
            "day": _ist_day(r.opened_at if live or not r.closed_at else r.closed_at),
        })
    return out


def _fut_key(symbol, opened_at):
    return f"fut:{symbol}:{db.iso(opened_at)}"


def _futures_trades(start, end, strategy=None):
    """Futures trades (one per position: its exit parts together) opened, closed or open in the window."""
    T, P = trades, positions
    cond = or_(and_(T.c.opened_at >= start, T.c.opened_at < end), and_(T.c.closed_at >= start, T.c.closed_at < end))
    pcond = P.c.opened_at < end
    if strategy:
        cond, pcond = and_(cond, T.c.strategy == strategy), and_(pcond, P.c.strategy == strategy)
    with db.begin() as conn:
        hits = conn.execute(select(T.c.symbol, T.c.opened_at).where(cond).distinct()).all()
        parts = []
        if hits:     # every part of those positions, also the ones closed outside the window
            parts = conn.execute(select(T).where(T.c.opened_at.in_(list({h.opened_at for h in hits})),
                                                 T.c.symbol.in_(list({h.symbol for h in hits})))
                                 .order_by(T.c.closed_at, T.c.id)).all()
        still = conn.execute(select(P).where(pcond)).all()
    want = {(h.symbol, h.opened_at) for h in hits}
    groups = {}
    for p in parts:
        if (p.symbol, p.opened_at) in want:
            groups.setdefault((p.symbol, p.opened_at), []).append(p)
    open_pos = {(p.symbol, p.opened_at): p for p in still}
    out = []
    for key in sorted(set(groups) | set(open_pos), key=lambda k: k[1]):
        ps, op = groups.get(key, []), open_pos.get(key)
        first = ps[0] if ps else op
        reasons = [p.exit_reason or "" for p in ps]
        live = op is not None
        how = "open" if live else ("hand" if "MANUAL" in reasons else "kill switch" if any("KILL" in r for r in reasons)
                                   else "bot")
        is_paper = ps[0].is_paper if ps else contracts.is_paper_position(op.order_ids)
        strat = first.strategy
        out.append({
            "key": _fut_key(*key), "kind": "fut", "id": None, "section": "zones" if strat == "zones" else "futures",
            "strategy": FUT_NAMES.get(strat, strat or "Futures"), "symbol": key[0], "structure": first.side.capitalize(),
            "side": first.side, "mode": None if is_paper is None else "paper" if is_paper else "live",
            "status": "open" if live else "closed", "how": how,
            "opened_at": db.iso(key[1]), "closed_at": None if live else db.iso(ps[-1].closed_at),
            "size": _num((op.initial_size if op and op.initial_size else None) or sum(p.size for p in ps) or (op.size if op else 0), 6),
            "entry_price": _num(first.entry_price, 6),
            "stop_loss": _num(op.stop_loss, 6) if op else None,
            "exits": [{"reason": p.exit_reason, "price": _num(p.exit_price, 6), "size": _num(p.size, 6),
                       "pnl": _num(p.pnl), "at": db.iso(p.closed_at)} for p in ps],
            "max_profit": None, "max_loss": None,
            "pnl": _num(sum(p.pnl or 0 for p in ps)) if ps else None,
            "fees": _num(sum(p.fees or 0 for p in ps)) if ps else None,
            "note": None, "levels": None, "level_hit": None, "ai_levels": False,
            "day": _ist_day(key[1] if live else ps[-1].closed_at),
        })
    return out


def section_trades(section, start, end):
    if section in OPTION_TABLES:
        return _option_trades(section, start, end)
    if section == "zones":
        return _futures_trades(start, end, "zones")
    if section == "pp":
        return _pattern_trades(start, end)
    out = [t for k in OPTION_TABLES for t in _option_trades(k, start, end)]
    out += _pattern_trades(start, end) + _futures_trades(start, end)
    return sorted(out, key=lambda t: t["opened_at"] or "")


# ---------------------------------------------------------------- decision-log events of a window
def _manual(action, reason, details):
    a, r = action.upper(), (reason or "").lower()
    if a in MANUAL_ACTIONS or a.endswith(("_SETTINGS", "_ADJUST", "_MANUAL")) or a.startswith("KILL_SWITCH"):
        return True
    if "by hand" in r or "manual" in r:
        return True
    return a == "DAILY_PREMIUM_CLOSE" and isinstance(details, dict) and bool(details.get("which"))


def _event_kind(a):
    if a.endswith("_SETTINGS"):
        return "settings"
    if a == "TRADE_CONTROL":
        return "level"
    if a == "LOSS_ALERT":
        return "alert"
    if "SKIP" in a or a.endswith("_PAUSE"):
        return "skip"
    if "FAIL" in a or a == "ERROR":
        return "error"
    if a.startswith(("CLOSE_", "PARTIAL_", "KILL")) or a.endswith(("_CLOSE", "_DONE", "_ADJUST")) or "EXIT" in a:
        return "exit"
    if "ENTRY" in a or a.endswith(("_OPEN", "_OPENED")):
        return "entry"
    return "other"


def section_events(section, start, end):
    D = decisions
    cond = and_(D.c.ts >= start, D.c.ts < end, D.c.action.notin_(QUIET_ACTIONS))
    if section != "all":
        cond = and_(cond, D.c.strategy == EVENT_STRATEGY[section])
    with db.begin() as conn:
        rows = conn.execute(select(D).where(cond).order_by(D.c.ts, D.c.id).limit(MAX_EVENTS * 3)).all()
    out, seen = [], {}
    for r in rows:
        text = (r.reason or "")[:500]
        if (r.action, text) in seen:            # the same message again (a check that repeats): counted once
            seen[(r.action, text)]["times"] += 1
            continue
        e = {"at": db.iso(r.ts), "symbol": r.symbol, "action": r.action, "text": text, "strategy": r.strategy,
             "kind": _event_kind(r.action.upper()), "manual": _manual(r.action, r.reason, r.details), "times": 1}
        seen[(r.action, text)] = e
        out.append(e)
    return out[:MAX_EVENTS]


def _day_stats(rows, start, end):
    real = [t for t in rows if t["how"] not in NOT_TRADED]
    s, e = db.iso(start), db.iso(end)
    closed = [t for t in real if t["closed_at"] and s <= t["closed_at"] < e]
    pnl = sum(t["pnl"] or 0 for t in closed)
    return {"trades": len(real), "closed": len(closed), "open": sum(t["how"] == "open" for t in real),
            "not_traded": len(rows) - len(real), "pnl": round(pnl, 2),
            "wins": sum((t["pnl"] or 0) > 0 for t in closed), "losses": sum((t["pnl"] or 0) < 0 for t in closed),
            "by_hand": sum(t["how"] == "hand" for t in closed), "by_level": sum(t["how"] == "level" for t in closed),
            "by_bot": sum(t["how"] == "bot" for t in closed)}


# ---------------------------------------------------------------- entries and trade notes
def _clean_tags(tags, allowed=None):
    out = []
    for t in tags or []:
        t = " ".join(str(t).split())[:TAG_LEN]
        if t and t not in out and (allowed is None or t in allowed):
            out.append(t)
    return out[:MAX_TAGS]


def _clean_text(v, n=MAX_TEXT):
    v = (v or "").strip()
    return v[:n] or None


def _entry_dict(r):
    if r is None:
        return None
    return {"section": r.section, "day": r.day, "followed_plan": r.followed_plan, "discipline": r.discipline,
            "emotions": r.emotions or [], "mistakes": r.mistakes or [],
            **{k: getattr(r, k) for k in TEXT_FIELDS}, "ai": r.ai,
            "created_at": db.iso(r.created_at), "updated_at": db.iso(r.updated_at)}


def _entry_row(conn, user_id, section, day):
    E = journal_entries
    return conn.execute(select(E).where(E.c.user_id == user_id, E.c.section == section, E.c.day == day)).first()


def get_entry(user_id, section, day):
    with db.begin() as conn:
        return _entry_dict(_entry_row(conn, user_id, section, day))


def _upsert_entry(user_id, section, day, values):
    E = journal_entries
    values = {**values, "updated_at": db.now_utc()}
    with db.begin() as conn:
        n = conn.execute(update(E).where(E.c.user_id == user_id, E.c.section == section, E.c.day == day)
                         .values(**values)).rowcount
        if not n:
            conn.execute(insert(E).values(user_id=user_id, section=section, day=day, created_at=db.now_utc(), **values))
        return _entry_dict(_entry_row(conn, user_id, section, day))


def save_entry(user_id, section, day, body):
    _check_section(section)
    _check_day(day)
    plan = body.get("followed_plan") or None
    if plan is not None and plan not in PLAN:
        raise JournalError(f"followed_plan must be one of {list(PLAN)}")
    disc = body.get("discipline")
    if disc is not None and not (1 <= int(disc) <= 5):
        raise JournalError("discipline must be 1 to 5")
    values = {"followed_plan": plan, "discipline": None if disc is None else int(disc),
              "emotions": _clean_tags(body.get("emotions"), EMOTIONS), "mistakes": _clean_tags(body.get("mistakes")),
              **{k: _clean_text(body.get(k)) for k in TEXT_FIELDS}}
    return _upsert_entry(user_id, section, day, values)


def _note_dict(r):
    return None if r is None else {"key": r.trade_key, "section": r.section, "day": r.day, "note": r.note,
                                   "mistakes": r.mistakes or [], "updated_at": db.iso(r.updated_at)}


def notes_for(user_id, keys):
    keys = list(keys)
    if not keys:
        return {}
    N = journal_trade_notes
    out = {}
    with db.begin() as conn:
        for i in range(0, len(keys), 500):
            for r in conn.execute(select(N).where(N.c.user_id == user_id, N.c.trade_key.in_(keys[i:i + 500]))).all():
                out[r.trade_key] = _note_dict(r)
    return out


def save_trade_note(user_id, key, section, day, note, mistakes):
    if not KEY_RE.match(key or ""):
        raise JournalError("Unknown trade key")
    _check_section(section, NOTE_SECTIONS)
    _check_day(day)
    note, tags = _clean_text(note, MAX_NOTE), _clean_tags(mistakes)
    N = journal_trade_notes
    with db.begin() as conn:
        where = and_(N.c.user_id == user_id, N.c.trade_key == key)
        if not note and not tags:                       # nothing left: no row
            conn.execute(delete(N).where(where))
            return None
        values = {"section": section, "day": day, "note": note, "mistakes": tags, "updated_at": db.now_utc()}
        if not conn.execute(update(N).where(where).values(**values)).rowcount:
            conn.execute(insert(N).values(user_id=user_id, trade_key=key, **values))
        return _note_dict(conn.execute(select(N).where(where)).first())


def custom_tags(user_id, limit=40):
    """The user's own mistake tags (not in MISTAKES), most used first - offered as chips."""
    E, N = journal_entries, journal_trade_notes
    count = {}
    with db.begin() as conn:
        for (tags,) in conn.execute(select(E.c.mistakes).where(E.c.user_id == user_id)).all():
            for t in tags or []:
                count[t] = count.get(t, 0) + 1
        for (tags,) in conn.execute(select(N.c.mistakes).where(N.c.user_id == user_id)).all():
            for t in tags or []:
                count[t] = count.get(t, 0) + 1
    own = [t for t in count if t not in MISTAKE_LABEL]
    return sorted(own, key=lambda t: (-count[t], t.lower()))[:limit]


def meta(user_id):
    return {"sections": SECTIONS, "today": today(), "periods": list(PERIODS),
            "mistakes": [{"id": i, "label": l, "hint": h} for i, l, h in MISTAKES],
            "emotions": EMOTIONS, "custom_tags": custom_tags(user_id)}


# ---------------------------------------------------------------- the day page
def day_view(user_id, section, day):
    _check_section(section)
    _check_day(day)
    start, end = _window(day)
    rows = section_trades(section, start, end)
    notes = notes_for(user_id, (t["key"] for t in rows))
    for t in rows:
        t["journal"] = notes.get(t["key"])
    out = {"section": section, "title": SECTIONS[section], "day": day, "today": today(),
           "entry": get_entry(user_id, section, day), "trades": rows, "events": section_events(section, start, end),
           "stats": _day_stats(rows, start, end)}
    if section == "all":                                # what the section journals say about the day
        E = journal_entries
        with db.begin() as conn:
            others = conn.execute(select(E).where(E.c.user_id == user_id, E.c.day == day, E.c.section != "all")).all()
        out["sections"] = [{"section": r.section, "title": SECTIONS.get(r.section, r.section),
                            "followed_plan": r.followed_plan, "discipline": r.discipline,
                            "emotions": r.emotions or [], "mistakes": r.mistakes or [],
                            "ai_score": (r.ai or {}).get("score")} for r in others]
    return out


# ---------------------------------------------------------------- the period summary
def _avg(xs):
    xs = [x for x in xs if x is not None]
    return round(sum(xs) / len(xs), 2) if xs else None


def summary(user_id, section, days):
    _check_section(section)
    if days not in PERIODS:
        raise JournalError(f"days must be one of {list(PERIODS)}")
    first, last = _days_back(days)
    start, end = _window(first, last)
    rows = [t for t in section_trades(section, start, end) if first <= t["day"] <= last]
    notes = notes_for(user_id, (t["key"] for t in rows))
    E = journal_entries
    cond = and_(E.c.user_id == user_id, E.c.day >= first, E.c.day <= last)
    if section != "all":
        cond = and_(cond, E.c.section == section)
    with db.begin() as conn:
        ents = conn.execute(select(E).where(cond).order_by(E.c.day)).all()

    by_day = {}
    for t in rows:
        by_day.setdefault(t["day"], {"trades": []})["trades"].append(t)
    for e in ents:
        by_day.setdefault(e.day, {"trades": []}).setdefault("entries", []).append(e)

    day_rows, tags, emo, plan, disc, how = [], {}, {}, {}, {}, {}

    def tag(t):
        return tags.setdefault(t, {"tag": t, "label": MISTAKE_LABEL.get(t, t), "days": 0, "trades": 0,
                                   "day_pnl": 0.0, "trade_pnl": 0.0})

    for d in sorted(by_day, reverse=True):
        g = by_day[d]
        real = [t for t in g["trades"] if t["how"] not in NOT_TRADED]
        closed = [t for t in real if t["how"] != "open"]
        pnl = round(sum(t["pnl"] or 0 for t in closed), 2)
        es = g.get("entries", [])
        day_tags = _clean_tags([m for e in es for m in (e.mistakes or [])])
        trade_tags = _clean_tags([m for t in real for m in ((notes.get(t["key"]) or {}).get("mistakes") or [])])
        emotions = _clean_tags([m for e in es for m in (e.emotions or [])])
        plans = [e.followed_plan for e in es if e.followed_plan]
        worst_plan = "no" if "no" in plans else "partly" if "partly" in plans else "yes" if plans else None
        rating = _avg([e.discipline for e in es])
        ai_scores = [(e.ai or {}).get("score") for e in es if e.ai]
        day_rows.append({"day": d, "pnl": pnl, "trades": len(real), "open": len(real) - len(closed),
                         "wins": sum((t["pnl"] or 0) > 0 for t in closed),
                         "losses": sum((t["pnl"] or 0) < 0 for t in closed),
                         "by_hand": sum(t["how"] == "hand" for t in closed), "journaled": bool(es),
                         "sections": sorted({e.section for e in es}), "followed_plan": worst_plan, "discipline": rating,
                         "emotions": emotions, "mistakes": day_tags, "trade_mistakes": trade_tags,
                         "ai_score": _avg(ai_scores)})
        for m in day_tags:
            x = tag(m)
            x["days"] += 1
            x["day_pnl"] += pnl
        for m in emotions:
            x = emo.setdefault(m, {"emotion": m, "days": 0, "pnl": 0.0})
            x["days"] += 1
            x["pnl"] += pnl
        if worst_plan:
            x = plan.setdefault(worst_plan, {"followed_plan": worst_plan, "days": 0, "pnl": 0.0})
            x["days"] += 1
            x["pnl"] += pnl
        if rating is not None:
            x = disc.setdefault(round(rating), {"discipline": round(rating), "days": 0, "pnl": 0.0})
            x["days"] += 1
            x["pnl"] += pnl
        for t in closed:
            x = how.setdefault(t["how"], {"how": t["how"], "trades": 0, "pnl": 0.0, "wins": 0})
            x["trades"] += 1
            x["pnl"] += t["pnl"] or 0
            x["wins"] += (t["pnl"] or 0) > 0
            for m in (notes.get(t["key"]) or {}).get("mistakes") or []:
                y = tag(m)
                y["trades"] += 1
                y["trade_pnl"] += t["pnl"] or 0

    def rounded(items, *keys):
        for i in items:
            for k in keys:
                i[k] = round(i[k], 2)
            if "pnl" in i and i.get("days"):
                i["avg_pnl"] = round(i["pnl"] / i["days"], 2)
        return items

    closed_all = [t for t in rows if t["how"] not in NOT_TRADED and t["how"] != "open"]
    total = round(sum(t["pnl"] or 0 for t in closed_all), 2)
    wins = sum((t["pnl"] or 0) > 0 for t in closed_all)
    with db.begin() as conn:
        R = journal_reviews
        revs = conn.execute(select(R).where(R.c.user_id == user_id, R.c.section == section)
                            .order_by(R.c.created_at.desc()).limit(10)).all()
    return {
        "section": section, "title": SECTIONS[section], "days": days, "first_day": first, "last_day": last,
        "totals": {"pnl": total, "trades": len(closed_all), "open": sum(r["open"] for r in day_rows),
                   "wins": wins, "losses": sum((t["pnl"] or 0) < 0 for t in closed_all),
                   "win_rate": round(100 * wins / len(closed_all), 1) if closed_all else None,
                   "days_traded": sum(1 for r in day_rows if r["trades"]), "days_journaled": sum(r["journaled"] for r in day_rows),
                   "trade_notes": len(notes), "discipline": _avg([r["discipline"] for r in day_rows]),
                   "ai_score": _avg([r["ai_score"] for r in day_rows])},
        "day_rows": day_rows,
        "mistakes": sorted(rounded(list(tags.values()), "day_pnl", "trade_pnl"),
                           key=lambda x: (-(x["days"] + x["trades"]), x["day_pnl"] + x["trade_pnl"])),
        "emotions": sorted(rounded(list(emo.values()), "pnl"), key=lambda x: -x["days"]),
        "plan": [rounded([plan[p]], "pnl")[0] for p in PLAN if p in plan],
        "discipline": [rounded([disc[k]], "pnl")[0] for k in sorted(disc)],
        "exits": sorted(rounded(list(how.values()), "pnl"), key=lambda x: -x["trades"]),
        "reviews": [_review_dict(r) for r in revs],
    }


def _review_dict(r):
    return {"id": r.id, "section": r.section, "first_day": r.start_day, "last_day": r.end_day,
            "created_at": db.iso(r.created_at), "ai": r.ai}


# ---------------------------------------------------------------- AI
def _obj(props):
    return {"type": "object", "properties": props, "required": list(props), "additionalProperties": False}


_S = {"type": "string"}
_SEV = {"type": "string", "enum": ["high", "medium", "low"]}
DAY_SCHEMA = _obj({
    "summary": _S,
    "score": {"type": "integer"},
    "mistakes": {"type": "array", "items": _obj({"title": _S, "what_happened": _S, "impact": _S, "severity": _SEV})},
    "went_well": {"type": "array", "items": _S},
    "improvements": {"type": "array", "items": _obj({"action": _S, "how": _S})},
    "rule_for_tomorrow": _S,
})
REVIEW_SCHEMA = _obj({
    "summary": _S,
    "score": {"type": "integer"},
    "recurring_mistakes": {"type": "array", "items": _obj({"mistake": _S, "times": {"type": "integer"}, "cost": _S,
                                                           "pattern": _S, "fix": _S})},
    "improvements": {"type": "array", "items": _obj({"priority": _SEV, "action": _S, "how": _S, "measure": _S})},
    "strengths": {"type": "array", "items": _S},
    "rules_to_add": {"type": "array", "items": _S},
    "focus_next": _S,
})

SECTION_TEXT = {
    "dp": "Daily premium: an automated strategy that sells option premium on BTC / ETH (credit spreads and iron "
          "condors that expire the same day), with Overnight and Trend 21:30 variants.",
    "ic": "Iron condor: an automated paper or live strategy that opens iron condors or iron butterflies on BTC / ETH options "
          "in the evening (IST) and holds them to the next expiry unless a stop, target or adjustment closes them.",
    "gc": "Gold condor: the Iron condor strategy on Gold (XAUT) options, paper or live (Strategy control).",
    "ts": "Twin spreads: an automated paper or live strategy that sells two same-day credit spreads on BTC / ETH at 15:30 IST "
          "(a Trend spread on the side the price moves away from and a Counter spread on the other side), held to "
          "the 17:30 IST expiry, skipped when options are cheap against the price's recent moves (IV/RV under 0.65).",
    "ls": "Ladder spreads: an automated paper or live strategy that sells same-day credit spreads in steps: at 15:30 IST a Trend and "
          "a Counter spread on BTC / ETH (as Twin spreads, half the size, with a stop), and every 15 minutes from 15:30 to "
          "16:30 IST a small call and put spread on BTC held to the 17:30 IST expiry; skipped when options are cheap "
          "against the price's recent moves (IV/RV under 0.65).",
    "pp": "Price Action patterns: an automated paper strategy that buys or sells crypto, metal and US stock futures at "
          "a 4-hour close that breaks a double top / bottom or a box with the trend (50 / 200 EMA); a stop, three targets "
          "(part of the trade closed at each, the stop moved up after it) and a 7-day limit close it.",
    "zones": "Zones: discretionary futures trades the trader takes by hand from supply / demand zones on the chart "
             "(market now or at the zone edge), with an ATR stop and three targets; the exits are then automatic.",
    "all": "All strategies together: Daily premium (same-day option premium selling on BTC / ETH), Iron condor and "
           "Gold condor (evening iron condors / butterflies, paper), Twin spreads (two same-day credit spreads at 15:30 IST, "
           "paper), Ladder spreads (same-day credit spreads in steps from 15:30 to 16:30 IST, paper), Price Action patterns "
           "(4-hour futures breakouts with the trend, paper), Zones (discretionary futures trades from chart "
           "zones) and the futures bots (Price Action, SMC, price triggers).",
}

COACH_SYSTEM = (
    "You are a trading performance coach. You read a trader's journal together with the trades and events the "
    "trading platform recorded, find the trader's mistakes and give concrete ways to improve. The trader trades on "
    "Delta Exchange (crypto options and futures). Most trades are opened and closed by automated strategies; the "
    "trader's own decisions are what to judge: closing or changing a strategy's trade by hand, setting stop-loss / "
    "target levels, changing strategy settings, taking discretionary trades, position size, when to intervene and "
    "when not to, and their state of mind.\n"
    "Rules:\n"
    "- Judge the decision and the process, not the outcome: a loss that followed the plan is not a mistake; a win "
    "that broke the plan is.\n"
    "- Every point must come from the data given (trades, events, journal text, mistake tags, ratings). Quote the "
    "numbers: P&L in USD, times in IST, trade ids. No generic trading advice and no market predictions.\n"
    "- A trade closed 'by hand' or by a level the trader set is the trader's decision; 'bot' means the strategy's "
    "own rules closed it. Compare them when the data allows (what the hand closes made against the bot exits).\n"
    "- Be direct and short. Write for the trader ('you'). If the journal says little, say what to record next time.\n"
    "- Answer with JSON only."
)


def _clip(v, n):
    v = " ".join(str(v or "").split())
    return v if len(v) <= n else v[: n - 1] + "…"


def _ist(iso):
    if not iso:
        return None
    return datetime.fromisoformat(iso).astimezone(IST).strftime("%d %b %H:%M IST")


def _labels(tags):
    return [MISTAKE_LABEL.get(t, t) for t in tags or []]


def _trade_brief(t, note=None):
    d = {"trade": t["key"], "strategy": t["strategy"], "symbol": t["symbol"], "structure": t["structure"],
         "mode": t["mode"], "opened": _ist(t["opened_at"]), "closed": _ist(t["closed_at"]), "status": t["status"],
         "closed_by": t["how"], "size": t["size"], "entry_price": t["entry_price"], "credit_per_coin": t.get("credit"),
         "max_profit_usd": t["max_profit"], "max_loss_usd": t["max_loss"], "pnl_usd": t["pnl"],
         "levels_set": t["levels"], "level_hit": t["level_hit"],
         "exits": [{**x, "at": _ist(x["at"])} for x in t.get("exits") or []] or None,
         "platform_note": _clip(t["note"], 300) if t["note"] else None}
    if note:
        d["trader_note"] = _clip(note.get("note"), 600) if note.get("note") else None
        d["trader_mistake_tags"] = _labels(note.get("mistakes")) or None
    return {k: v for k, v in d.items() if v not in (None, [], {})}


def _entry_brief(e):
    if not e:
        return None
    d = {"followed_plan": e["followed_plan"], "discipline_1_to_5": e["discipline"], "emotions": e["emotions"],
         "mistake_tags": _labels(e["mistakes"]), **{k: _clip(e[k], 1500) for k in TEXT_FIELDS if e.get(k)}}
    return {k: v for k, v in d.items() if v not in (None, [], "")}


def _totals_brief(tot):
    """The period totals for the AI: closed and open trades named apart (totals "trades" counts closed trades only)."""
    return {"closed_trades": tot["trades"], "open_trades": tot["open"],
            **{k: v for k, v in tot.items() if k not in ("trades", "open")}}


def _day_brief(r):
    """A summary day row for the AI: closed and open trades named apart (the row's "trades" counts both).
    Counts of 0, empty lists and False are left out."""
    d = {"day": r["day"], "closed_trades": r["trades"] - r["open"], "open_trades": r["open"],
         **{k: v for k, v in r.items() if k not in ("day", "trades", "open")}}
    return {k: v for k, v in d.items() if v not in (None, [], False)}


def _ai_answer(prompt, schema, provider, model):
    provider, key, model = tc._key_and_model(provider, model)
    text, used = tc.ask(provider, key, model, COACH_SYSTEM, prompt, schema)
    try:
        d = json.loads(text[text.find("{"): text.rfind("}") + 1])
    except ValueError:
        raise JournalError("The AI answer was not valid JSON - try again.")
    try:
        d["score"] = max(0, min(10, int(d.get("score") or 0)))
    except (TypeError, ValueError):
        d["score"] = None
    return {**d, "provider": provider, "provider_name": tc.provider_name(provider), "model": used,
            "at": db.now_utc().isoformat()}


def analyse_day(user_id, section, day, provider=None, model=None):
    view = day_view(user_id, section, day)
    entry, rows = view["entry"], view["trades"]
    noted = [t for t in rows if t.get("journal")]
    if not entry and not noted and not view["stats"]["trades"]:
        raise JournalError("Nothing to analyse yet: no trades that day and no journal entry. Write the entry first.")
    first, last = (datetime.strptime(day, "%Y-%m-%d") - timedelta(days=14)).strftime("%Y-%m-%d"), \
        (datetime.strptime(day, "%Y-%m-%d") - timedelta(days=1)).strftime("%Y-%m-%d")
    E = journal_entries
    cond = and_(E.c.user_id == user_id, E.c.day >= first, E.c.day <= last)
    if section != "all":
        cond = and_(cond, E.c.section == section)
    with db.begin() as conn:
        before = conn.execute(select(E.c.day, E.c.section, E.c.mistakes, E.c.discipline, E.c.followed_plan)
                              .where(cond).order_by(E.c.day)).all()
    data = {
        "section": SECTION_TEXT[section],
        "day": f"{day} (IST)",
        "day_numbers": view["stats"],
        "journal_entry": _entry_brief(entry) or "The trader wrote nothing for this day.",
        "other_section_entries_that_day": [{**s, "mistakes": _labels(s["mistakes"])} for s in view.get("sections", [])] or None,
        "trades": [_trade_brief(t, t.get("journal")) for t in rows][:80],
        "events (decision log, manual = done by the trader)": [
            {"at": _ist(e["at"]), "action": e["action"], "text": _clip(e["text"], 300), "manual": e["manual"],
             **({"times": e["times"]} if e["times"] > 1 else {})} for e in view["events"]][:150],
        "previous_14_days_journal": [{"day": b.day, "section": b.section, "mistake_tags": _labels(b.mistakes),
                                      "discipline": b.discipline, "followed_plan": b.followed_plan} for b in before] or None,
    }
    data = {k: v for k, v in data.items() if v is not None}
    prompt = (f"Trading journal for one day.\n\n{json.dumps(data, default=str, ensure_ascii=False)}\n\n"
              "Analyse this day. In 'summary' give two to four sentences on how the day went and the main lesson. "
              "'score' is 0-10 for the trader's discipline and process this day (not the P&L). List the mistakes "
              "(most important first, at most five; an empty list if there were none) with what happened, what it "
              "cost or risked, and a severity; what went well; at most four concrete improvements; and one short "
              "rule to follow tomorrow. Point out when a mistake also appears in the previous 14 days.")
    ai = _ai_answer(prompt, DAY_SCHEMA, provider, model)
    entry = _upsert_entry(user_id, section, day, {"ai": ai})
    return {"ai": ai, "entry": entry}


def review(user_id, section, days, provider=None, model=None):
    s = summary(user_id, section, days)
    if not s["totals"]["days_journaled"] and not s["totals"]["trade_notes"] and not s["totals"]["trades"]:
        raise JournalError(f"Nothing to review in the last {days} days: no trades and no journal entries.")
    first, last = s["first_day"], s["last_day"]
    start, end = _window(first, last)
    rows = [t for t in section_trades(section, start, end) if first <= t["day"] <= last]
    notes = notes_for(user_id, (t["key"] for t in rows))
    E = journal_entries
    cond = and_(E.c.user_id == user_id, E.c.day >= first, E.c.day <= last)
    if section != "all":
        cond = and_(cond, E.c.section == section)
    with db.begin() as conn:
        ents = [_entry_dict(r) for r in conn.execute(select(E).where(cond).order_by(E.c.day.desc()).limit(120)).all()]
    data = {
        "section": SECTION_TEXT[section],
        "period": f"{first} to {last} (IST, {days} days)",
        "totals (pnl, wins, losses and win_rate: closed trades only)": _totals_brief(s["totals"]),
        "days (newest first; pnl, wins, losses and by_hand: closed trades only; a count left out is 0)":
            [_day_brief(r) for r in s["day_rows"]][:120],
        "mistake_tags (days tagged, trades tagged, P&L of those days / trades)": s["mistakes"],
        "emotions vs P&L": s["emotions"],
        "followed the plan vs P&L": s["plan"],
        "discipline rating vs P&L": s["discipline"],
        "how trades were closed (bot = strategy rules, hand = the trader, level = a level the trader set)": s["exits"],
        "journal entries (newest first)": [{"day": e["day"], "section": e["section"], **_entry_brief(e),
                                            **({"ai_day_summary": _clip(e["ai"].get("summary"), 300)} if e.get("ai") else {})}
                                           for e in ents],
        "trades with the trader's notes": [_trade_brief(t, notes[t["key"]]) for t in rows if t["key"] in notes][:80],
        "hand-closed trades": [_trade_brief(t) for t in rows if t["how"] == "hand" and t["key"] not in notes][:40] or None,
    }
    data = {k: v for k, v in data.items() if v is not None}
    prompt = (f"Trading journal and results for a period.\n\n{json.dumps(data, default=str, ensure_ascii=False)}\n\n"
              "Review this period. Open trades are still running and have no P&L yet. "
              "Find the mistakes that keep coming back (in tags, notes, hand closes, settings "
              "changes, emotions or ratings), how often each happened and what it cost in USD where the numbers "
              "show it, the pattern behind it (when, after what, in which mood) and the fix. 'score' is 0-10 for "
              "the trader's discipline and process over the period. Give improvements in priority order, each with "
              "how to do it and how to measure it in the next period; strengths to keep; at most five short rules "
              "to add to the trading plan; and one focus for the next period.")
    ai = _ai_answer(prompt, REVIEW_SCHEMA, provider, model)
    R = journal_reviews
    stats = {k: s[k] for k in ("totals", "mistakes", "emotions", "plan", "discipline", "exits")}
    with db.begin() as conn:
        rid = conn.execute(insert(R).values(user_id=user_id, section=section, start_day=first, end_day=last, ai=ai,
                                            stats=stats, created_at=db.now_utc())).inserted_primary_key[0]
        old = conn.execute(select(R.c.id).where(R.c.user_id == user_id, R.c.section == section)
                           .order_by(R.c.created_at.desc()).offset(KEEP_REVIEWS)).scalars().all()
        if old:
            conn.execute(delete(R).where(R.c.id.in_(old)))
        row = conn.execute(select(R).where(R.c.id == rid)).first()
    return _review_dict(row)


def delete_review(user_id, review_id):
    R = journal_reviews
    with db.begin() as conn:
        n = conn.execute(delete(R).where(R.c.id == review_id, R.c.user_id == user_id)).rowcount
    if not n:
        raise NotFound(f"Review #{review_id} not found")
    return {"ok": True}
