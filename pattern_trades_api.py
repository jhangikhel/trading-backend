"""
Price Action patterns endpoints (pattern_trades.py / pattern_trades_bt.py) - paper only

  GET  /pattern-trades/status                  settings, next check, open trades, results so far
  PUT  /pattern-trades/settings                change settings
  POST /pattern-trades/settings/reset          back to the tested defaults
  GET  /pattern-trades/trades/page             the trades, server-paged / sorted / filtered (MUI grid)
  GET  /pattern-trades/trades/breakdown        closed trades: summary, equity, by month / coin / pattern
  POST /pattern-trades/trades/{id}/close       close an open paper trade now (body: confirm)
  POST /pattern-trades/backtest                start a backtest job -> {job_id}
  GET  /pattern-trades/backtest/{job_id}       progress, then the report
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
import live_breakdown
import pattern_trades as pp
import pattern_trades_bt as pt
from db import pp_trades
from listing import Col, GridParams, grid_params, period_start, query_table, time_range_bar

router = APIRouter(prefix="/pattern-trades", tags=["price action patterns"])
MAX_BACKTEST_DAYS = 1200
_jobs = {}
_jobs_lock = threading.Lock()


class BacktestRulesIn(BaseModel):
    """The rules a backtest may change; the saved settings fill the rest."""
    symbols: Optional[List[str]] = None
    dbl_break: Optional[bool] = None
    box_break: Optional[bool] = None
    retest: Optional[bool] = None            # enter at a confirming 1H candle after the price is back at the level
    use_skew: Optional[bool] = None          # BTC / ETH: only when the option chain agrees
    use_adx: Optional[bool] = None           # only when the 1H trend is strong enough
    adx_min: Optional[float] = None          # its lowest ADX
    risk_pct: Optional[float] = None         # risk per trade, % of the balance
    extra_cost_r: Optional[float] = None     # spread and slippage per trade, as a part of the amount risked
    capital_usd: Optional[float] = None


class SettingsIn(BacktestRulesIn):
    enabled: Optional[bool] = None
    mode: Optional[str] = None               # only "paper" is accepted


class CloseIn(BaseModel):
    confirm: bool = False


class BacktestIn(BacktestRulesIn):
    from_date: date
    to_date: date


def backtest_settings(rules: BacktestRulesIn):
    """The saved settings with the rules sent. Raises ValueError."""
    return pt.clean_settings(rules.model_dump(exclude_unset=True, include=set(BacktestRulesIn.model_fields)),
                             pp.get_settings())


@router.get("/status", summary="Price Action patterns: settings, next check, open trades and results so far")
def get_status():
    return pp.info()


@router.put("/settings", summary="Change Price Action patterns settings (paper only)")
def put_settings(body: SettingsIn):
    try:
        return pp.save_settings(body.model_dump(exclude_unset=True))
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.post("/settings/reset", summary="All Price Action patterns settings back to the tested defaults")
def reset_settings():
    return pp.reset_settings()


T = pp_trades
TRADE_COLUMNS = {
    "id": Col(T.c.id, "number"),
    "trade_day": Col(T.c.trade_day),
    "symbol": Col(T.c.symbol),
    "underlying": Col(T.c.underlying),
    "side": Col(T.c.side),
    "pattern": Col(T.c.pattern),
    "mode": Col(T.c.mode),
    "status": Col(T.c.status),
    "lots": Col(T.c.lots, "number"),
    "entry_price": Col(T.c.entry_price, "number"),
    "sl": Col(T.c.sl, "number"),
    "t1": Col(T.c.t1, "number"),
    "exit_price": Col(T.c.exit_price, "number"),
    "targets_hit": Col(T.c.targets_hit, "number"),
    "risk_usd": Col(T.c.risk_usd, "number"),
    "capital_usd": Col(T.c.capital_usd, "number"),
    "r": Col(T.c.r, "number"),
    "fees_usd": Col(T.c.fees_usd, "number"),
    "pnl_usd": Col(T.c.pnl_usd, "number"),
    "skew": Col(T.c.skew, "number"),
    "opened_at": Col(T.c.opened_at, "time"),
    "closed_at": Col(T.c.closed_at, "time"),
    "note": Col(T.c.note),
}


def _row(r):
    d = dict(r._mapping)
    det = d.pop("details", None) or {}
    for k in ("opened_at", "closed_at"):
        d[k] = db.iso(d.get(k))
    d["pattern_name"] = pt.PATTERNS.get(d["pattern"], d["pattern"])
    d["exits"] = (det.get("state") or {}).get("exits") or []
    d["pnl_before_fees"] = (d["pnl_usd"] + (d.get("fees_usd") or 0)) if d.get("pnl_usd") is not None else None
    return d


def _csv(v):
    return [x.strip() for x in (v or "").split(",") if x.strip()]


def _chip_conds(coins, results, patterns, sides, period):
    conds = []
    if _csv(coins):
        conds.append(T.c.underlying.in_(_csv(coins)))
    if _csv(patterns):
        if set(_csv(patterns)) - set(pt.PATTERNS):
            raise HTTPException(400, f"patterns must be among {list(pt.PATTERNS)}")
        conds.append(T.c.pattern.in_(_csv(patterns)))
    if _csv(sides):
        conds.append(T.c.side.in_(_csv(sides)))
    res = set(_csv(results))
    if res and res != {"win", "loss"}:
        conds.append(T.c.pnl_usd > 0 if "win" in res else T.c.pnl_usd < 0)
    if period:
        conds.append(T.c.opened_at >= period_start(period))
    return conds


@router.get("/trades/page", summary="Price Action patterns trades: server-paged, sorted and filtered")
def trades_page(p: GridParams = Depends(grid_params),
                coins: Optional[str] = Query(None, description="comma list, e.g. BTC,ETH"),
                statuses: Optional[str] = Query(None, description="comma list: open, take_profit, stop_loss, closed, skipped"),
                results: Optional[str] = Query(None, description="win and/or loss"),
                patterns: Optional[str] = Query(None, description="comma list: dbl_break, box_break"),
                sides: Optional[str] = Query(None, description="BUY and/or SELL"),
                period: Optional[str] = Query(None, description="today / 7d / 15d / 1m / 3m / 6m / 1y")):
    conds = _chip_conds(coins, results, patterns, sides, period)
    if _csv(statuses):
        conds.append(T.c.status.in_(_csv(statuses)))
    bar = {
        "underlying": lambda v: T.c.underlying == v, "status": lambda v: T.c.status == v,
        "pattern": lambda v: T.c.pattern == v, "side": lambda v: T.c.side == v,
        "result": lambda v: (T.c.pnl_usd > 0) if v == "win" else (T.c.pnl_usd < 0) if v == "loss" else None,
        **time_range_bar(T.c.opened_at),
    }
    return query_table(T, p, TRADE_COLUMNS, search=("symbol", "side", "pattern", "status", "note", "trade_day"), bar=bar,
                       default_sort="id", base_where=and_(*conds) if conds else None, row=_row,
                       sums=("pnl_usd", "fees_usd", "risk_usd"))


@router.get("/trades/breakdown", summary="Price Action patterns closed trades: summary, by month, by coin, by pattern")
def trades_breakdown(coins: Optional[str] = Query(None), statuses: Optional[str] = Query(None),
                     results: Optional[str] = Query(None), patterns: Optional[str] = Query(None),
                     sides: Optional[str] = Query(None), period: Optional[str] = Query(None)):
    conds = _chip_conds(coins, results, patterns, sides, period)
    out = live_breakdown.breakdown(T, conds, _csv(statuses), pp.DONE)
    chosen = [s for s in _csv(statuses) if s in pp.DONE] or list(pp.DONE)
    with db.begin() as conn:
        rows = conn.execute(select(T.c.pattern, T.c.pnl_usd).where(
            and_(*conds, T.c.status.in_(chosen), T.c.pnl_usd.isnot(None)))).all()
    out["by_pattern"] = []
    for k, name in pt.PATTERNS.items():
        pn = [x.pnl_usd for x in rows if x.pattern == k]
        if pn:
            w = sum(1 for x in pn if x > 0)
            gain, loss = sum(x for x in pn if x > 0), -sum(x for x in pn if x < 0)
            out["by_pattern"].append({"id": k, "pattern": k, "name": name, "trades": len(pn), "wins": w,
                                      "losses": len(pn) - w, "win_rate": round(100 * w / len(pn), 1),
                                      "pnl": round(sum(pn), 2),
                                      "profit_factor": round(gain / loss, 2) if loss else None})
    return out


@router.post("/trades/{trade_id}/close", summary="Close an open Price Action patterns paper trade now")
def close(trade_id: int, body: CloseIn):
    if not body.confirm:
        raise HTTPException(400, "Confirm the close first (confirm=true).")
    try:
        return pp.close_trade(trade_id, "Closed by hand")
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
        with pt.RUN_LOCK:
            with _jobs_lock:
                _jobs[job_id]["status"] = "running"
            rep = pt.run_backtest(body.from_date.isoformat(), body.to_date.isoformat(), settings, progress)
        with _jobs_lock:
            _jobs[job_id].update(status="done", report=rep)
    except Exception as e:
        app_logger.log_error("pattern_trades", f"Price Action patterns backtest failed: {e}",
                             {"traceback": traceback.format_exc()})
        with _jobs_lock:
            _jobs[job_id].update(status="error", error=str(e))


@router.post("/backtest", summary="Start a Price Action patterns backtest (runs in the background)")
def start_backtest(body: BacktestIn):
    if body.to_date < body.from_date:
        raise HTTPException(400, "to_date must not be before from_date.")
    if body.to_date > (datetime.now(timezone.utc) + timedelta(hours=5.5)).date():      # today in India
        raise HTTPException(400, "to_date cannot be in the future.")
    if (body.to_date - body.from_date).days > MAX_BACKTEST_DAYS:
        raise HTTPException(400, f"Max {MAX_BACKTEST_DAYS} days per backtest.")
    first = date.fromisoformat(pt.MIN_DATE)
    if body.from_date < first:
        raise HTTPException(400, f"The first day that can be tested is {first:%d %b %Y}.")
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
