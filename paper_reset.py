"""
Paper account reset (Settings -> Risk management -> Paper account): delete every paper trade and set the
paper starting balance back to $1,000.

  GET  /trading/paper-reset   what a reset would delete (counts per kind), what it keeps, and whether a
                              paper strategy is placing a trade right now          - any signed-in user
  POST /trading/paper-reset   do it; body {"confirm": "RESET"}                      - admin (auth middleware)

Real money is never touched:
  - every delete is filtered to paper rows: trades.is_paper, mode == "paper" on the option, trigger, condor,
    Daily premium, Iron condor, Gold condor, Twin spreads, Ladder spreads and Price Action patterns tables, and futures positions whose order_ids say paper
    (a position with no order_ids can't be told apart and is kept, listed as unknown);
  - nothing is sent to Delta Exchange: paper trades never had orders there;
  - live rows, the credentials, the trading modes and every strategy setting stay as they are. The only
    setting changed is paper_starting_equity (to 1000).
Kept as well: the app log, the decision log, the journal and the backtests. The reset itself is logged.

What goes, in one transaction: paper futures trades and open paper futures positions; paper option
positions and their fills; paper price triggers, option triggers and option exit plans; paper condors
(Condor manager) and their events; paper Daily premium (same-day, Overnight, Trend 21:30), Iron condor,
Gold condor, Twin spreads and Ladder spreads trades with their SL / target settings (trade_controls);
paper Price Action patterns trades.

Refused (409) while a paper strategy is inside its entry window: each one enters once per slot, and the
slot's own row is what stops a second entry, so deleting it then would open the trade again.
A strategy manager that read an open paper trade just before the delete may still book its close a moment
later: the same deletes run again 5 s and 30 s after the reset, for rows opened before it.
"""
import threading
import time
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import delete, func, select

import app_logger
import auth
import contracts
import db
from db import (ai_trades, dp_trades, gc_trades, ic_trades, ls_trades, option_condor_events, option_condors, option_exit_plans,
                option_fills, option_positions, option_triggers, positions, pp_trades, price_triggers, risk_config,
                trade_controls, trades, ts_trades)

router = APIRouter(prefix="/trading/paper-reset", tags=["trading"])

RESET_TO = 1000.0
CONFIRM = "RESET"
RESWEEP_AFTER = (5, 30)         # seconds after the reset: delete what a manager booked during it
_lock = threading.Lock()        # one reset at a time

STRATEGY_TABLES = (("dp", dp_trades, "Daily premium trades"), ("ic", ic_trades, "Iron condor trades"),
                   ("gc", gc_trades, "Gold condor trades"), ("ts", ts_trades, "Twin spreads trades"),
                   ("ls", ls_trades, "Ladder spreads trades"),
                   ("pp", pp_trades, "Price Action patterns trades"))
OPEN_TRADE = ("open", "opening", "stop_hedge", "tracking")
ACTIVE_TRIGGER = ("active", "executing", "pending")


# ---------------------------------------------------------------- what is paper
def _paper_positions(conn, before=None):
    """[(symbol, opened_at)] of the paper futures positions, and the symbols with no order_ids (unknown)."""
    paper, unknown = [], []
    for r in conn.execute(select(positions.c.symbol, positions.c.opened_at, positions.c.order_ids)).all():
        kind = contracts.is_paper_position(r.order_ids)
        if kind is None:
            unknown.append(r.symbol)
        elif kind and (before is None or (r.opened_at and r.opened_at < before)):
            paper.append((r.symbol, r.opened_at))
    return paper, unknown


def _since(col, before):
    return [] if before is None else [col < before]


def _plan(conn, before=None):
    """Every paper row a reset deletes, as {kind: [ids]} (positions: [(symbol, opened_at)]).
    before: only rows opened / created before it (the follow-up sweeps)."""
    ids = lambda q: [r[0] for r in conn.execute(q).all()]
    out = {}
    out["trades"] = ids(select(trades.c.id).where(trades.c.is_paper.is_(True), *_since(trades.c.opened_at, before)))
    out["positions"], _ = _paper_positions(conn, before)
    out["option_positions"] = ids(select(option_positions.c.id).where(
        option_positions.c.mode == "paper", *_since(option_positions.c.opened_at, before)))
    fills = ids(select(option_fills.c.id).where(option_fills.c.position_id.in_(out["option_positions"]))) \
        if out["option_positions"] else []
    # paper fills whose position is gone (booked by a manager while the reset ran)
    orphans = ids(select(option_fills.c.id).where(
        option_fills.c.mode == "paper",
        ~option_fills.c.position_id.in_(select(option_positions.c.id))))
    out["option_fills"] = sorted(set(fills) | set(orphans))
    out["price_triggers"] = ids(select(price_triggers.c.id).where(
        price_triggers.c.mode == "paper", *_since(price_triggers.c.created_at, before)))
    out["option_triggers"] = ids(select(option_triggers.c.id).where(
        option_triggers.c.mode == "paper", *_since(option_triggers.c.created_at, before)))
    out["option_exit_plans"] = ids(select(option_exit_plans.c.id).where(
        option_exit_plans.c.mode == "paper", *_since(option_exit_plans.c.created_at, before)))
    out["option_condors"] = ids(select(option_condors.c.id).where(
        option_condors.c.mode == "paper", *_since(option_condors.c.created_at, before)))
    out["option_condor_events"] = ids(select(option_condor_events.c.id).where(
        option_condor_events.c.condor_id.in_(out["option_condors"]))) if out["option_condors"] else []
    controls = []
    for kind, table, _label in STRATEGY_TABLES:
        out[table.name] = ids(select(table.c.id).where(table.c.mode == "paper", *_since(table.c.opened_at, before)))
        if out[table.name]:
            controls += ids(select(trade_controls.c.id).where(
                trade_controls.c.kind == kind, trade_controls.c.trade_id.in_(out[table.name])))
    out["trade_controls"] = controls
    out["ai_trades"] = ids(select(ai_trades.c.id).where(ai_trades.c.mode == "paper",
                                                        *_since(ai_trades.c.opened_at, before)))
    return out


def _chunks(xs, n=500):
    for i in range(0, len(xs), n):
        yield xs[i:i + n]


def _delete(conn, plan):
    """Delete the planned rows, children first. Every statement is also filtered to paper again."""
    for chunk in _chunks(plan["trade_controls"]):
        conn.execute(delete(trade_controls).where(trade_controls.c.id.in_(chunk)))
    for chunk in _chunks(plan["option_condor_events"]):
        conn.execute(delete(option_condor_events).where(option_condor_events.c.id.in_(chunk)))
    for chunk in _chunks(plan["option_fills"]):
        conn.execute(delete(option_fills).where(option_fills.c.id.in_(chunk), option_fills.c.mode == "paper"))
    for name, table in (("option_exit_plans", option_exit_plans), ("option_triggers", option_triggers),
                        ("price_triggers", price_triggers), ("option_condors", option_condors),
                        ("option_positions", option_positions), ("dp_trades", dp_trades),
                        ("ic_trades", ic_trades), ("gc_trades", gc_trades), ("ts_trades", ts_trades),
                        ("ls_trades", ls_trades), ("pp_trades", pp_trades),
                        ("ai_trades", ai_trades)):
        for chunk in _chunks(plan[name]):
            conn.execute(delete(table).where(table.c.id.in_(chunk), table.c.mode == "paper"))
    for chunk in _chunks(plan["trades"]):
        conn.execute(delete(trades).where(trades.c.id.in_(chunk), trades.c.is_paper.is_(True)))
    gone = 0
    for symbol, opened_at in plan["positions"]:
        # the same position only: a live one opened on this symbol meanwhile has another opened_at
        row = conn.execute(select(positions.c.order_ids, positions.c.opened_at)
                           .where(positions.c.symbol == symbol)).first()
        if row and row.opened_at == opened_at and contracts.is_paper_position(row.order_ids) is True:
            gone += conn.execute(delete(positions).where(positions.c.symbol == symbol,
                                                         positions.c.opened_at == opened_at)).rowcount
    return gone


def _set_start(conn):
    done = conn.execute(risk_config.update().where(risk_config.c.config_key == "paper_starting_equity")
                        .values(config_value=RESET_TO, updated_at=db.now_utc())).rowcount
    if not done:
        conn.execute(risk_config.insert().values(config_key="paper_starting_equity", config_value=RESET_TO))


def _forget(plan):
    """Drop the deleted ids from the in-memory caches of the strategy managers and checks."""
    trade_ids = {"dp_trades": set(plan["dp_trades"]), "ic_trades": set(plan["ic_trades"]),
                 "gc_trades": set(plan["gc_trades"])}
    pos_ids = set(plan["option_positions"])
    try:
        import iron_condor_paper as icp
        for tid in trade_ids["ic_trades"]:
            icp.SECTION._checked.pop(tid, None)
    except Exception:
        pass
    try:
        import gold_condor_paper as gcp
        for tid in trade_ids["gc_trades"]:
            gcp.SECTION._checked.pop(tid, None)
    except Exception:
        pass
    try:
        import daily_premium_trend21 as dpt
        for tid in trade_ids["dp_trades"]:
            dpt._checked.pop(tid, None)
    except Exception:
        pass
    try:
        import twin_spreads as ts
        for tid in plan.get("ts_trades") or []:
            ts._settle_try.pop(tid, None)
    except Exception:
        pass
    try:
        import ladder_spreads as ls
        for tid in plan.get("ls_trades") or []:
            ls._settle_try.pop(tid, None)
    except Exception:
        pass
    try:
        import pattern_trades as pp
        for tid in plan.get("pp_trades") or []:
            pp._state.pop(tid, None)
    except Exception:
        pass
    try:
        import options_trading as ot
        for pid in pos_ids:
            ot._settle_asked.pop(pid, None)
    except Exception:
        pass
    try:
        import liq_guard
        liq_guard._option_checked.difference_update(pos_ids)
    except Exception:
        pass


# ---------------------------------------------------------------- entry windows
def entry_windows(now=None):
    """[{strategy, until}] for each paper strategy inside its entry window now (today's or yesterday's slot)."""
    now = now or datetime.now(timezone.utc)
    out = []

    def check(name, start, minutes):
        for t in (start, start - timedelta(days=1)):
            end = t + timedelta(minutes=minutes)
            if t <= now < end:
                out.append({"strategy": name, "until": db.iso(end)})
                return True
        return False

    day0 = now.replace(hour=0, minute=0, second=0, microsecond=0)
    try:
        import daily_premium as dp
        s = dp.get_settings()
        if s.get("enabled") and s.get("mode") == "paper":
            any(check("Daily premium", day0 + timedelta(hours=h), dp.ENTRY_WINDOW_MIN) for h in dp._hours(s))
    except Exception as e:
        out.append({"strategy": "Daily premium", "until": None, "error": str(e)})
    try:
        import daily_premium_overnight as dpo
        if dpo.get_settings().get("enabled"):
            any(check("DP Overnight", t, dpo.WINDOW_MIN) for t in dpo._entry_times(now))
    except Exception as e:
        out.append({"strategy": "DP Overnight", "until": None, "error": str(e)})
    try:
        import daily_premium_trend21 as dpt
        if dpt.get_settings().get("enabled"):
            check("DP Trend 21:30", day0 + timedelta(hours=dpt.ENTRY_HOUR), dpt.WINDOW_MIN)
    except Exception as e:
        out.append({"strategy": "DP Trend 21:30", "until": None, "error": str(e)})
    try:
        import iron_condor_paper as icp
        import gold_condor_paper as gcp
        for sec in (icp.SECTION, gcp.SECTION):
            try:
                s = sec.get_settings()
                if s.get("enabled"):
                    check(sec.title, icp.entry_start(s, now), icp.WINDOW_MIN)
            except Exception as e:
                out.append({"strategy": sec.title, "until": None, "error": str(e)})
    except Exception as e:
        out.append({"strategy": "Iron condor / Gold condor", "until": None, "error": str(e)})
    try:
        import twin_spreads as ts
        if ts.get_settings().get("enabled"):
            check("Twin spreads", day0 + timedelta(hours=ts.ENTRY_HOUR), ts.WINDOW_MIN)
    except Exception as e:
        out.append({"strategy": "Twin spreads", "until": None, "error": str(e)})
    try:
        import ladder_spreads as ls
        s = ls.get_settings()
        if s.get("enabled"):                       # five entries a day: the one whose window is open now
            wait = {}
            for u in ls.lb.COINS:
                for m in ls.entries(u, s):
                    wait[m] = max([wait.get(m, 0)] + [ls.WAITS[k[0]][1] for k in ls.spreads_at(u, m, s)])
            any(check("Ladder spreads", day0 + timedelta(minutes=m), w) for m, w in sorted(wait.items(), reverse=True))
    except Exception as e:
        out.append({"strategy": "Ladder spreads", "until": None, "error": str(e)})
    try:
        import pattern_trades as pp
        if pp.get_settings().get("enabled"):       # a 4H close whose entries are being decided
            T = pp.next_check(now.timestamp())
            check(pp.NAME, datetime.fromtimestamp(T, timezone.utc), pp.WINDOW_S // 60)
    except Exception as e:
        out.append({"strategy": "Price Action patterns", "until": None, "error": str(e)})
    return out


def _window_text(b):
    if not b.get("until"):
        return f"{b['strategy']} (its settings couldn't be read)"
    end = datetime.fromisoformat(b["until"])
    ist = end + timedelta(hours=5, minutes=30)
    return f"{b['strategy']} until {end:%H:%M} UTC ({ist:%H:%M} IST)"


# ---------------------------------------------------------------- counts
LABELS = (
    ("trades", "Closed futures trades"),
    ("positions", "Open futures positions"),
    ("option_positions", "Option positions"),
    ("option_fills", "Option fills"),
    ("price_triggers", "Price triggers"),
    ("option_triggers", "Option triggers"),
    ("option_exit_plans", "Option exit plans"),
    ("option_condors", "Condor manager condors"),
    ("option_condor_events", "Condor manager events"),
    ("dp_trades", "Daily premium trades (same-day, Overnight, Trend 21:30)"),
    ("ic_trades", "Iron condor trades"),
    ("gc_trades", "Gold condor trades"),
    ("ts_trades", "Twin spreads trades"),
    ("ls_trades", "Ladder spreads trades"),
    ("pp_trades", "Price Action patterns trades"),
    ("ai_trades", "Ask AI option trades"),
    ("trade_controls", "Trade SL / target settings"),
)


def _open_counts(conn, plan):
    """How many of the planned rows are open / waiting (shown next to the count)."""
    def n(table, ids, where):
        if not ids:
            return 0
        return sum(conn.execute(select(func.count()).select_from(table).where(table.c.id.in_(c), where)).scalar()
                   for c in _chunks(ids))
    return {
        "positions": len(plan["positions"]),
        "option_positions": n(option_positions, plan["option_positions"], option_positions.c.status == "open"),
        "price_triggers": n(price_triggers, plan["price_triggers"], price_triggers.c.status.in_(ACTIVE_TRIGGER)),
        "option_triggers": n(option_triggers, plan["option_triggers"], option_triggers.c.status.in_(ACTIVE_TRIGGER)),
        "option_exit_plans": n(option_exit_plans, plan["option_exit_plans"],
                               option_exit_plans.c.status.in_(("pending", "active"))),
        "option_condors": n(option_condors, plan["option_condors"], option_condors.c.status == "open"),
        "dp_trades": n(dp_trades, plan["dp_trades"], dp_trades.c.status.in_(OPEN_TRADE)),
        "ic_trades": n(ic_trades, plan["ic_trades"], ic_trades.c.status.in_(OPEN_TRADE)),
        "gc_trades": n(gc_trades, plan["gc_trades"], gc_trades.c.status.in_(OPEN_TRADE)),
        "ts_trades": n(ts_trades, plan["ts_trades"], ts_trades.c.status.in_(OPEN_TRADE)),
        "ls_trades": n(ls_trades, plan["ls_trades"], ls_trades.c.status.in_(OPEN_TRADE)),
        "pp_trades": n(pp_trades, plan["pp_trades"], pp_trades.c.status.in_(OPEN_TRADE)),
        "ai_trades": n(ai_trades, plan["ai_trades"], ai_trades.c.status.in_(("open", "opening", "closing"))),
    }


def _live_kept(conn):
    """Real-money rows the reset leaves alone (shown so the admin can see they stay)."""
    c = lambda q: int(conn.execute(q).scalar() or 0)
    live = {
        "Futures trades": c(select(func.count()).select_from(trades).where(trades.c.is_paper.is_(False))),
        "Option positions": c(select(func.count()).select_from(option_positions)
                              .where(option_positions.c.mode != "paper")),
        "Daily premium trades": c(select(func.count()).select_from(dp_trades).where(dp_trades.c.mode != "paper")),
        "Price triggers": c(select(func.count()).select_from(price_triggers).where(price_triggers.c.mode != "paper")),
        "Option triggers": c(select(func.count()).select_from(option_triggers)
                             .where(option_triggers.c.mode != "paper")),
        "Condor manager condors": c(select(func.count()).select_from(option_condors)
                                    .where(option_condors.c.mode != "paper")),
        "Ask AI option trades": c(select(func.count()).select_from(ai_trades).where(ai_trades.c.mode != "paper")),
    }
    live["Open futures positions"] = sum(
        1 for r in conn.execute(select(positions.c.order_ids)).all()
        if contracts.is_paper_position(r.order_ids) is False)
    return {k: v for k, v in live.items() if v}


def _balance():
    try:
        from trading_api import paper_balance
        b = paper_balance()
        return {"starting": b.get("starting"), "equity": b.get("equity")}
    except Exception as e:
        return {"error": str(e)}


def preview():
    with db.begin() as conn:
        plan = _plan(conn)
        opened = _open_counts(conn, plan)
        _, unknown = _paper_positions(conn)
        live = _live_kept(conn)
    items = [{"key": k, "label": label, "count": len(plan[k]), "open": opened.get(k, 0)} for k, label in LABELS]
    return {"reset_to": RESET_TO, "balance": _balance(), "deletes": items,
            "total": sum(i["count"] for i in items), "live_kept": live,
            "unknown_positions": unknown, "blocked": entry_windows(), "running": _lock.locked(),
            "confirm_word": CONFIRM}


# ---------------------------------------------------------------- reset
def reset(by=None):
    """Delete every paper row and set the paper start to RESET_TO. Raises HTTPException 409 if a paper
    strategy is in its entry window or another reset is running."""
    if not _lock.acquire(blocking=False):
        raise HTTPException(409, "A paper reset is already running.")
    try:
        blocked = entry_windows()
        if blocked:
            raise HTTPException(409, "Not now: a paper strategy is placing its trade - "
                                     f"{'; '.join(_window_text(b) for b in blocked)}. Try again after that.")
        reset_at = db.now_utc()
        with db.begin() as conn:
            plan = _plan(conn)
            gone = _delete(conn, plan)
            _set_start(conn)
        _forget(plan)
        counts = {k: len(plan[k]) for k, _ in LABELS}
        counts["positions"] = gone
        total = sum(counts.values())
        detail = ", ".join(f"{n} {label.lower()}" for (k, label) in LABELS if (n := counts[k]))
        app_logger.log_info("paper_reset", f"User '{by or '?'}' reset the paper account to ${RESET_TO:,.0f}: "
                            f"deleted {total} paper row(s){': ' + detail if detail else ''}. Live rows kept.",
                            {"by": by, "reset_to": RESET_TO, "deleted": counts, "at": db.iso(reset_at)})
        threading.Thread(target=_resweep, args=(reset_at,), name="paper-reset-sweep", daemon=True).start()
        return {"ok": True, "reset_to": RESET_TO, "reset_at": db.iso(reset_at), "deleted": counts,
                "total": total, "balance": _balance()}
    finally:
        _lock.release()


def _resweep(reset_at):
    """Delete paper rows opened before the reset that a manager wrote while it ran (a close it had started)."""
    waited = 0
    for at in RESWEEP_AFTER:
        time.sleep(max(0, at - waited))
        waited = at
        try:
            with _lock:
                with db.begin() as conn:
                    plan = _plan(conn, before=reset_at)
                    gone = _delete(conn, plan)
                _forget(plan)
            n = sum(len(v) for k, v in plan.items() if k != "positions") + gone
            if n:
                app_logger.log_info("paper_reset", f"Paper reset follow-up: deleted {n} more paper row(s) "
                                    "booked while the reset ran.", {k: len(v) for k, v in plan.items() if v})
        except Exception as e:
            app_logger.log_warning("paper_reset", f"Paper reset follow-up sweep failed: {e}")


# ---------------------------------------------------------------- endpoints
class ResetIn(BaseModel):
    confirm: str = ""


@router.get("", summary="What a paper reset would delete (paper rows only) and what it keeps")
def get_preview():
    return preview()


@router.post("", summary="Delete every paper trade and set the paper starting balance to $1,000 (admins; "
                         "body {confirm: 'RESET'}). Live rows and Delta Exchange are never touched.")
def post_reset(body: ResetIn, user: dict = Depends(auth.current_user)):
    if (user or {}).get("role") != "admin":
        raise HTTPException(403, "Admin role required for this action.")
    if (body.confirm or "").strip() != CONFIRM:
        raise HTTPException(400, f'Type {CONFIRM} to confirm the paper reset.')
    return reset(by=(user or {}).get("username"))
