"""
SMC (order blocks + fair value gaps) endpoints - the SMC page and its backtest page.

  GET /smc/setups[?refresh=true]       current plan per symbol: 4H trend, fresh zones,
                                       entry / SL / T1-T3 of the active setup
  GET /smc/candles?symbol=BTCUSD       closed 1H candles for the setup chart
  GET /smc/backtest/data?from_date=&to_date=   run the SMC backtest (JSON, stored -
                                       the trade log / by-symbol grids page through
                                       /backtest/runs/{run_id}/... like price action)
  GET /smc/backtest/pdf?from_date=&to_date=[&run_id=]   the same backtest as a PDF report

The plans come from strategy_core.live_signal - exactly what the scheduler
trades and the backtest replays.
"""
import os
import re
import threading
import time
import traceback
from datetime import date, datetime, timezone

import pandas as pd
from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import FileResponse

import app_logger
import fetch_data
import smc_backtest
import strategy_core
from smc import SMC
from listing import IST

router = APIRouter(prefix="/smc", tags=["smc"])
DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
MAX_BACKTEST_DAYS = 180
STALE_SECONDS = 15 * 60      # candles older than this are re-fetched
_fetch_lock = threading.Lock()


def _candles(symbol):
    p1, p4 = (os.path.join(DATA_DIR, f"{symbol}_{r}.csv") for r in ("1h", "4h"))
    return (pd.read_csv(p1, parse_dates=["datetime"]), pd.read_csv(p4, parse_dates=["datetime"]))


def _ensure_fresh(force=False):
    """The scheduler refreshes data/ every 10 minutes; fetch here only if it's stale."""
    p = os.path.join(DATA_DIR, f"{strategy_core.SYMBOLS[0]}_1h.csv")
    stale = not os.path.exists(p) or time.time() - os.path.getmtime(p) > STALE_SECONDS
    if force or stale:
        with _fetch_lock:
            fetch_data.main()


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return v


@router.get("/setups", summary="Current SMC setup per symbol (trend, fresh zones, entry/SL/targets)")
def setups(refresh: bool = Query(False, description="Fetch fresh candles first")):
    try:
        _ensure_fresh(force=refresh)
    except Exception as e:
        raise HTTPException(502, f"Could not fetch candles: {e}") from e
    items = []
    for symbol in strategy_core.SYMBOLS:
        try:
            df_1h, df_4h = _candles(symbol)
            sig = strategy_core.live_signal(SMC(), symbol, df_1h, df_4h)
            plan = sig["next_plan"] or {}
            setup = plan.get("buy") or plan.get("sell")
            side = "buy" if plan.get("buy") else ("sell" if plan.get("sell") else None)
            items.append({
                "symbol": symbol, "last_closed_bar": sig["bar_time"], "price": _num(plan.get("current_price")),
                "trend_4h": plan.get("trend_4h"), "bias": plan.get("bias"), "confluence": plan.get("confluence"),
                "atr": _num(plan.get("atr")), "side": side,
                "setup": {k: _num(v) for k, v in (setup or {}).items()} or None,
                "zones": plan.get("zones") or [],
                "signal_on_last_bar": bool(sig["setup"]),
            })
        except Exception as e:
            items.append({"symbol": symbol, "error": str(e)})
    return {"items": items, "strategy": SMC().label, "ts": datetime.now(timezone.utc).isoformat()}


@router.get("/candles", summary="Closed 1H candles for the SMC chart")
def candles(symbol: str = Query(...), bars: int = Query(150, ge=20, le=400)):
    symbol = symbol.upper()
    if symbol not in strategy_core.SYMBOLS:
        raise HTTPException(400, f"symbol must be one of {strategy_core.SYMBOLS}")
    df_1h, _ = _candles(symbol)
    df = strategy_core.closed_only(df_1h, strategy_core.H1).tail(bars)
    return {"items": [{"t": int(pd.Timestamp(r.datetime).timestamp()), "o": r.open, "h": r.high, "l": r.low,
                       "c": r.close} for r in df.itertuples()]}


def _check_dates(from_date, to_date, timeframe="1h"):
    if to_date <= from_date:
        raise HTTPException(400, "to_date must be after from_date.")
    # Dates are India days (IST): "today" is today in India, which is a day
    # ahead of UTC between 00:00 and 05:30 IST.
    if to_date > datetime.now(IST).date():
        raise HTTPException(400, "to_date cannot be in the future.")
    if (to_date - from_date).days > MAX_BACKTEST_DAYS:
        raise HTTPException(400, f"Date range too large - max {MAX_BACKTEST_DAYS} days per request.")
    why = strategy_core.check_timeframe(timeframe, from_date, to_date)
    if why:
        raise HTTPException(400, why)


@router.get("/backtest/data", summary="Run the SMC backtest over a date range (JSON)")
def backtest_data(from_date: date = Query(...), to_date: date = Query(...),
                  timeframe: str = Query("1h", pattern="^(15m|1h|4h)$", description="Entry timeframe: 15m (+1H trend), 1h (+4H, live), 4h (+1D)")):
    _check_dates(from_date, to_date, timeframe)
    try:
        summary, trades, curve, _ = smc_backtest.run_backtest(str(from_date), str(to_date), timeframe=timeframe)
    except Exception as e:
        app_logger.log_error("backtest", f"SMC backtest failed: {e}", {"traceback": traceback.format_exc()})
        raise HTTPException(502, f"SMC backtest failed: {e}") from e
    app_logger.log_info("backtest", "SMC backtest computed",
                        {"from_date": str(from_date), "to_date": str(to_date), "total_trades": summary["total_trades"]})
    return {"summary": summary, "trades": trades, "equity_curve": curve}


_RUN_ID = re.compile(r"^smc_[0-9A-Za-z_\-]{1,80}$")


@router.get("/backtest/pdf", summary="SMC backtest PDF report", response_class=FileResponse)
def backtest_pdf(from_date: date = Query(...), to_date: date = Query(...),
                 run_id: str | None = Query(None, description="An SMC run already computed (from /smc/backtest/data) "
                                                              "- reused instead of running the backtest again"),
                 timeframe: str = Query("1h", pattern="^(15m|1h|4h)$", description="Entry timeframe: 15m (+1H trend), 1h (+4H, live), 4h (+1D)")):
    """Summary, equity curve, by-instrument and by-zone-type tables, the
    rules used and the full trade log. With run_id the PDF is built from
    that stored run (what the page shows); otherwise the backtest runs now."""
    import analysis_store
    import build_backtest_pdf
    _check_dates(from_date, to_date, timeframe)
    try:
        if run_id:
            if not _RUN_ID.match(run_id):
                raise HTTPException(400, "run_id must be an SMC backtest run id.")
            try:
                summary = analysis_store.load_backtest(run_id)[0]
            except analysis_store.NoDataError as e:
                raise HTTPException(404, str(e)) from e
        else:
            summary = smc_backtest.run_backtest(str(from_date), str(to_date), timeframe=timeframe)[0]
        out_pdf = build_backtest_pdf.main(summary["run_id"])
    except HTTPException:
        raise
    except Exception as e:
        app_logger.log_error("backtest", f"SMC backtest PDF failed: {e}",
                             {"from_date": str(from_date), "to_date": str(to_date), "run_id": run_id,
                              "traceback": traceback.format_exc()})
        raise HTTPException(502, f"SMC backtest PDF failed: {e}") from e
    app_logger.log_info("backtest", "SMC backtest PDF generated",
                        {"run_id": summary["run_id"], "total_trades": summary["total_trades"]})
    return FileResponse(out_pdf, media_type="application/pdf", filename=os.path.basename(out_pdf))
