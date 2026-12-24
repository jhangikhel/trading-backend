"""Build-up break strategy endpoints - the Build-up break chart page (4H only).

  GET /buildup/levels?symbol=BTCUSD    closed 4H candles, the 4H EMA20, the
                                       build-up(s) the next candle can break
                                       (cluster, trigger, stop), the daily trend,
                                       the signal on the last closed candle and
                                       the signals on the candles shown
  POST /buildup/backtest               start a backtest ({from_date, to_date}) -> {job_id}
  GET  /buildup/backtest/{job_id}      running / done (summary) / error
  GET  /buildup/backtest/{job_id}/pdf  the finished backtest as a PDF report

The plan and signal come from the same strategy_core steps the scheduler
(live_signal, timeframe "4h") and the 4h backtest use, on Delta's 4H and
daily candles.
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
import backtest_jobs
import fetch_data
import strategy_bu
import strategy_core
from analyze import ema
from strategy_bu import BuildUp

router = APIRouter(prefix="/buildup", tags=["buildup"])

TIMEFRAME = "4h"
H4_SECONDS, D1_SECONDS = 14400, 86400
CACHE_SECONDS = 60
_cache = {}                        # (symbol, bars) -> (time, data)
_memo = {}                         # symbol -> {closed candle time: (prepared candle, plan for the next one)}
MEMO_BARS = 700
_lock = threading.Lock()


def _unix(t):
    ts = pd.Timestamp(t)
    if ts.tzinfo is None:
        ts = ts.tz_localize("UTC")
    return int(ts.timestamp())


def _setup_out(setup, bar_time):
    return {"side": setup["side"], "entry": setup["entry_price"], "sl": setup["sl"], "t1": setup["t1"],
            "t2": setup["t2"], "t3": setup["t3"], "trigger": setup.get("trigger"), "box_top": setup.get("box_top"),
            "box_bottom": setup.get("box_bottom"), "box_bars": setup.get("box_bars"),
            "confluence": setup.get("confluence"), "bar_time": bar_time, "t": _unix(bar_time)}


def _box_out(bx):
    return {"side": bx["side"], "bars": bx["bars"], "start": _unix(bx["start"]), "top": bx["top"],
            "bottom": bx["bottom"], "trigger": bx["trigger"], "stop": bx["stop"]}


def _compute(symbol, bars):
    """Delta's 4H + daily candles -> the plan for the next candle and the decisions on the candles shown."""
    strat = BuildUp()
    df_4h = fetch_data.fetch_candles(symbol, "4h", H4_SECONDS * (strategy_core.TRAIL_WINDOW_1H + bars + 10))
    df_1d = fetch_data.fetch_candles(symbol, "1d", D1_SECONDS * 400)
    closed = strategy_core.closed_only(df_4h, strategy_core.H4)
    daily = strategy_core.closed_only(df_1d, strategy_core.D1)
    win = strategy_core._Windows(closed, daily, strategy_core.D1)
    closed = win.df_1h
    n = len(closed)
    if n < 2:
        raise RuntimeError("not enough 4H candles")
    first = max(1, n - bars)
    with _lock:
        memo = dict(_memo.get(symbol) or {})
    # (prepared candle i, plan for candle i + 1): the backtest's steps; a closed candle's are kept, so a
    # page load only computes the candles that closed since the last one
    analysed = {}
    for i in range(first - 1, n):
        t = str(closed["datetime"].iloc[i])
        if t not in memo:
            prepared = win.h1(i)
            memo[t] = (prepared.iloc[-1], strategy_core.plan_at(strat, symbol, win, i, prepared_h1=prepared))
        analysed[i] = memo[t]
    with _lock:
        _memo[symbol] = {k: memo[k] for k in sorted(memo)[-MEMO_BARS:]}
    signals, last = [], None
    for i in range(first, n):
        d = strategy_core.decide(strat, analysed[i - 1][1], analysed[i][0])
        if d["setup"]:
            signals.append(_setup_out(d["setup"], d["bar_time"]))
        last = d
    plan = analysed[n - 1][1]                                   # for the next candle
    tested = len((analysed[n - 2][1] or {}).get("boxes", [])) if n >= 2 and (n - 2) in analysed else 0
    tail = closed.iloc[first:n]
    e20 = ema(closed["close"], 20)
    return {"strat": strat, "plan": plan or {}, "last": last, "tested": tested, "signals": signals, "tail": tail,
            "ema20": e20.loc[tail.index], "daily": daily}


def _daily_trend(daily):
    """The daily candles' EMA20 / EMA50 / close the trend reads (on the 300 closed days the strategy sees)."""
    d = daily.tail(strategy_core.TRAIL_WINDOW_4H).reset_index(drop=True)
    if len(d) < strategy_bu.TREND_MIN_BARS:
        return None
    e20, e50 = ema(d["close"], 20), ema(d["close"], 50)
    return {"date": str(pd.Timestamp(d["datetime"].iloc[-1]).date()), "close": float(d["close"].iloc[-1]),
            "ema20": float(e20.iloc[-1]), "ema50": float(e50.iloc[-1])}


@router.get("/levels", summary="Build-up break: 4H candles, the build-up the next candle can break, the daily trend")
def levels(symbol: str = Query(...), bars: int = Query(300, ge=60, le=600),
           refresh: bool = Query(False, description="Skip the 60 s cache")):
    symbol = symbol.upper()
    if symbol not in strategy_core.SYMBOLS:
        raise HTTPException(400, f"symbol must be one of {strategy_core.SYMBOLS}")
    key = (symbol, bars)
    with _lock:
        hit = _cache.get(key)
    if hit and not refresh and (datetime.now(timezone.utc) - hit[0]).total_seconds() < CACHE_SECONDS:
        return hit[1]
    try:
        r = _compute(symbol, bars)
    except Exception as e:
        raise HTTPException(502, f"Could not fetch candles: {e}") from e
    plan, last, strat, tail = r["plan"], r["last"], r["strat"], r["tail"]
    setup = last["setup"] if last else None
    out = {
        "symbol": symbol,
        "timeframe": TIMEFRAME,
        "last_closed_bar": last["bar_time"] if last else None,
        "price": plan.get("close"),
        "atr": plan.get("atr"),
        "trend": plan.get("trend"),
        "daily": _daily_trend(r["daily"]),
        "candles": [{"t": _unix(x.datetime), "o": x.open, "h": x.high, "l": x.low, "c": x.close}
                    for x in tail.itertuples()],
        "ema20": [{"t": _unix(t), "v": float(v)} for t, v in zip(tail["datetime"], r["ema20"]) if v == v],
        "boxes": [_box_out(bx) for bx in plan.get("boxes", [])],
        "signal": _setup_out(setup, last["bar_time"]) if setup else None,
        "last_decision": last["reason"] if last else None,
        # the last closed candle: entry / filtered (broke a build-up, skipped) / no_touch / no_plan, and how
        # many build-ups it could break
        "last_check": {"kind": last["kind"], "boxes": r["tested"], "bar_time": last["bar_time"]} if last else None,
        "signals": r["signals"],
        "strategy": strat.label,
        "rules": {"trend": strat.trend, "chase_atr": strat.chase, "max_risk_atr": strat.max_risk_atr,
                  "targets_r": list(strat.targets_r), "box_max_atr": strategy_bu.BOX_MAX_ATR,
                  "box_bars": [strategy_bu.BOX_MIN_BARS, strategy_bu.BOX_MAX_BARS],
                  "slope_min_atr": strategy_bu.SLOPE_MIN, "hold_hours": strategy_bu.HOLD_HOURS},
        "ts": datetime.now(timezone.utc).isoformat(),
    }
    with _lock:
        _cache[key] = (datetime.now(timezone.utc), out)
    return out


# ---------------------------------------------------------------- backtest
_jobs = {}
_jobs_lock = threading.Lock()


class BacktestIn(BaseModel):
    from_date: date
    to_date: date


def _run_job(job_id, from_date, to_date):
    try:
        summary, _trades, _curve, _ = strategy_core.run_backtest(BuildUp(), str(from_date), str(to_date),
                                                                 timeframe=TIMEFRAME)
        with _jobs_lock:
            _jobs[job_id].update(status="done", summary=summary, finished=datetime.now(timezone.utc))
        app_logger.log_info("backtest", "Build-up break backtest computed",
                            {"from_date": str(from_date), "to_date": str(to_date),
                             "total_trades": summary["total_trades"]})
    except Exception as e:
        app_logger.log_error("backtest", f"Build-up break backtest failed: {e}", {"traceback": traceback.format_exc()})
        with _jobs_lock:
            _jobs[job_id].update(status="error", error=str(e))


@router.post("/backtest", summary="Start a Build-up break backtest (4H candles, daily trend)")
def start_backtest(body: BacktestIn):
    backtest_jobs.check_dates(body.from_date, body.to_date, TIMEFRAME)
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


@router.get("/backtest/{job_id}", summary="Build-up break backtest: running, done (summary) or error")
def get_backtest(job_id: str):
    with _jobs_lock:
        j = _jobs.get(job_id)
        if not j:
            raise HTTPException(404, "Unknown or expired backtest job - run it again.")
        j = dict(j)
    out = {"status": j["status"], "from_date": j["from_date"], "to_date": j["to_date"], "timeframe": TIMEFRAME,
           "elapsed_s": int(((j.get("finished") or datetime.now(timezone.utc)) - j["started"]).total_seconds())}
    if j["status"] == "done":
        out["summary"] = j["summary"]
    if j["status"] == "error":
        out["error"] = j["error"]
    return out


@router.get("/backtest/{job_id}/pdf", summary="The finished Build-up break backtest as a PDF report",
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
        app_logger.log_error("backtest", f"Build-up break backtest PDF failed: {e}",
                             {"traceback": traceback.format_exc()})
        raise HTTPException(502, f"Build-up break backtest PDF failed: {e}") from e
    return FileResponse(out_pdf, media_type="application/pdf", filename=os.path.basename(out_pdf))
