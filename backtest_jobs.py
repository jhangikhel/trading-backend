"""Background backtests for the dashboard's Price Action, SMC and Portfolio
pages.

A backtest over up to strategy_core.MAX_DAYS days analyses every candle of
every symbol, so the first run of a long range takes minutes - longer than a
web request may stay open. The page starts a job and asks for it until it is
done:

  GET /backtest-jobs/start?kind=price_action|smc|portfolio&from_date=&to_date=&timeframe=
        -> {job_id}. The same request again while it runs returns the same job.
  GET /backtest-jobs/{job_id}
        -> {status: running | done | error, elapsed_s, [result], [error]}

Both are GET like /backtest/data (which computes the same thing in one
request), so viewers can run backtests too. Finished runs are stored
(analysis_store) as always; jobs are kept in memory for a few hours.
"""
import threading
import traceback
import uuid
from datetime import date, datetime, timedelta, timezone

from fastapi import APIRouter, HTTPException, Query

import app_logger
import strategy_core
from listing import IST

router = APIRouter(prefix="/backtest-jobs", tags=["backtest"])
MAX_RUNNING = 2                     # each run already uses every core
KEEP = timedelta(hours=6)
LABELS = {"price_action": "Price Action", "smc": "SMC", "portfolio": "Portfolio"}
_jobs = {}
_lock = threading.Lock()


def check_dates(from_date, to_date, timeframe="1h"):
    """The date rules of every candle backtest (HTTP 400 if broken)."""
    if to_date <= from_date:
        raise HTTPException(400, "to_date must be after from_date.")
    # Dates are India days (IST): "today" is today in India, which is a day
    # ahead of UTC between 00:00 and 05:30 IST.
    if to_date > datetime.now(IST).date():
        raise HTTPException(400, "to_date cannot be in the future.")
    why = strategy_core.check_timeframe(timeframe, from_date, to_date)
    if why:
        raise HTTPException(400, why)


def _compute(kind, from_date, to_date, timeframe):
    if kind == "price_action":
        import backtest
        return backtest.run_backtest(from_date, to_date, timeframe=timeframe)
    if kind == "smc":
        import smc_backtest
        return smc_backtest.run_backtest(from_date, to_date, timeframe=timeframe)
    import portfolio_backtest
    return portfolio_backtest.run_portfolio_backtest(from_date, to_date, timeframe=timeframe)


def _run(job_id, kind, from_date, to_date, timeframe):
    info = {"from_date": from_date, "to_date": to_date, "timeframe": timeframe}
    try:
        summary, trades, curve, _ = _compute(kind, from_date, to_date, timeframe)
        done = {"status": "done", "result": {"summary": summary, "trades": trades, "equity_curve": curve}}
        app_logger.log_info("backtest", f"{LABELS[kind]} backtest computed",
                            {**info, "total_trades": summary["total_trades"]})
    except Exception as e:
        app_logger.log_error("backtest", f"{LABELS[kind]} backtest failed: {e}",
                             {**info, "traceback": traceback.format_exc()})
        done = {"status": "error", "error": f"{LABELS[kind]} backtest failed: {e}"}
    with _lock:
        _jobs[job_id].update(done, finished=datetime.now(timezone.utc))


@router.get("/start", summary="Start a backtest in the background")
def start(kind: str = Query(..., pattern="^(price_action|smc|portfolio)$"),
          from_date: date = Query(...), to_date: date = Query(...),
          timeframe: str = Query("1h", pattern="^(15m|1h|4h)$")):
    check_dates(from_date, to_date, timeframe)
    key = (kind, str(from_date), str(to_date), timeframe)
    now = datetime.now(timezone.utc)
    with _lock:
        for k in [k for k, j in _jobs.items() if j["status"] != "running" and j["finished"] < now - KEEP]:
            _jobs.pop(k)
        running = {k: j for k, j in _jobs.items() if j["status"] == "running"}
        for k, j in running.items():
            if j["key"] == key:
                return {"job_id": k}
        if len(running) >= MAX_RUNNING:
            raise HTTPException(429, "Two backtests are already running - wait for one to finish.")
        job_id = uuid.uuid4().hex[:12]
        _jobs[job_id] = {"status": "running", "key": key, "started": now}
    threading.Thread(target=_run, args=(job_id, *key), daemon=True).start()
    return {"job_id": job_id}


@router.get("/{job_id}", summary="A background backtest: running, done (result) or error")
def get(job_id: str):
    with _lock:
        j = dict(_jobs.get(job_id) or {})
    if not j:
        raise HTTPException(404, "This backtest is no longer available (the server restarted or it expired) - run it again.")
    out = {"status": j["status"],
           "elapsed_s": int(((j.get("finished") or datetime.now(timezone.utc)) - j["started"]).total_seconds())}
    for k in ("result", "error"):
        if k in j:
            out[k] = j[k]
    return out
