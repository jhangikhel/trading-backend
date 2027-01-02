"""
Combined backtest endpoints (combo_bt.py): Iron condor + Iron butterfly + Daily premium + DP Overnight
+ DP 21:30 trend + Gold condor + Twin spreads
+ Ladder spreads + Price Action patterns from one pot.

POST /combo/backtest       start it in the background -> {job_id}
GET  /combo/backtest/{id}  progress (per strategy too), then the report

Each strategy's part takes the same rules as its own backtest endpoint and builds its settings the
same way (saved settings + the rules sent + the live contracts cap), plus share_pct: the % of the
pot it sizes its trades from, all of them a % of the balance at the start of each day, as their own
backtests do (100 = that strategy's own backtest from the same starting amount); a condor with a
fixed amount set (account_usd): of the starting pot.

pot "split" (default): every strategy keeps its own part of the pot. "shared": all of them size from the whole pot,
share_pct % of it each (sizes, which need not add up to 100), and compound together (combo_bt, shared).

all_live: without the trades that can't be opened when all the picked strategies trade live at once (one needs an option
another one's open trade holds; combo_bt.live_day).

Iron condor (ic) and Iron butterfly (fly) are both run on the BTC/ETH Iron condor section, each with
its structure fixed (combo_bt.CONDOR_STRUCTURE) whatever the body says.
"""
import threading
import traceback
import uuid
from datetime import date, datetime, timedelta, timezone
from typing import Literal, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

import app_logger
import combo_bt
import daily_premium_bt as dpbt
import daily_premium_api as dpapi
import dp_evening_bt as evening
import gold_condor_paper as gcp
import iron_condor_api as icapi
import iron_condor_paper as icp
import ladder_spreads_api as lsapi
import pattern_trades_api as ppapi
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


class EveningPartIn(BaseModel):
    """DP Overnight / DP 21:30 trend: their rules are fixed; the sizes (default: the saved ones, for the whole
    evening) and the share of the pot."""
    risk_pct: Optional[float] = Field(None, ge=0.5, le=50)
    max_loss_usd: Optional[float] = Field(None, ge=10)      # sent as null = no $ limit
    double_after_losses: Optional[bool] = None
    saturday_x: Optional[float] = Field(None, ge=1, le=3)   # DP 21:30 trend: x the contracts on a Saturday expiry
    share_pct: float = Field(100.0, gt=0, le=100)


class TsPartIn(tsapi.BacktestRulesIn):
    """Twin spreads rules (as its own backtest takes them); sized as a % of its part of the pot."""
    share_pct: float = Field(100.0, gt=0, le=100)


class LsPartIn(lsapi.BacktestRulesIn):
    """Ladder spreads rules (as its own backtest takes them); sized as a % of its part of the pot."""
    share_pct: float = Field(100.0, gt=0, le=100)


class PpPartIn(ppapi.BacktestRulesIn):
    """Price Action patterns rules (as its own backtest takes them); each trade risks risk_pct % of its part of the pot."""
    share_pct: float = Field(100.0, gt=0, le=100)


class ComboIn(BaseModel):
    from_date: date
    to_date: date
    start_capital: float = Field(1000.0, gt=0)
    pot: Literal["split", "shared"] = "split"
    all_live: bool = False
    ic: Optional[CondorPartIn] = None    # left out = not in the test
    fly: Optional[CondorPartIn] = None
    dp: Optional[DpPartIn] = None
    ov: Optional[EveningPartIn] = None
    t21: Optional[EveningPartIn] = None
    gc: Optional[CondorPartIn] = None
    ts: Optional[TsPartIn] = None
    ls: Optional[LsPartIn] = None
    pp: Optional[PpPartIn] = None


def _rules(part, model, **fixed):
    return model(**{**part.model_dump(exclude_unset=True, exclude={"share_pct"}), **fixed})


def _evening_settings(key, part):
    """The strategy's settings now with the part's sizes over them."""
    over = part.model_dump(exclude_unset=True, exclude={"share_pct"})
    return {**evening.live_settings(key), **{k: v for k, v in over.items() if v is not None or k == "max_loss_usd"}}


def _run_job(job_id, from_date, to_date, parts, capital, shared=False, all_live=False):
    def progress(key, done, total):
        with _jobs_lock:
            j = _jobs[job_id]
            j["parts"][key] = {"done": done, "total": total}
            j["done"] = sum(p["done"] for p in j["parts"].values())
            j["total"] = sum(p["total"] for p in j["parts"].values())
            j["running"] = key
    try:
        rep = combo_bt.run_backtest(from_date, to_date, parts, capital, progress, upto_now=True, shared=shared,
                                    all_live=all_live)
        with _jobs_lock:
            _jobs[job_id].update(status="done", report=rep, running=None)
    except Exception as e:
        app_logger.log_error("combo", f"Combined backtest failed: {e}", {"traceback": traceback.format_exc()})
        with _jobs_lock:
            _jobs[job_id].update(status="error", error=str(e), running=None)


@router.post("/backtest", summary="Start a combined backtest of the strategies from one pot")
def start_backtest(body: ComboIn):
    if body.to_date < body.from_date:
        raise HTTPException(400, "to_date must not be before from_date.")
    if body.to_date > dpbt.latest_to_date():        # today (IST) runs up to now
        raise HTTPException(400, "to_date cannot be in the future.")
    if (body.to_date - body.from_date).days > MAX_BACKTEST_DAYS:
        raise HTTPException(400, f"Max {MAX_BACKTEST_DAYS} days per backtest.")
    if body.from_date < HISTORY_FROM:
        raise HTTPException(400, f"Option history starts on {HISTORY_FROM:%d %b %Y}.")
    picked = [k for k in combo_bt.ORDER if getattr(body, k)]
    if not picked:
        raise HTTPException(400, "Pick at least one strategy.")
    gold_from = date.fromisoformat(combo_bt.GOLD_FROM)
    if picked == ["gc"] and body.to_date < gold_from:
        raise HTTPException(400, f"Gold condor options start on {gold_from:%d %b %Y}.")
    parts = {}
    for k, part in (("ic", body.ic), ("fly", body.fly)):
        if part:
            rules = _rules(part, icapi.SettingsIn, structure=combo_bt.CONDOR_STRUCTURE[k])
            parts[k] = {"settings": icapi.backtest_settings(icp.SECTION, rules), "share_pct": part.share_pct}
    if body.dp:
        parts["dp"] = {"settings": dpapi.backtest_settings(_rules(body.dp, dpapi.BacktestRulesIn)),
                       "share_pct": body.dp.share_pct}
    for k in evening.KEYS:
        if getattr(body, k):
            parts[k] = {"settings": _evening_settings(k, getattr(body, k)), "share_pct": getattr(body, k).share_pct}
    if body.gc:
        parts["gc"] = {"settings": icapi.backtest_settings(gcp.SECTION, _rules(body.gc, icapi.SettingsIn)),
                       "share_pct": body.gc.share_pct}
    if body.ts:
        try:
            parts["ts"] = {"settings": tsapi.backtest_settings(body.ts), "share_pct": body.ts.share_pct}
        except ValueError as e:
            raise HTTPException(400, f"Twin spreads: {e}")
    if body.ls:
        try:
            parts["ls"] = {"settings": lsapi.backtest_settings(body.ls), "share_pct": body.ls.share_pct}
        except ValueError as e:
            raise HTTPException(400, f"Ladder spreads: {e}")
    if body.pp:
        try:
            parts["pp"] = {"settings": ppapi.backtest_settings(body.pp), "share_pct": body.pp.share_pct}
        except ValueError as e:
            raise HTTPException(400, f"Price Action patterns: {e}")
    job_id = uuid.uuid4().hex[:12]
    now = datetime.now(timezone.utc)
    with _jobs_lock:
        for k in [k for k, j in _jobs.items() if j["started"] < now - timedelta(hours=6)]:
            _jobs.pop(k, None)
        _jobs[job_id] = {"status": "running", "done": 0, "total": 0, "running": None,
                         "parts": {k: {"done": 0, "total": 0} for k in parts}, "started": now,
                         "settings": {k: p["settings"] for k, p in parts.items()},
                         "shares": {k: p["share_pct"] for k, p in parts.items()},
                         "start_capital": body.start_capital, "pot": body.pot, "all_live": body.all_live}
    threading.Thread(target=_run_job, daemon=True,
                     args=(job_id, body.from_date.isoformat(), body.to_date.isoformat(), parts,
                           body.start_capital, body.pot == "shared", body.all_live)).start()
    return {"job_id": job_id}


@router.get("/backtest/{job_id}", summary="Combined backtest progress, then the report")
def get_backtest(job_id: str):
    with _jobs_lock:
        j = _jobs.get(job_id)
        if j is None:
            raise HTTPException(404, "Unknown or expired backtest job.")
        return {k: (v.isoformat() if isinstance(v, datetime) else v) for k, v in j.items()}
