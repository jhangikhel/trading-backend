"""
Combined backtest endpoints (combo_bt.py): Iron condor + Iron butterfly + Daily premium + Gold condor
+ Twin spreads from one pot.

POST /combo/backtest       start it in the background -> {job_id}
GET  /combo/backtest/{id}  progress (per strategy too), then the report

Each strategy's part takes the same rules as its own backtest endpoint and builds its settings the
same way (saved settings + the rules sent + the live contracts cap), plus share_pct: the % of the
pot it sizes its trades from - Daily premium from the balance at the start of each day, a condor
from the starting pot, as their own backtests do (100 = that strategy's own backtest from the same
starting amount). Twin spreads sizes every spread from its fixed risk per spread, as its own backtest
does: its share_pct only labels its part.

Iron condor (ic) and Iron butterfly (fly) are both run on the BTC/ETH Iron condor section, each with
its structure fixed (combo_bt.CONDOR_STRUCTURE) whatever the body says.
"""
import threading
import traceback
import uuid
from datetime import date, datetime, timedelta, timezone
from typing import Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

import app_logger
import combo_bt
import daily_premium_bt as dpbt
import daily_premium_api as dpapi
import gold_condor_paper as gcp
import iron_condor_api as icapi
import iron_condor_paper as icp
import twin_spreads_api as tsapi

router = APIRouter(prefix="/combo", tags=["combined backtest"])
MAX_BACKTEST_DAYS = 800
HISTORY_FROM = date(2025, 1, 1)
_jobs = {}
_jobs_lock = threading.Lock()


class CondorPartIn(icapi.SettingsIn):
    """Iron condor / Iron butterfly / Gold condor rules (as their own backtest takes them) and the share of the pot."""
    share_pct: float = Field(100.0, gt=0, le=100)


class DpPartIn(dpapi.BacktestRulesIn):
    """Daily premium rules (as its own backtest takes them) and the share of the pot."""
    share_pct: float = Field(100.0, gt=0, le=100)


class TsPartIn(tsapi.BacktestRulesIn):
    """Twin spreads rules (as its own backtest takes them); share_pct only labels its part (fixed $ per spread)."""
    share_pct: float = Field(100.0, gt=0, le=100)


class ComboIn(BaseModel):
    from_date: date
    to_date: date
    start_capital: float = Field(1000.0, gt=0)
    ic: Optional[CondorPartIn] = None    # left out = not in the test
    fly: Optional[CondorPartIn] = None
    dp: Optional[DpPartIn] = None
    gc: Optional[CondorPartIn] = None
    ts: Optional[TsPartIn] = None


def _rules(part, model, **fixed):
    return model(**{**part.model_dump(exclude_unset=True, exclude={"share_pct"}), **fixed})


def _run_job(job_id, from_date, to_date, parts, capital):
    def progress(key, done, total):
        with _jobs_lock:
            j = _jobs[job_id]
            j["parts"][key] = {"done": done, "total": total}
            j["done"] = sum(p["done"] for p in j["parts"].values())
            j["total"] = sum(p["total"] for p in j["parts"].values())
            j["running"] = key
    try:
        rep = combo_bt.run_backtest(from_date, to_date, parts, capital, progress, upto_now=True)
        with _jobs_lock:
            _jobs[job_id].update(status="done", report=rep, running=None)
    except Exception as e:
        app_logger.log_error("combo", f"Combined backtest failed: {e}", {"traceback": traceback.format_exc()})
        with _jobs_lock:
            _jobs[job_id].update(status="error", error=str(e), running=None)


@router.post("/backtest", summary="Start a combined Iron condor + Iron butterfly + Daily premium + Gold condor "
                                  "+ Twin spreads backtest from one pot")
def start_backtest(body: ComboIn):
    if body.to_date < body.from_date:
        raise HTTPException(400, "to_date must not be before from_date.")
    if body.to_date > dpbt.latest_to_date():        # today (IST) runs up to now
        raise HTTPException(400, "to_date cannot be in the future.")
    if (body.to_date - body.from_date).days > MAX_BACKTEST_DAYS:
        raise HTTPException(400, f"Max {MAX_BACKTEST_DAYS} days per backtest.")
    if body.from_date < HISTORY_FROM:
        raise HTTPException(400, f"Option history starts on {HISTORY_FROM:%d %b %Y}.")
    if not (body.ic or body.fly or body.dp or body.gc or body.ts):
        raise HTTPException(400, "Pick at least one strategy.")
    gold_from = date.fromisoformat(combo_bt.GOLD_FROM)
    if body.gc and not (body.ic or body.fly or body.dp or body.ts) and body.to_date < gold_from:
        raise HTTPException(400, f"Gold condor options start on {gold_from:%d %b %Y}.")
    parts = {}
    for k, part in (("ic", body.ic), ("fly", body.fly)):
        if part:
            rules = _rules(part, icapi.SettingsIn, structure=combo_bt.CONDOR_STRUCTURE[k])
            parts[k] = {"settings": icapi.backtest_settings(icp.SECTION, rules), "share_pct": part.share_pct}
    if body.dp:
        parts["dp"] = {"settings": dpapi.backtest_settings(_rules(body.dp, dpapi.BacktestRulesIn)),
                       "share_pct": body.dp.share_pct}
    if body.gc:
        parts["gc"] = {"settings": icapi.backtest_settings(gcp.SECTION, _rules(body.gc, icapi.SettingsIn)),
                       "share_pct": body.gc.share_pct}
    if body.ts:
        try:
            parts["ts"] = {"settings": tsapi.backtest_settings(body.ts), "share_pct": body.ts.share_pct}
        except ValueError as e:
            raise HTTPException(400, f"Twin spreads: {e}")
    job_id = uuid.uuid4().hex[:12]
    now = datetime.now(timezone.utc)
    with _jobs_lock:
        for k in [k for k, j in _jobs.items() if j["started"] < now - timedelta(hours=6)]:
            _jobs.pop(k, None)
        _jobs[job_id] = {"status": "running", "done": 0, "total": 0, "running": None,
                         "parts": {k: {"done": 0, "total": 0} for k in parts}, "started": now,
                         "settings": {k: p["settings"] for k, p in parts.items()},
                         "shares": {k: p["share_pct"] for k, p in parts.items()},
                         "start_capital": body.start_capital}
    threading.Thread(target=_run_job, daemon=True,
                     args=(job_id, body.from_date.isoformat(), body.to_date.isoformat(), parts,
                           body.start_capital)).start()
    return {"job_id": job_id}


@router.get("/backtest/{job_id}", summary="Combined backtest progress, then the report")
def get_backtest(job_id: str):
    with _jobs_lock:
        j = _jobs.get(job_id)
        if j is None:
            raise HTTPException(404, "Unknown or expired backtest job.")
        return {k: (v.isoformat() if isinstance(v, datetime) else v) for k, v in j.items()}
