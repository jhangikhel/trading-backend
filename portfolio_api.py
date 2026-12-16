"""
Live-portfolio backtest endpoints (portfolio_backtest.py): Price Action + SMC
together with the live scheduler's rules - the backtest that matches live
trading trade for trade (compare it on the Backtest page's Live vs Backtest).

  GET /portfolio/backtest/data?from_date=&to_date=        run it (JSON, stored; the
                                         trade log / by-symbol grids page through
                                         /backtest/runs/{run_id}/... like the others)
  GET /portfolio/backtest/pdf?from_date=&to_date=[&run_id=]   the same as a PDF
"""
import os
import re
import traceback
from datetime import date, datetime, timezone

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import FileResponse

import app_logger
import portfolio_backtest
from strategy_core import check_timeframe as sc_check
from listing import IST

router = APIRouter(prefix="/portfolio", tags=["portfolio backtest"])
MAX_BACKTEST_DAYS = 180
_RUN_ID = re.compile(r"^portfolio_[0-9A-Za-z_\-]{1,80}$")


def _check_dates(from_date, to_date, timeframe="1h"):
    if to_date <= from_date:
        raise HTTPException(400, "to_date must be after from_date.")
    # Dates are India days (IST): "today" is today in India, which is a day
    # ahead of UTC between 00:00 and 05:30 IST.
    if to_date > datetime.now(IST).date():
        raise HTTPException(400, "to_date cannot be in the future.")
    if (to_date - from_date).days > MAX_BACKTEST_DAYS:
        raise HTTPException(400, f"Date range too large - max {MAX_BACKTEST_DAYS} days per request.")
    why = sc_check(timeframe, from_date, to_date)
    if why:
        raise HTTPException(400, why)


@router.get("/backtest/data", summary="Backtest Price Action + SMC together with the live trading rules (JSON)")
def backtest_data(from_date: date = Query(...), to_date: date = Query(...),
                  timeframe: str = Query("1h", pattern="^(15m|1h|4h)$", description="Entry timeframe: 15m (+1H trend), 1h (+4H, live), 4h (+1D)")):
    _check_dates(from_date, to_date, timeframe)
    try:
        summary, trades, curve, _ = portfolio_backtest.run_portfolio_backtest(str(from_date), str(to_date),
                                                                              timeframe=timeframe)
    except Exception as e:
        app_logger.log_error("backtest", f"Portfolio backtest failed: {e}", {"traceback": traceback.format_exc()})
        raise HTTPException(502, f"Portfolio backtest failed: {e}") from e
    app_logger.log_info("backtest", "Portfolio backtest computed",
                        {"from_date": str(from_date), "to_date": str(to_date), "total_trades": summary["total_trades"]})
    return {"summary": summary, "trades": trades, "equity_curve": curve}


@router.get("/backtest/pdf", summary="Live-portfolio backtest PDF report", response_class=FileResponse)
def backtest_pdf(from_date: date = Query(...), to_date: date = Query(...), run_id: str | None = Query(None),
                 timeframe: str = Query("1h", pattern="^(15m|1h|4h)$", description="Entry timeframe: 15m (+1H trend), 1h (+4H, live), 4h (+1D)")):
    import analysis_store
    import build_backtest_pdf
    _check_dates(from_date, to_date, timeframe)
    try:
        if run_id:
            if not _RUN_ID.match(run_id):
                raise HTTPException(400, "run_id must be a portfolio backtest run id.")
            try:
                summary = analysis_store.load_backtest(run_id)[0]
            except analysis_store.NoDataError as e:
                raise HTTPException(404, str(e)) from e
        else:
            summary = portfolio_backtest.run_portfolio_backtest(str(from_date), str(to_date), timeframe=timeframe)[0]
        out_pdf = build_backtest_pdf.main(summary["run_id"])
    except HTTPException:
        raise
    except Exception as e:
        app_logger.log_error("backtest", f"Portfolio backtest PDF failed: {e}", {"traceback": traceback.format_exc()})
        raise HTTPException(502, f"Portfolio backtest PDF failed: {e}") from e
    return FileResponse(out_pdf, media_type="application/pdf", filename=os.path.basename(out_pdf))
