"""
Ladder spreads endpoints (ladder_spreads.py / ladder_spreads_bt.py) - paper or live, with its own section

  GET  /ladder-spreads/status                  settings, next entry, open trades, results so far
  PUT  /ladder-spreads/settings                change settings (going live needs mode "live" and the phrase)
  POST /ladder-spreads/settings/reset          back to the tested defaults
  GET  /ladder-spreads/preview?underlying=BTC  the coin's next entry at live prices (nothing is placed)
  GET  /ladder-spreads/trades/page             the trades, server-paged / sorted / filtered (MUI grid)
  GET  /ladder-spreads/trades/breakdown        closed trades: summary, equity, by month / coin / spread
  POST /ladder-spreads/trades/{id}/close       close an open trade now (body: confirm)
  POST /ladder-spreads/backtest                start a backtest job -> {job_id}
  GET  /ladder-spreads/backtest/{job_id}       progress, then the report
"""
import threading
import traceback
import uuid
from datetime import date, datetime, timedelta, timezone
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import and_, select

import app_logger
import db
import delta_margin
import live_breakdown
import ladder_spreads as ls
import ladder_spreads_bt as lb
from db import ls_trades
from listing import Col, GridParams, grid_params, period_start, query_table, time_range_bar

router = APIRouter(prefix="/ladder-spreads", tags=["ladder spreads"])
MAX_BACKTEST_DAYS = 1200
_jobs = {}
_jobs_lock = threading.Lock()
_bt_lock = lb.RUN_LOCK             # one backtest at a time (they share the data cache)


class SettingsIn(BaseModel):
    enabled: Optional[bool] = None
    coins: Optional[List[str]] = None
    trend: Optional[bool] = None
    counter: Optional[bool] = None
    late: Optional[bool] = None
    btc_risk_pct: Optional[float] = None    # max loss per 15:30 BTC spread, % of the strategy capital
    eth_risk_pct: Optional[float] = None    # max loss per 15:30 ETH spread, % of the strategy capital
    late_risk_pct: Optional[float] = None   # max loss per late spread, % of the strategy capital
    capital_pct: Optional[float] = None     # strategy capital: % of the account's balance
    max_lots: Optional[int] = None
    min_iv_rv: Optional[float] = None      # null = no IV/RV check
    trend_delta: Optional[float] = None
    trend_wing: Optional[float] = None
    counter_delta: Optional[float] = None
    counter_wing: Optional[float] = None
    late_delta: Optional[float] = None
    late_wing: Optional[float] = None
    late_max_move: Optional[float] = None   # a late side is skipped past this move toward it since 15:30 (0 = off)
    default_sl_atr: Optional[float] = None  # null or 0 = no default stop-loss
    roll_delta: Optional[float] = None      # null or 0 = no roll of the trend spread
    capital_usd: Optional[float] = None
    mode: Optional[str] = None              # paper | live
    phrase: Optional[str] = None            # "SELL OPTIONS", needed to go live


class CloseIn(BaseModel):
    confirm: bool = False


class BacktestRulesIn(BaseModel):
    """The rules a backtest may change; the saved settings fill the rest."""
    coins: Optional[List[str]] = None
    trend: Optional[bool] = None
    counter: Optional[bool] = None
    late: Optional[bool] = None
    btc_risk_pct: Optional[float] = Field(None, ge=0.1, le=50)
    eth_risk_pct: Optional[float] = Field(None, ge=0.1, le=50)
    late_risk_pct: Optional[float] = Field(None, ge=0.05, le=20)
    max_lots: Optional[int] = Field(None, ge=1, le=5000)
    min_iv_rv: Optional[float] = Field(None, ge=0, le=5)     # null or 0 = no IV/RV check
    trend_delta: Optional[float] = Field(None, ge=0.05, le=0.45)
    trend_wing: Optional[float] = Field(None, ge=0.1, le=5)
    counter_delta: Optional[float] = Field(None, ge=0.05, le=0.45)
    counter_wing: Optional[float] = Field(None, ge=0.1, le=5)
    late_delta: Optional[float] = Field(None, ge=0.05, le=0.45)
    late_wing: Optional[float] = Field(None, ge=0.1, le=5)
    late_max_move: Optional[float] = Field(None, ge=0, le=5)      # 0 = off
    default_sl_atr: Optional[float] = Field(None, ge=0, le=5)  # null or 0 = no default stop-loss
    roll_delta: Optional[float] = Field(None, ge=0, le=0.2)    # null or 0 = no roll of the trend spread
    capital_usd: Optional[float] = Field(None, ge=10, le=10_000_000)


class BacktestIn(BacktestRulesIn):
    from_date: date
    to_date: date


def backtest_settings(rules: BacktestRulesIn):
    """The saved settings with the rules sent (a 0 minimum IV/RV = no check). Raises ValueError."""
    over = rules.model_dump(exclude_unset=True, exclude={"from_date", "to_date", "share_pct"})
    if over.get("min_iv_rv") == 0:
        over["min_iv_rv"] = None
    s = lb.clean_settings(over, ls.get_settings())
    s.pop("mode", None)
    return s


@router.get("/status", summary="Ladder spreads settings, next entry, open trades and results so far")
def get_status():
    return ls.info()


@router.put("/settings", summary="Change Ladder spreads settings (mode live needs the phrase SELL OPTIONS)")
def put_settings(body: SettingsIn):
    try:
        return ls.save_settings(body.model_dump(exclude_unset=True))
    except PermissionError as e:
        raise HTTPException(403, str(e))
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.post("/settings/reset", summary="All Ladder spreads settings back to the tested defaults")
def reset_settings():
    return ls.reset_settings()


@router.get("/preview", summary="The spreads of the coin's next entry at live prices (nothing is placed)")
def preview(underlying: str = Query("BTC")):
    try:
        return ls.plan(underlying.upper())
    except ValueError as e:
        raise HTTPException(400, str(e))
    except ls.NotReady as e:
        raise HTTPException(409, f"{e} Try again in a minute.")
    except Exception as e:
        raise HTTPException(502, f"Could not price the next entry's spreads: {e}")


T = ls_trades
TRADE_COLUMNS = {
    "id": Col(T.c.id, "number"),
    "trade_day": Col(T.c.trade_day),
    "underlying": Col(T.c.underlying),
    "rule": Col(T.c.rule),
    "side": Col(T.c.side),
    "slot": Col(T.c.slot),
    "mode": Col(T.c.mode),
    "status": Col(T.c.status),
    "lots": Col(T.c.lots, "number"),
    "spot": Col(T.c.spot, "number"),
    "expected_move": Col(T.c.expected_move, "number"),
    "iv_rv": Col(T.c.iv_rv, "number"),
    "credit": Col(T.c.credit, "number"),
    "max_profit_usd": Col(T.c.max_profit_usd, "number"),
    "max_loss_usd": Col(T.c.max_loss_usd, "number"),
    "fees_usd": Col(T.c.fees_usd, "number"),
    "pnl_usd": Col(T.c.pnl_usd, "number"),
    "settle_price": Col(T.c.settle_price, "number"),
    "margin_usd": Col(T.c.margin_usd, "number"),
    "opened_at": Col(T.c.opened_at, "time"),
    "closed_at": Col(T.c.closed_at, "time"),
    "note": Col(T.c.note),
}
CLOSED = ls.DONE      # closed with a result


def _leg_text(l):
    if not l:
        return None
    t = f"{l['strike']:g}"
    if l.get("price") is not None:
        t += f" @ {round(float(l['price']), 2):g}"
        if l.get("exit_price") is not None:
            t += f" \u2192 {round(float(l['exit_price']), 2):g}"
    return t


def _row(r):
    d = dict(r._mapping)
    for k in ("expiry", "opened_at", "closed_at"):
        d[k] = db.iso(d.get(k))
    legs = d.get("legs") or []
    short = next((l for l in legs if l.get("action") == "sell"), None)
    long_ = next((l for l in legs if l.get("action") == "buy"), None)
    det = d.get("details") if isinstance(d.get("details"), dict) else {}
    # "in": the new spread of a roll (details.roll_of = the old trade); "out": closed to roll (details.roll.to)
    d["roll"] = "in" if det.get("roll_of") else "out" if (det.get("roll") or {}).get("status") == "rolled" else None
    d["roll_of"], d["rolled_to"] = det.get("roll_of"), (det.get("roll") or {}).get("to")
    d["rule_name"] = lb.RULE_NAMES.get(d.get("rule"), d.get("rule")) + (" (rolled)" if d["roll"] == "in" else "")
    d["short_leg"], d["long_leg"] = _leg_text(short), _leg_text(long_)
    d["short_delta"] = short.get("delta") if short else None
    d["width"] = abs(short["strike"] - long_["strike"]) if short and long_ else None
    d["pnl_before_fees"] = (d["pnl_usd"] + (d.get("fees_usd") or 0)) if d.get("pnl_usd") is not None else None
    return d


def _csv(v):
    return [x.strip() for x in (v or "").split(",") if x.strip()]


def _chip_conds(coins, results, rules, period):
    conds = []
    if _csv(coins):
        conds.append(T.c.underlying.in_(_csv(coins)))
    if _csv(rules):
        if set(_csv(rules)) - set(lb.RULES):
            raise HTTPException(400, f"rules must be among {list(lb.RULES)}")
        conds.append(T.c.rule.in_(_csv(rules)))
    res = set(_csv(results))
    if res and res != {"win", "loss"}:
        conds.append(T.c.pnl_usd > 0 if "win" in res else T.c.pnl_usd < 0)
    if period:
        conds.append(T.c.opened_at >= period_start(period))
    return conds


@router.get("/trades/page", summary="Ladder spreads trades: server-paged, sorted and filtered")
def trades_page(p: GridParams = Depends(grid_params),
                coins: Optional[str] = Query(None, description="comma list, e.g. BTC,ETH"),
                statuses: Optional[str] = Query(None, description="comma list: open, expired, closed, skipped"),
                results: Optional[str] = Query(None, description="win and/or loss"),
                rules: Optional[str] = Query(None, description="comma list: trend, counter, late"),
                period: Optional[str] = Query(None, description="today / 7d / 15d / 1m / 3m / 6m / 1y")):
    conds = _chip_conds(coins, results, rules, period)
    if _csv(statuses):
        conds.append(T.c.status.in_(_csv(statuses)))
    bar = {
        "underlying": lambda v: T.c.underlying == v, "status": lambda v: T.c.status == v,
        "rule": lambda v: T.c.rule == v,
        "result": lambda v: (T.c.pnl_usd > 0) if v == "win" else (T.c.pnl_usd < 0) if v == "loss" else None,
        **time_range_bar(T.c.opened_at),
    }
    out = query_table(T, p, TRADE_COLUMNS, search=("underlying", "rule", "slot", "status", "note", "trade_day"), bar=bar,
                      default_sort="id", base_where=and_(*conds) if conds else None, row=_row,
                      sums=("pnl_usd", "fees_usd", "max_profit_usd", "max_loss_usd", "margin_usd"))
    delta_margin.fill_trades(T, out["items"])   # Capital used: Delta's margin rates at entry (an estimate)
    return out


@router.get("/trades/breakdown", summary="Ladder spreads closed trades: summary, by month, by coin, by spread, by late entry time")
def trades_breakdown(coins: Optional[str] = Query(None), statuses: Optional[str] = Query(None),
                     results: Optional[str] = Query(None), rules: Optional[str] = Query(None),
                     period: Optional[str] = Query(None)):
    conds = _chip_conds(coins, results, rules, period)
    out = live_breakdown.breakdown(T, conds, _csv(statuses), CLOSED)
    chosen = [s for s in _csv(statuses) if s in CLOSED] or list(CLOSED)
    with db.begin() as conn:
        rows = conn.execute(select(T.c.rule, T.c.slot, T.c.pnl_usd, T.c.details).where(
            and_(*conds, T.c.status.in_(chosen), T.c.pnl_usd.isnot(None)))).all()

    def group(x):                    # the new spreads of rolls apart, as the backtest's by_rule
        det = x.details if isinstance(x.details, dict) else {}
        return "roll" if det.get("roll_of") else x.rule

    def block(pn):
        w = sum(1 for x in pn if x > 0)
        gain, loss = sum(x for x in pn if x > 0), -sum(x for x in pn if x < 0)
        return {"trades": len(pn), "wins": w, "losses": len(pn) - w, "win_rate": round(100 * w / len(pn), 1),
                "pnl": round(sum(pn), 2), "profit_factor": round(gain / loss, 2) if loss else None}

    names = {**lb.RULE_NAMES, "roll": "Rolled trend spread"}
    by_rule = {r: [x.pnl_usd for x in rows if group(x) == r] for r in (*lb.RULES, "roll")}
    by_slot = {lb.slot_name(m): [x.pnl_usd for x in rows if x.slot == lb.slot_name(m)] for m in lb.SLOTS}
    out["by_rule"] = [{"id": r, "rule": r, "name": names[r], **block(pn)} for r, pn in by_rule.items() if pn]
    out["by_slot"] = [{"id": k, "slot": k, **block(pn)} for k, pn in by_slot.items() if pn]
    return out


@router.post("/trades/{trade_id}/close", summary="Close an open Ladder spreads trade now")
def close(trade_id: int, body: CloseIn):
    if not body.confirm:
        raise HTTPException(400, "Confirm the close first (confirm=true).")
    try:
        return ls.close_trade(trade_id, "Closed by hand")
    except LookupError as e:
        raise HTTPException(404, str(e))
    except ValueError as e:
        raise HTTPException(409, str(e))
    except Exception as e:
        raise HTTPException(502, f"Could not close the trade: {e}")


def _run_job(job_id, body, settings):
    def progress(done, total):
        with _jobs_lock:
            _jobs[job_id].update(done=done, total=total)
    try:
        with _bt_lock:
            with _jobs_lock:
                _jobs[job_id]["status"] = "running"
            rep = lb.run_backtest(body.from_date.isoformat(), body.to_date.isoformat(), settings, progress)
        with _jobs_lock:
            _jobs[job_id].update(status="done", report=rep)
    except Exception as e:
        app_logger.log_error("ladder_spreads", f"Ladder spreads backtest failed: {e}", {"traceback": traceback.format_exc()})
        with _jobs_lock:
            _jobs[job_id].update(status="error", error=str(e))


@router.post("/backtest", summary="Start a Ladder spreads backtest (runs in the background)")
def start_backtest(body: BacktestIn):
    if body.to_date < body.from_date:
        raise HTTPException(400, "to_date must not be before from_date.")
    if body.to_date > datetime.now(timezone.utc).date():
        raise HTTPException(400, "to_date cannot be in the future.")
    if (body.to_date - body.from_date).days > MAX_BACKTEST_DAYS:
        raise HTTPException(400, f"Max {MAX_BACKTEST_DAYS} days per backtest.")
    if body.from_date < date.fromisoformat(lb.MIN_DATE):
        raise HTTPException(400, "Delta's daily option history starts in January 2024.")
    try:
        settings = backtest_settings(body)
    except ValueError as e:
        raise HTTPException(400, str(e))
    job_id = uuid.uuid4().hex[:12]
    with _jobs_lock:
        for k in [k for k, j in _jobs.items() if j["started"] < datetime.now(timezone.utc) - timedelta(hours=6)]:
            _jobs.pop(k, None)
        _jobs[job_id] = {"status": "queued", "done": 0, "total": 0, "started": datetime.now(timezone.utc),
                         "settings": settings}
    threading.Thread(target=_run_job, args=(job_id, body, settings), daemon=True).start()
    return {"job_id": job_id}


@router.get("/backtest/{job_id}", summary="Backtest progress, then the report")
def get_backtest(job_id: str):
    with _jobs_lock:
        j = _jobs.get(job_id)
        if j is None:
            raise HTTPException(404, "Unknown or expired backtest job.")
        return {k: (v.isoformat() if isinstance(v, datetime) else v) for k, v in j.items()}
