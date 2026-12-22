"""
Iron Condor section endpoints (iron_condor_paper.py / iron_condor_bt.py)

  GET  /iron-condor/status                 settings, next entry, open trades, results
  PUT  /iron-condor/settings               change settings
  POST /iron-condor/settings/reset         back to the tested defaults (On/Off kept)
  GET  /iron-condor/preview?underlying=BTC the next trade at live prices (nothing is placed)
  GET  /iron-condor/trades/page            trades: server-paged / sorted / filtered (MUI grid)
  POST /iron-condor/trades/{id}/close      close an open paper trade now (body: confirm)
  POST /iron-condor/backtest               start a backtest job -> {job_id}
  GET  /iron-condor/backtest/{job_id}      progress, then the report

The manual condor tools (open a condor by hand, suggested adjustments) keep their
paths: /options/condor/... (condor_trade_api.py) and /options/condors
(condor_manager_api.py); the website shows them in this section.
"""
import threading
import traceback
import uuid
from datetime import date, datetime, timedelta, timezone
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import and_

import app_logger
import daily_premium as dp
import iron_condor_bt as icbt
import iron_condor_paper as ic
from db import ic_trades
from listing import Col, GridParams, grid_params, query_table, time_range_bar

router = APIRouter(prefix="/iron-condor", tags=["iron condor"])
MAX_BACKTEST_DAYS = 800
_jobs = {}
_jobs_lock = threading.Lock()


class SettingsIn(BaseModel):
    enabled: Optional[bool] = None
    coins: Optional[List[str]] = None
    structure: Optional[str] = None
    entry_hour_utc: Optional[int] = None
    k: Optional[float] = None
    w: Optional[float] = None
    adjust: Optional[str] = None
    trigger: Optional[float] = None
    tp: Optional[float] = None                 # null = held to expiry
    sl: Optional[float] = None                 # null = no stop
    min_iv_rv: Optional[float] = None          # skip when options are cheap (null = off)
    max_iv_rv: Optional[float] = None          # skip when options are expensive (null = off)
    max_pre_move: Optional[float] = None       # skip after a big move since 00:00 UTC (null = off)
    pause_days: Optional[int] = None           # losing-streak pause (null = off)
    min_quiet_range: Optional[float] = None    # quiet-day skip: range of the last quiet_hours < this x EM (null = off)
    quiet_hours: Optional[int] = None          # window of the quiet-day skip (default 12)
    iv_rank_below: Optional[float] = None      # IV sizing: IV rank (30 days) below this (null = off)
    iv_rv24_above: Optional[float] = None      # IV sizing: IV above this x the 24-hour realized volatility (null = off)
    iv_size: Optional[float] = None            # IV sizing: share of the normal contracts on those days (0.1-1)
    risk_pct: Optional[float] = None
    max_loss_usd: Optional[float] = None       # null = no $ limit
    capital_pct: Optional[float] = None
    max_lots: Optional[int] = None


class CloseIn(BaseModel):
    confirm: bool = False


class BacktestIn(SettingsIn):
    from_date: date
    to_date: date
    start_capital: Optional[float] = Field(None, gt=0)


@router.get("/status", summary="Iron condor settings, next entry, open trades and results so far")
def get_status():
    return ic.status()


@router.put("/settings", summary="Change the iron condor settings (paper only)")
def put_settings(body: SettingsIn):
    try:
        return ic.save_settings(body.model_dump(exclude_unset=True))
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.post("/settings/reset", summary="Settings back to the tested defaults (On/Off unchanged)")
def reset_settings():
    return ic.reset_settings()


@router.get("/preview", summary="The next iron condor / butterfly at live prices (nothing is placed)")
def preview(underlying: str = Query("BTC")):
    try:
        return ic.plan(underlying.upper())
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        raise HTTPException(502, f"Could not price the trade: {e}")


T = ic_trades
TRADE_COLUMNS = {
    "id": Col(T.c.id, "number"),
    "trade_day": Col(T.c.trade_day),
    "entry_hour": Col(T.c.entry_hour, "number"),
    "underlying": Col(T.c.underlying),
    "structure": Col(T.c.structure),
    "status": Col(T.c.status),
    "lots": Col(T.c.lots, "number"),
    "spot": Col(T.c.spot, "number"),
    "credit": Col(T.c.credit, "number"),
    "max_profit_usd": Col(T.c.max_profit_usd, "number"),
    "max_loss_usd": Col(T.c.max_loss_usd, "number"),
    "fees_usd": Col(T.c.fees_usd, "number"),
    "pnl_usd": Col(T.c.pnl_usd, "number"),
    "adjustments": Col(T.c.adjustments, "number"),
    "opened_at": Col(T.c.opened_at, "time"),
    "closed_at": Col(T.c.closed_at, "time"),
    "note": Col(T.c.note),
}
PERIODS = {"today": 0, "7d": 7, "15d": 15, "1m": 30, "3m": 91, "6m": 182, "1y": 365}


def _csv(v):
    return [x.strip() for x in (v or "").split(",") if x.strip()]


def _page_row(r):
    d = ic.trade_view(r)
    legs = {l["leg"]: l for l in d.get("legs") or []}
    side = lambda t: (f"{legs['long_' + t]['strike']:g}/{legs['short_' + t]['strike']:g}" if t == "put" else
                      f"{legs['short_' + t]['strike']:g}/{legs['long_' + t]['strike']:g}") if f"short_{t}" in legs else None
    d["put_spread"], d["call_spread"] = side("put"), side("call")
    return d


CLOSED = ("take_profit", "stop_loss", "expired", "closed")   # closed with a result


def _chip_conds(coins, results, structures, period):
    """The Paper trades chips (all but Status) as SQL conditions."""
    conds = []
    if _csv(coins):
        conds.append(T.c.underlying.in_(_csv(coins)))
    if _csv(structures):
        conds.append(T.c.structure.in_(_csv(structures)))
    res = set(_csv(results))
    if res and res != {"win", "loss"}:
        conds.append(T.c.pnl_usd > 0 if "win" in res else T.c.pnl_usd < 0)
    if period:
        if period not in PERIODS:
            raise HTTPException(400, f"period must be one of {list(PERIODS)}")
        start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=PERIODS[period])
        conds.append(T.c.opened_at >= start)
    return conds


@router.get("/trades/page", summary="Iron condor trades: server-paged, sorted and filtered")
def trades_page(p: GridParams = Depends(grid_params),
                coins: Optional[str] = Query(None, description="comma list, e.g. BTC,ETH"),
                statuses: Optional[str] = Query(None, description="comma list, e.g. take_profit,expired"),
                results: Optional[str] = Query(None, description="win and/or loss"),
                structures: Optional[str] = Query(None, description="ic and/or fly"),
                period: Optional[str] = Query(None, description="today / 7d / 15d / 1m / 3m / 6m / 1y")):
    conds = _chip_conds(coins, results, structures, period)
    if _csv(statuses):
        conds.append(T.c.status.in_(_csv(statuses)))
    bar = {"underlying": lambda v: T.c.underlying == v, "status": lambda v: T.c.status == v,
           "structure": lambda v: T.c.structure == v, **time_range_bar(T.c.opened_at)}
    return query_table(T, p, TRADE_COLUMNS, search=("underlying", "status", "note", "trade_day"), bar=bar,
                       default_sort="id", base_where=and_(*conds) if conds else None, row=_page_row,
                       sums=("pnl_usd", "fees_usd", "max_profit_usd"))


@router.get("/trades/breakdown", summary="Iron condor paper trades: summary, by month, by coin, by entry time")
def trades_breakdown(coins: Optional[str] = Query(None, description="comma list, e.g. BTC,ETH"),
                     statuses: Optional[str] = Query(None, description="Status chips; only closed statuses count"),
                     results: Optional[str] = Query(None, description="win and/or loss"),
                     structures: Optional[str] = Query(None, description="ic and/or fly"),
                     period: Optional[str] = Query(None, description="today / 7d / 15d / 1m / 3m / 6m / 1y")):
    """Closed trades with a result (take profit, stop-loss, expired, closed) that
    match the chips. Status chips that name no closed status (e.g. just Open)
    leave every closed status in."""
    import live_breakdown
    return live_breakdown.breakdown(T, _chip_conds(coins, results, structures, period), _csv(statuses), CLOSED)


@router.post("/trades/{trade_id}/close", summary="Close an open iron condor paper trade now")
def close(trade_id: int, body: CloseIn):
    if not body.confirm:
        raise HTTPException(400, "Confirm the close first (confirm=true).")
    try:
        return ic.close_trade(trade_id)
    except LookupError as e:
        raise HTTPException(404, str(e))
    except ValueError as e:
        raise HTTPException(409, str(e))


def _run_job(job_id, body, settings, capital):
    def progress(done, total):
        with _jobs_lock:
            _jobs[job_id].update(done=done, total=total)
    try:
        rep = icbt.run_backtest(body.from_date.isoformat(), body.to_date.isoformat(), settings, capital, progress)
        with _jobs_lock:
            _jobs[job_id].update(status="done", report=rep)
    except Exception as e:
        app_logger.log_error("iron_condor", f"Iron condor backtest failed: {e}", {"traceback": traceback.format_exc()})
        with _jobs_lock:
            _jobs[job_id].update(status="error", error=str(e))


@router.post("/backtest", summary="Start an iron condor backtest (runs in the background)")
def start_backtest(body: BacktestIn):
    if body.to_date < body.from_date:
        raise HTTPException(400, "to_date must not be before from_date.")
    if body.to_date > datetime.now(timezone.utc).date():
        raise HTTPException(400, "to_date cannot be in the future.")
    if (body.to_date - body.from_date).days > MAX_BACKTEST_DAYS:
        raise HTTPException(400, f"Max {MAX_BACKTEST_DAYS} days per backtest.")
    if body.from_date < date(2025, 1, 1):
        raise HTTPException(400, "Option history starts in 2025.")
    live = ic.get_settings()
    over = body.model_dump(exclude_unset=True, exclude={"from_date", "to_date", "start_capital", "enabled"})
    try:
        settings = ic.clean_settings(over, live)
    except ValueError as e:
        raise HTTPException(400, str(e))
    settings["lots_cap"] = ic._lots_cap(settings)
    if body.start_capital:
        capital = body.start_capital
    else:
        eq, _ = dp.account_equity("paper")
        capital = (eq or 1000.0) * float(settings["capital_pct"]) / 100
    job_id = uuid.uuid4().hex[:12]
    with _jobs_lock:
        for k in [k for k, j in _jobs.items() if j["started"] < datetime.now(timezone.utc) - timedelta(hours=6)]:
            _jobs.pop(k, None)
        _jobs[job_id] = {"status": "running", "done": 0, "total": 0, "started": datetime.now(timezone.utc),
                         "settings": settings, "start_capital": capital}
    threading.Thread(target=_run_job, args=(job_id, body, settings, capital), daemon=True).start()
    return {"job_id": job_id}


@router.get("/backtest/{job_id}", summary="Backtest progress, then the report")
def get_backtest(job_id: str):
    with _jobs_lock:
        j = _jobs.get(job_id)
        if j is None:
            raise HTTPException(404, "Unknown or expired backtest job.")
        return {k: (v.isoformat() if isinstance(v, datetime) else v) for k, v in j.items()}
