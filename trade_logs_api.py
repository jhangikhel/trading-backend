"""Trade log: only the decision-log rows about trades, in plain words.

    GET /trading/trade-log/page   paged / sorted / filtered (any signed-in user)

What it shows (from the `decisions` table):
  - futures entries (paper / live / from a price trigger) and every exit:
    targets, partials, stop-loss / trailing stop, time exit, manual close,
    kill switch
  - failures with the reason: Delta order errors, data-fetch failures,
    a stop that could not be moved, failed price triggers
  - skipped signals and why (risk limits, position already open, price past
    the stop / T1, ...)
  - price triggers created / fired / failed / cancelled
  - option orders, option trigger fills / failures, option exits and expiries

Every row gets an `outcome` (executed / failed / skipped / info), a `kind`
(entry / exit / trigger / option / system), an `instrument` (futures /
options) and a short `title`; the full text stays in `reason`. The CASE
expressions run in SQL so the outcome / kind filters page on the server.

Not under /logs, which is admin-only (auth.ADMIN_GET_PREFIXES): the trade log
is for every signed-in user.
"""
from dataclasses import replace

from fastapi import APIRouter, Depends, Query
from sqlalchemy import case, func, literal, or_

import db
from db import decisions
from listing import Col, GridParams, grid_params, query_table, time_range_bar

router = APIRouter(tags=["tables"])

a = decisions.c.action

_FAILED = or_(a.in_(("ERROR", "TRIGGER_FAILED", "OPTION_TRIGGER_FAILED")), a.like("%\\_FAILED", escape="\\"))
_SKIPPED = a.in_(("SKIP", "TRADE_NOW_SKIPPED"))
_INFO = a.in_(("TRIGGER_CREATED", "TRIGGER_CANCELLED", "OPTION_TRIGGER_CREATED", "TRADE_NOW_REQUESTED"))
_EXECUTED = or_(
    a.in_(("PAPER_ENTRY", "LIVE_ENTRY", "TRIGGER_ENTRY", "OPTION_BUY", "OPTION_SELL", "OPTION_TRIGGER_FIRED",
           "OPTION_EXPIRED", "KILL_SWITCH", "KILL_SWITCH_OPTIONS", "OPTION_CONDOR_OPENED", "TRADE_NOW_DONE")),
    a.like("CLOSE\\_%", escape="\\"), a.like("PARTIAL\\_%", escape="\\"), a.like("OPTION\\_EXIT\\_%", escape="\\"),
    a.like("LOCK\\_%", escape="\\"),  # profit lock: stop moved into profit
)

OUTCOME = case((_FAILED, literal("failed")), (_SKIPPED, literal("skipped")), (_INFO, literal("info")),
               (_EXECUTED, literal("executed")), else_=None)

_IS_OPTION = or_(a.like("OPTION\\_%", escape="\\"), a == "KILL_SWITCH_OPTIONS")
INSTRUMENT = case((_IS_OPTION, literal("options")), else_=literal("futures"))

KIND = case(
    (decisions.c.symbol.in_(("ALL", "SYSTEM")), literal("system")),
    (a.like("%TRIGGER%"), literal("trigger")),
    (or_(a.like("CLOSE\\_%", escape="\\"), a.like("PARTIAL\\_%", escape="\\"), a.like("LOCK\\_%", escape="\\"),
         a.like("OPTION\\_EXIT\\_%", escape="\\"), a == "OPTION_EXPIRED"), literal("exit")),
    (a.in_(("OPTION_BUY", "OPTION_SELL", "OPTION_CONDOR_OPENED", "OPTION_CONDOR_FAILED")), literal("option")),
    else_=literal("entry"),
)

COLUMNS = {
    "id": Col(decisions.c.id, "number"),
    "ts": Col(decisions.c.ts, "time"),
    "symbol": Col(decisions.c.symbol),
    "strategy": Col(decisions.c.strategy),
    "action": Col(decisions.c.action),
    "reason": Col(decisions.c.reason),
    "outcome": Col(OUTCOME),
    "kind": Col(KIND),
    "instrument": Col(INSTRUMENT),
}

_EXIT_WHY = {
    "T1": "target T1", "T2": "target T2", "T3": "target T3", "SL": "stop-loss", "BE_STOP": "break-even stop",
    "T1_STOP": "trailing stop (at T1)", "TIME": "max holding time", "MANUAL": "manual close",
    "KILL_SWITCH": "kill switch", "STOP_MOVE_FAILED": "stop could not be moved",
    "LOCK_STOP": "profit-lock stop", "TRAIL_STOP": "trailing stop (ATR)",
}

_TITLES = {
    "PAPER_ENTRY": "Paper trade opened",
    "LIVE_ENTRY": "Live order filled - trade opened",
    "TRIGGER_ENTRY": "Price trigger fired - trade opened",
    "SKIP": "Signal skipped",
    "ERROR": "Failed",
    "TRIGGER_CREATED": "Price trigger created",
    "TRIGGER_CANCELLED": "Price trigger cancelled",
    "TRIGGER_FAILED": "Price trigger failed",
    "OPTION_BUY": "Option bought",
    "OPTION_SELL": "Option sold",
    "OPTION_TRIGGER_CREATED": "Option trigger created",
    "OPTION_TRIGGER_FIRED": "Option trigger filled",
    "OPTION_TRIGGER_FAILED": "Option trigger failed",
    "OPTION_EXPIRED": "Option expired",
    "OPTION_CONDOR_OPENED": "Iron condor opened",
    "OPTION_CONDOR_FAILED": "Iron condor not opened",
    "KILL_SWITCH": "Kill switch - everything closed",
    "KILL_SWITCH_OPTIONS": "Kill switch - options closed",
    "CLOSE_STOP_MOVE_FAILED": "Stop could not be moved",
    "LOCK_PROFIT_LOCK": "Profit locked - stop moved into profit",
    "TRAIL_ATR": "Trailing stop moved (ATR, after T1)",
    "TRADE_NOW_REQUESTED": "Trade now pressed (Next trades)",
    "TRADE_NOW_DONE": "Trade now - trade opened",
    "TRADE_NOW_SKIPPED": "Trade now - not opened",
    "TRADE_NOW_FAILED": "Trade now failed",
}


def title_for(action):
    if action in _TITLES:
        return _TITLES[action]
    for prefix, text in (("CLOSE_", "Closed"), ("PARTIAL_", "Partly closed"), ("OPTION_EXIT_", "Option sold")):
        if action.startswith(prefix):
            why = action[len(prefix):]
            return f"{text}: {_EXIT_WHY.get(why, why.replace('_', ' ').lower())}"
    return action.replace("_", " ").capitalize()


def _error_title(reason):
    """ERROR rows: "Live order failed: <Delta error>" -> "Live order failed"."""
    head = (reason or "").split(":", 1)[0].strip()
    return head if 0 < len(head) <= 40 and head != reason else "Failed"


def _mode(action, reason):
    if action == "LIVE_ENTRY" or (reason or "").startswith("LIVE"):
        return "live"
    if action == "PAPER_ENTRY" or (reason or "").startswith("PAPER"):
        return "paper"
    return None


def _row(r):
    d = dict(r._mapping)
    details = d.pop("details", None) or {}
    pnl = details.get("pnl") if isinstance(details, dict) else None
    return {
        "id": d["id"],
        "ts": db.iso(d["ts"]),
        "symbol": d["symbol"],
        "strategy": d.get("strategy"),
        "action": d["action"],
        "title": _error_title(d["reason"]) if d["action"] == "ERROR" else title_for(d["action"]),
        "reason": d["reason"],
        "outcome": d["outcome"],
        "kind": d["kind"],
        "instrument": d["instrument"],
        "mode": _mode(d["action"], d["reason"]),
        "pnl": float(pnl) if isinstance(pnl, (int, float)) else None,
    }


def _table():
    """query_table runs select(table): a subquery of the decisions columns plus
    the computed outcome / kind / instrument, trade rows only."""
    return (decisions.select()
            .add_columns(OUTCOME.label("outcome"), KIND.label("kind"), INSTRUMENT.label("instrument"))
            .where(OUTCOME.is_not(None))
            .subquery("trade_log"))


@router.get("/trading/trade-log/page", summary="Trade log: entries, exits, failures and skips (paged)")
def trade_log_page(p: GridParams = Depends(grid_params),
                   outcome: str | None = Query(None, pattern="^(executed|failed|skipped|info)$",
                                               description="The page's outcome tab (omit for all)")):
    """`counts` per outcome cover every other filter but not the tab itself,
    so each tab can show its own count."""
    t = _table()
    c = t.c
    cols = {name: Col(c[name], col.kind) for name, col in COLUMNS.items()}
    eq = lambda e: (lambda v: e == v)  # noqa: E731
    bar = {"symbol": eq(c.symbol), "kind": eq(c.kind), "instrument": eq(c.instrument),
           "strategy": eq(c.strategy), **time_range_bar(c.ts)}
    one = lambda o: func.coalesce(func.sum(case((c.outcome == o, 1), else_=0)), 0)  # noqa: E731
    counts = {o: one(o) for o in ("executed", "failed", "skipped", "info")}
    common = dict(search=("reason", "symbol", "action"), bar=bar, default_sort="id", row=_row)
    out = query_table(t, p, cols, base_where=(c.outcome == outcome) if outcome else None,
                      aggregates=None if outcome else counts, **common)
    if outcome:
        out["aggregates"] = query_table(t, replace(p, page=0, page_size=1), cols, aggregates=counts,
                                        **common)["aggregates"]
    out["counts"] = {k: int(v) for k, v in out.pop("aggregates").items()}
    return out
