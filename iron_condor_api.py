"""
Iron Condor section endpoints (iron_condor_paper.py / iron_condor_bt.py)

  GET  /iron-condor/status                 settings, next entry, open trades, results
  PUT  /iron-condor/settings               change settings
  POST /iron-condor/settings/reset         back to the tested defaults (On/Off kept)
  GET  /iron-condor/preview?underlying=BTC the next trade at live prices (nothing is placed)
  GET  /iron-condor/trades/page            trades: server-paged / sorted / filtered (MUI grid)
  GET  /iron-condor/trades/breakdown       closed trades: summary, by month, by coin, by entry time
  POST /iron-condor/trades/{id}/close      close an open paper trade now (body: confirm)
  POST /iron-condor/backtest               start a backtest job -> {job_id}
  GET  /iron-condor/backtest/{job_id}      progress, then the report

build_router makes the same endpoints for any CondorSection: the Gold Condor
section (gold_condor_api.py, /gold-condor) is the second one.

The manual condor tools (open a condor by hand, suggested adjustments) keep their
paths: /options/condor/... (condor_trade_api.py) and /options/condors
(condor_manager_api.py); the website shows them in this section.
"""
import threading
import traceback
import uuid
from datetime import date, datetime, timedelta, timezone
from typing import Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import and_

import app_logger
import daily_premium_bt as dpbt
import delta_margin
import iron_condor_bt as icbt
import iron_condor_paper as ic
from listing import Col, GridParams, grid_params, period_start, query_table, time_range_bar

MAX_BACKTEST_DAYS = 800
CLOSED = ("take_profit", "stop_loss", "expired", "closed")   # closed with a result


class SettingsIn(BaseModel):
    """Fields a section has no setting for are ignored (skip_weekdays, iv_off_weekdays: Gold only)."""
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
    skip_weekdays: Optional[List[int]] = None  # no trade on options expiring on these UTC weekdays (0 = Monday)
    iv_off_weekdays: Optional[List[int]] = None  # no options-price check (min/max_iv_rv) on these expiry weekdays
    iv_rank_below: Optional[float] = None      # IV sizing: IV rank (30 days) below this (null = off)
    iv_rv24_above: Optional[float] = None      # IV sizing: IV above this x the 24-hour realized volatility (null = off)
    iv_size: Optional[float] = None            # IV sizing: share of the normal contracts on those days (0.1-1)
    risk_pct: Optional[float] = None
    max_loss_usd: Optional[float] = None       # null = no $ limit
    capital_pct: Optional[float] = None
    account_usd: Optional[float] = None        # the amount capital_pct is taken of (null / 0 = the paper account now)
    max_lots: Optional[int] = None
    double_after_losses: Optional[bool] = None   # 2x after 3 losses (loss_double.py): the chosen structure's
    double_by_structure: Optional[Dict[str, bool]] = None   # Iron condor: each structure's own ({"ic": .., "fly": ..})


class SaveIn(SettingsIn):
    """The settings page's save: the settings, and paper / live (Strategy control)."""
    mode: Optional[str] = None                 # paper / live (real Delta orders)
    phrase: Optional[str] = None               # "SELL OPTIONS": needed to switch it on in live mode


class CloseIn(BaseModel):
    confirm: bool = False


def backtest_settings(sec, body):
    """The section's saved settings with the body's rules over them, and its contracts cap (shared with
    the combined backtest). HTTPException 400 on a bad value."""
    over = body.model_dump(exclude_unset=True, exclude={"from_date", "to_date", "start_capital", "enabled"})
    try:
        settings = sec.clean_settings(over, sec.get_settings())
    except ValueError as e:
        raise HTTPException(400, str(e))
    settings.pop("mode", None)                 # a backtest is the same in paper and live
    settings["lots_cap"] = sec.lots_cap(settings)
    return settings


class BacktestIn(SettingsIn):
    from_date: date
    to_date: date
    start_capital: Optional[float] = Field(None, gt=0)


def _csv(v):
    return [x.strip() for x in (v or "").split(",") if x.strip()]


def _page_row(r):
    d = ic.trade_view(r)
    legs = {l["leg"]: l for l in d.get("legs") or []}
    side = lambda t: (f"{legs['long_' + t]['strike']:g}/{legs['short_' + t]['strike']:g}" if t == "put" else
                      f"{legs['short_' + t]['strike']:g}/{legs['long_' + t]['strike']:g}") if f"short_{t}" in legs else None
    d["put_spread"], d["call_spread"] = side("put"), side("call")
    return d


def build_router(sec, prefix, tag, history_from, coin_example):
    """The section endpoints for a CondorSection. history_from: the first expiry day with option history."""
    router = APIRouter(prefix=prefix, tags=[tag])
    name = sec.title.lower()
    jobs, jobs_lock = {}, threading.Lock()
    T = sec.trades_t
    columns = {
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
        "margin_usd": Col(T.c.margin_usd, "number"),
        "fees_usd": Col(T.c.fees_usd, "number"),
        "pnl_usd": Col(T.c.pnl_usd, "number"),
        "adjustments": Col(T.c.adjustments, "number"),
        "opened_at": Col(T.c.opened_at, "time"),
        "closed_at": Col(T.c.closed_at, "time"),
        "note": Col(T.c.note),
    }

    def chip_conds(coins, results, structures, period):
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
            conds.append(T.c.opened_at >= period_start(period))   # midnight IST; 7d = today and the 6 days before
        return conds

    @router.get("/status", summary=f"{sec.title} settings, next entry, open trades and results so far")
    def get_status():
        return sec.status()

    @router.put("/settings", summary=f"Change the {name} settings (mode live = real Delta orders; switching it on "
                                     f"live needs phrase SELL OPTIONS)")
    def put_settings(body: SaveIn):
        try:
            return sec.save_settings(body.model_dump(exclude_unset=True))
        except PermissionError as e:
            raise HTTPException(403, str(e))
        except ValueError as e:
            raise HTTPException(400, str(e))

    @router.post("/settings/reset", summary="Settings back to the tested defaults (On/Off unchanged)")
    def reset_settings():
        return sec.reset_settings()

    @router.get("/preview", summary=f"The next {name} at live prices (nothing is placed)")
    def preview(underlying: str = Query(sec.coins[0])):
        try:
            return sec.plan(underlying.upper())
        except ValueError as e:
            raise HTTPException(400, str(e))
        except Exception as e:
            raise HTTPException(502, f"Could not price the trade: {e}")

    @router.get("/trades/page", summary=f"{sec.title} trades: server-paged, sorted and filtered")
    def trades_page(p: GridParams = Depends(grid_params),
                    coins: Optional[str] = Query(None, description=f"comma list, e.g. {coin_example}"),
                    statuses: Optional[str] = Query(None, description="comma list, e.g. take_profit,expired"),
                    results: Optional[str] = Query(None, description="win and/or loss"),
                    structures: Optional[str] = Query(None, description="ic and/or fly"),
                    period: Optional[str] = Query(None, description="today / 7d / 15d / 1m / 3m / 6m / 1y")):
        conds = chip_conds(coins, results, structures, period)
        if _csv(statuses):
            conds.append(T.c.status.in_(_csv(statuses)))
        bar = {"underlying": lambda v: T.c.underlying == v, "status": lambda v: T.c.status == v,
               "structure": lambda v: T.c.structure == v, **time_range_bar(T.c.opened_at)}
        out = query_table(T, p, columns, search=("underlying", "status", "note", "trade_day"), bar=bar,
                          default_sort="id", base_where=and_(*conds) if conds else None, row=_page_row,
                          sums=("pnl_usd", "fees_usd", "max_profit_usd", "max_loss_usd", "margin_usd"))
        delta_margin.fill_trades(T, out["items"])   # Capital used of trades opened before it was recorded
        return out

    @router.get("/trades/breakdown", summary=f"{sec.title} paper trades: summary, by month, by coin, by entry time")
    def trades_breakdown(coins: Optional[str] = Query(None, description=f"comma list, e.g. {coin_example}"),
                         statuses: Optional[str] = Query(None, description="Status chips; only closed statuses count"),
                         results: Optional[str] = Query(None, description="win and/or loss"),
                         structures: Optional[str] = Query(None, description="ic and/or fly"),
                         period: Optional[str] = Query(None, description="today / 7d / 15d / 1m / 3m / 6m / 1y")):
        """Closed trades with a result (take profit, stop-loss, expired, closed) that
        match the chips. Status chips that name no closed status (e.g. just Open)
        leave every closed status in."""
        import live_breakdown
        return live_breakdown.breakdown(T, chip_conds(coins, results, structures, period), _csv(statuses), CLOSED)

    @router.post("/trades/{trade_id}/close", summary=f"Close an open {name} paper trade now")
    def close(trade_id: int, body: CloseIn):
        if not body.confirm:
            raise HTTPException(400, "Confirm the close first (confirm=true).")
        try:
            return sec.close_trade(trade_id)
        except LookupError as e:
            raise HTTPException(404, str(e))
        except ValueError as e:
            raise HTTPException(409, str(e))

    def run_job(job_id, body, settings, capital):
        def progress(done, total):
            with jobs_lock:
                jobs[job_id].update(done=done, total=total)
        try:
            rep = icbt.run_backtest(body.from_date.isoformat(), body.to_date.isoformat(), settings, capital, progress,
                                    section=sec, upto_now=True)
            with jobs_lock:
                jobs[job_id].update(status="done", report=rep)
        except Exception as e:
            app_logger.log_error(sec.key, f"{sec.title} backtest failed: {e}", {"traceback": traceback.format_exc()})
            with jobs_lock:
                jobs[job_id].update(status="error", error=str(e))

    @router.post("/backtest", summary=f"Start a {name} backtest (runs in the background)")
    def start_backtest(body: BacktestIn):
        if body.to_date < body.from_date:
            raise HTTPException(400, "to_date must not be before from_date.")
        if body.to_date > dpbt.latest_to_date():        # today (IST) runs up to now
            raise HTTPException(400, "to_date cannot be in the future.")
        if (body.to_date - body.from_date).days > MAX_BACKTEST_DAYS:
            raise HTTPException(400, f"Max {MAX_BACKTEST_DAYS} days per backtest.")
        if body.from_date < history_from:
            raise HTTPException(400, f"Option history starts on {history_from:%d %b %Y}.")
        settings = backtest_settings(sec, body)
        if body.start_capital:
            capital = body.start_capital
        else:   # the strategy capital paper trading sizes from
            capital = ic.strategy_capital(settings, sec.trades_t) or 1000.0 * float(settings["capital_pct"]) / 100
        job_id = uuid.uuid4().hex[:12]
        with jobs_lock:
            for k in [k for k, j in jobs.items() if j["started"] < datetime.now(timezone.utc) - timedelta(hours=6)]:
                jobs.pop(k, None)
            jobs[job_id] = {"status": "running", "done": 0, "total": 0, "started": datetime.now(timezone.utc),
                            "settings": settings, "start_capital": capital}
        threading.Thread(target=run_job, args=(job_id, body, settings, capital), daemon=True).start()
        return {"job_id": job_id}

    @router.get("/backtest/{job_id}", summary="Backtest progress, then the report")
    def get_backtest(job_id: str):
        with jobs_lock:
            j = jobs.get(job_id)
            if j is None:
                raise HTTPException(404, "Unknown or expired backtest job.")
            return {k: (v.isoformat() if isinstance(v, datetime) else v) for k, v in j.items()}

    return router


router = build_router(ic.SECTION, "/iron-condor", "iron condor", date(2025, 1, 1), "BTC,ETH")
