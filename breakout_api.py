"""Breakout strategy endpoints - the Breakouts chart page.

  GET /breakout/levels?symbol=BTCUSD   closed 1H candles, the 200 MA and every
                                       line the strategy trades on the next
                                       candle (trendlines, support / resistance,
                                       range, 200 MA, patterns), plus the signal
                                       on the last closed candle, if any
  POST /breakout/backtest              start a backtest with the current settings
                                       ({from_date, to_date}) -> {job_id}
  GET  /breakout/backtest/{job_id}     running / done (summary) / error
  GET  /breakout/backtest/{job_id}/pdf the finished backtest as a PDF report

A backtest replays every symbol hour by hour (the plans are the slow part:
minutes for months of data), so it runs in the background and the page polls.

The lines come from strategy_core.live_signal with the Breakout strategy -
exactly what the scheduler would trade and the backtest replays.
"""
import os
import threading
import traceback
import uuid
from datetime import date, datetime, timedelta, timezone

import pandas as pd
from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import FileResponse
from pydantic import BaseModel

import app_logger
import strategy_core
from listing import IST
from smc_api import _candles, _ensure_fresh
from strategy_bo import Breakout

router = APIRouter(prefix="/breakout", tags=["breakout"])


def _unix(t):
    ts = pd.Timestamp(t)
    if ts.tzinfo is None:
        ts = ts.tz_localize("UTC")
    return int(ts.timestamp())


def _draw(d):
    """Times in a line's drawing info -> unix seconds."""
    out = {}
    for k, v in (d or {}).items():
        if k in ("from", "to") and v:
            out[k] = [_unix(v[0]), float(v[1])]
        elif k in ("points", "edge"):
            out[k] = [[_unix(t), float(p)] for t, p in v]
        else:
            out[k] = v
    return out


@router.get("/levels", summary="Breakout lines for one symbol (1H) and the candles to draw them on")
def levels(symbol: str = Query(...), bars: int = Query(300, ge=60, le=600),
           refresh: bool = Query(False, description="Fetch fresh candles first")):
    symbol = symbol.upper()
    if symbol not in strategy_core.SYMBOLS:
        raise HTTPException(400, f"symbol must be one of {strategy_core.SYMBOLS}")
    try:
        _ensure_fresh(force=refresh)
    except Exception as e:
        raise HTTPException(502, f"Could not fetch candles: {e}") from e
    df_1h, df_4h = _candles(symbol)
    strat = Breakout.configured()          # the settings the scheduler trades with
    sig = strategy_core.live_signal(strat, symbol, df_1h, df_4h)
    plan = sig["next_plan"] or {}
    closed = strategy_core.closed_only(df_1h, strategy_core.H1)
    ma = closed["close"].rolling(200).mean()
    tail = closed.tail(bars)
    setup = sig["setup"]
    return {
        "symbol": symbol,
        "last_closed_bar": sig["bar_time"],
        "price": plan.get("close"),
        "atr": plan.get("atr"),
        "candles": [{"t": _unix(r.datetime), "o": r.open, "h": r.high, "l": r.low, "c": r.close}
                    for r in tail.itertuples()],
        "ma200": [{"t": _unix(t), "v": float(v)} for t, v in zip(tail["datetime"], ma.loc[tail.index]) if v == v],
        "lines": [{**{k: v for k, v in ln.items() if k != "draw"}, "draw": _draw(ln.get("draw"))}
                  for ln in plan.get("lines", [])],
        "signal": ({"side": setup["side"], "line": setup.get("line"), "kind": setup.get("setup"),
                    "entry": setup["entry_price"], "sl": setup["sl"], "t1": setup["t1"], "t2": setup["t2"],
                    "t3": setup["t3"], "bar_time": sig["bar_time"]} if setup else None),
        "strategy": strat.label,
        "trades": {"signals": sorted(strat.signals), "trend": strat.trend, "break_min": strat.break_min,
                   "t1_r": strat.t1_r, "stop_atr": strat.stop_atr, "vol_mult": strat.vol_mult},
        "ts": datetime.now(timezone.utc).isoformat(),
    }


# ---------------------------------------------------------------- backtest
MAX_BACKTEST_DAYS = 400
_jobs = {}
_jobs_lock = threading.Lock()


class BacktestIn(BaseModel):
    from_date: date
    to_date: date


def _run_job(job_id, from_date, to_date):
    try:
        summary, trades, _curve, _ = strategy_core.run_backtest(Breakout.configured(), str(from_date), str(to_date))
        with _jobs_lock:
            _jobs[job_id].update(status="done", summary=summary, finished=datetime.now(timezone.utc))
        app_logger.log_info("backtest", "Breakout backtest computed",
                            {"from_date": str(from_date), "to_date": str(to_date), "total_trades": summary["total_trades"]})
    except Exception as e:
        app_logger.log_error("backtest", f"Breakout backtest failed: {e}", {"traceback": traceback.format_exc()})
        with _jobs_lock:
            _jobs[job_id].update(status="error", error=str(e))


@router.post("/backtest", summary="Start a Breakout backtest with the current settings")
def start_backtest(body: BacktestIn):
    if body.to_date <= body.from_date:
        raise HTTPException(400, "to_date must be after from_date.")
    if body.to_date > datetime.now(IST).date():
        raise HTTPException(400, "to_date cannot be in the future.")
    if (body.to_date - body.from_date).days > MAX_BACKTEST_DAYS:
        raise HTTPException(400, f"Date range too large - max {MAX_BACKTEST_DAYS} days.")
    job_id = uuid.uuid4().hex[:12]
    now = datetime.now(timezone.utc)
    with _jobs_lock:
        for k in [k for k, j in _jobs.items() if j["started"] < now - timedelta(hours=6)]:
            _jobs.pop(k, None)
        if sum(1 for j in _jobs.values() if j["status"] == "running") >= 2:
            raise HTTPException(429, "Two backtests are already running - wait for one to finish.")
        _jobs[job_id] = {"status": "running", "started": now, "from_date": str(body.from_date),
                         "to_date": str(body.to_date)}
    threading.Thread(target=_run_job, args=(job_id, body.from_date, body.to_date), daemon=True).start()
    return {"job_id": job_id}


@router.get("/backtest/{job_id}", summary="Breakout backtest: running, done (summary) or error")
def get_backtest(job_id: str):
    with _jobs_lock:
        j = _jobs.get(job_id)
        if not j:
            raise HTTPException(404, "Unknown or expired backtest job - run it again.")
        j = dict(j)
    out = {"status": j["status"], "from_date": j["from_date"], "to_date": j["to_date"],
           "elapsed_s": int(((j.get("finished") or datetime.now(timezone.utc)) - j["started"]).total_seconds())}
    if j["status"] == "done":
        out["summary"] = j["summary"]
    if j["status"] == "error":
        out["error"] = j["error"]
    return out


@router.get("/backtest/{job_id}/pdf", summary="The finished Breakout backtest as a PDF report",
            response_class=FileResponse)
def backtest_pdf(job_id: str):
    import build_backtest_pdf
    with _jobs_lock:
        j = _jobs.get(job_id)
    if not j or j["status"] != "done":
        raise HTTPException(404, "Unknown, unfinished or expired backtest job - run the backtest again.")
    try:
        out_pdf = build_backtest_pdf.main(j["summary"]["run_id"])
    except Exception as e:
        app_logger.log_error("backtest", f"Breakout backtest PDF failed: {e}", {"traceback": traceback.format_exc()})
        raise HTTPException(502, f"Breakout backtest PDF failed: {e}") from e
    return FileResponse(out_pdf, media_type="application/pdf", filename=os.path.basename(out_pdf))
