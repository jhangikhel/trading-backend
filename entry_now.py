"""Next trades -> Trade now: take a strategy's next scheduled entry early, on one coin.

Open trades -> Next trades prices each strategy's next entry at live prices (its preview route) and shows
"Would trade now" when it passes. Trade now (admins, POST /trading/upcoming-trades/trade-now) stores a request
here; it does not trade. The strategy's own loop takes it on its next pass (every 15 s), under the loop's own lock,
so it never races the scheduled entry:
  * the same checks as the scheduled entry (on/off, the coin, already taken, no-trade weekday, trades per day,
    one trade per coin, the losing-streak pause, then the strategy's plan and its filters) at the prices of that
    pass - the preview's prices, not the entry candle's. Anything that fails: nothing is opened, the reason is kept
    on the request, and the scheduled entry still runs as usual;
  * the trade is recorded as that scheduled entry (its trade day and entry hour), so the loop does not take the
    entry again at its time. Daily premium only: when the option sold now is not the entry's (between the day's
    last entry and 45 minutes before 12:00 UTC the preview prices today's option, the next entry tomorrow's), it
    is an extra trade of today and the next entry still runs;
  * in the strategy's own mode: paper, or live (real Delta orders: Daily premium and the options strategies
    switched to live on Strategy control - DP Overnight, DP Trend 21:30, Iron condor, Gold condor, Twin spreads). The mode
    confirmed when it was pressed must still be the strategy's, or nothing is opened.
A request no loop took within TIMEOUT_S (the API down or the strategy's loop not running) is dropped as expired.
Trades it opened are ordinary trades of the strategy (managed, stopped and settled as usual); their note starts
with "Trade now", and the backtest never has them (they are taken at a time the rules don't trade).

Each strategy module calls process({key: handler}) from its loop; a handler(row, now, age) returns
(status, message, trade_ids) with status done / skipped / failed, or raises Retry (a price not out yet, a check
still being worked out) to be called again on the next pass, until WAIT_S.
"""
import traceback
from datetime import datetime, timezone

from sqlalchemy import select, update

import app_logger
import db
import risk_manager as rm
from db import entry_now_requests as R

TIMEOUT_S = 180          # a request still pending this long is dropped (no loop took it)
WAIT_S = 120             # a Retry is tried again on every pass this long, then the request ends with its reason
NAMES = {"dp": "Daily premium", "ic": "Iron condor", "fly": "Iron butterfly", "gc": "Gold condor",
         "overnight": "DP Overnight", "trend2130": "DP Trend 21:30", "ts": "Twin spreads",
         "ls": "Ladder spreads"}
DECISION_STRATEGY = {"dp": "daily_premium", "overnight": "daily_premium", "trend2130": "daily_premium",
                     "ic": "iron_condor", "fly": "iron_condor", "gc": "gold_condor", "ts": "twin_spreads",
                     "ls": "ladder_spreads"}
FINAL = ("done", "skipped", "failed", "expired")


class Retry(Exception):
    """Not now (a price not out yet, a check still being worked out): tried again on the next pass."""


def _utc(d):
    return d.replace(tzinfo=timezone.utc) if d is not None and d.tzinfo is None else d


def view(r):
    if r is None:
        return None
    return {"id": r.id, "strategy": r.strategy, "name": NAMES.get(r.strategy, r.strategy), "underlying": r.underlying,
            "entry": db.iso(_utc(r.entry)), "mode": r.mode, "status": r.status, "message": r.message,
            "trade_ids": r.trade_ids or [], "requested_by": r.requested_by,
            "requested_at": db.iso(_utc(r.requested_at)), "done_at": db.iso(_utc(r.done_at)) if r.done_at else None}


def get(rid):
    with db.begin() as conn:
        return view(conn.execute(select(R).where(R.c.id == int(rid))).first())


def latest(strategy, u, entry):
    """The newest request for that entry on that coin (shown on Next trades), or None."""
    with db.begin() as conn:
        return view(conn.execute(select(R).where(R.c.strategy == strategy, R.c.underlying == u, R.c.entry == entry)
                                 .order_by(R.c.id.desc()).limit(1)).first())


def latest_for(entries):
    """{(strategy, coin, entry): newest request} for many entries at once (upcoming_api)."""
    keys = {(k, u, _utc(e)) for k, u, e in entries}
    if not keys:
        return {}
    since = min(e for _, _, e in keys)
    out = {}
    with db.begin() as conn:
        for r in conn.execute(select(R).where(R.c.entry >= since).order_by(R.c.id)).all():
            k = (r.strategy, r.underlying, _utc(r.entry))
            if k in keys:
                out[k] = view(r)
    return out


def request(strategy, u, entry, mode, by=None):
    """Store a request (the caller has checked it is the strategy's next entry, due on that coin). ValueError when
    one is already waiting for that coin."""
    entry = _utc(entry)
    with db.begin() as conn:
        busy = conn.execute(select(R.c.id).where(R.c.strategy == strategy, R.c.underlying == u,
                                                 R.c.status == "pending")).first()
        if busy is not None:
            raise ValueError(f"A Trade now for {NAMES.get(strategy, strategy)} {u} is already waiting (#{busy.id}).")
        rid = conn.execute(R.insert().values(strategy=strategy, underlying=u, entry=entry, mode=mode,
                                             status="pending", requested_by=by,
                                             requested_at=db.now_utc())).inserted_primary_key[0]
    text = (f"Trade now: {NAMES.get(strategy, strategy)} {u} ({mode}), the {entry:%d %b %H:%M} UTC entry taken early "
            f"- asked by {by or 'an admin'}; the strategy's next pass opens it (#{rid}).")
    rm.log_decision(u, "TRADE_NOW_REQUESTED", text, {"request_id": rid, "entry": db.iso(entry)},
                    strategy=DECISION_STRATEGY.get(strategy))
    return get(rid)


def _finish(r, status, message, ids=None):
    with db.begin() as conn:
        n = conn.execute(update(R).where(R.c.id == r.id, R.c.status == "pending").values(
            status=status, message=message, trade_ids=list(ids or []) or None, done_at=db.now_utc())).rowcount
    if not n:
        return
    name = NAMES.get(r.strategy, r.strategy)
    action = {"done": "TRADE_NOW_DONE", "failed": "TRADE_NOW_FAILED"}.get(status, "TRADE_NOW_SKIPPED")
    text = f"Trade now #{r.id} {name} {r.underlying}: {message}"
    rm.log_decision(r.underlying, action, text, {"request_id": r.id, "trade_ids": list(ids or [])},
                    strategy=DECISION_STRATEGY.get(r.strategy))
    (app_logger.log_info if status == "done" else app_logger.log_warning)("trade_now", text)


def process(handlers, now=None):
    """Run the pending requests of these strategies ({key: handler}); called from each strategy's loop."""
    now = now or datetime.now(timezone.utc)
    with db.begin() as conn:
        rows = conn.execute(select(R).where(R.c.status == "pending", R.c.strategy.in_(list(handlers)))
                            .order_by(R.c.id)).all()
    for r in rows:
        age = (now - _utc(r.requested_at)).total_seconds()
        if age > TIMEOUT_S:
            _finish(r, "expired", f"Not taken within {TIMEOUT_S // 60} minutes (the strategy's loop did not run): "
                                  f"nothing was opened.")
            continue
        try:
            status, message, ids = handlers[r.strategy](r, now, age)
        except Retry as e:
            if age < WAIT_S:
                continue
            status, message, ids = "skipped", f"Not opened: {e}", None
        except Exception as e:
            app_logger.log_error("trade_now", f"Trade now #{r.id} {r.strategy} {r.underlying}: {e}",
                                 {"traceback": traceback.format_exc()})
            status, message, ids = "failed", f"Not opened: {e}", None
        _finish(r, status, message, ids)
