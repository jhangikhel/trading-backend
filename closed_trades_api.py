"""
Reports the frontend downloads.

  POST /reports/closed-trades/pdf   the closed option trades the page shows, as a PDF (closed_trades_pdf)
       body: {title?, filters?, sort?, trades: [{closed_at, opened_at?, strategy, trade, coin?, side?, mode?,
              details?, note?, pnl, fees?}]}  (at most MAX_TRADES; pnl after fees, fees as a cost)

Any signed-in user (auth.SELF_SERVICE_PATHS): it only renders the trades it is sent and stores nothing. The page
sends the rows it lists, its filters and sort applied, so the PDF matches the screen without the server
re-reading and re-mapping every strategy's trades.
"""
from datetime import datetime
from typing import List, Optional

from fastapi import APIRouter, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel, Field, field_validator

import app_logger
import closed_trades_pdf

router = APIRouter(prefix="/reports", tags=["reports"])

MAX_TRADES = 5000


# Text fields are cut to these lengths before they are checked (a long note is cut, not refused).
CUT = {"strategy": 40, "coin": 40, "side": 40, "mode": 40, "trade": 160, "details": 600, "note": 600,
       "title": 120, "filters": 600, "sort": 120}


def _cut(v, info):
    return None if v is None else str(v)[:CUT[info.field_name]]


def _iso(v):
    try:
        closed_trades_pdf.parse_time(v)
    except ValueError as e:
        raise ValueError(f"not an ISO date-time: {v!r}") from e
    return v


class ClosedTradeIn(BaseModel):
    closed_at: str = Field(..., max_length=40)
    opened_at: Optional[str] = Field(None, max_length=40)
    strategy: Optional[str] = Field(None, max_length=200)
    trade: Optional[str] = Field(None, max_length=500)
    coin: Optional[str] = Field(None, max_length=40)
    side: Optional[str] = Field(None, max_length=20)
    mode: Optional[str] = Field(None, max_length=20)
    details: Optional[str] = Field(None, max_length=4000)
    note: Optional[str] = Field(None, max_length=4000)
    pnl: float = Field(..., allow_inf_nan=False)
    fees: float = Field(0, allow_inf_nan=False)

    @field_validator("strategy", "trade", "coin", "side", "mode", "details", "note", mode="before")
    @classmethod
    def cut_text(cls, v, info):
        return _cut(v, info)

    @field_validator("closed_at")
    @classmethod
    def check_closed(cls, v):
        return _iso(v)

    @field_validator("opened_at")
    @classmethod
    def check_opened(cls, v):
        return _iso(v) if v else None


class ClosedTradesPdfIn(BaseModel):
    title: str = Field("Closed option trades", max_length=200)
    filters: str = Field("", max_length=2000)
    sort: str = Field("", max_length=200)
    trades: List[ClosedTradeIn] = Field(default_factory=list, max_length=MAX_TRADES)

    @field_validator("title", "filters", "sort", mode="before")
    @classmethod
    def cut_text(cls, v, info):
        return _cut(v, info)


@router.post("/closed-trades/pdf", summary="The closed option trades the page shows, as a PDF report")
def closed_trades_pdf_report(body: ClosedTradesPdfIn):
    try:
        pdf = closed_trades_pdf.build_pdf([t.model_dump() for t in body.trades], title=body.title,
                                          filters=body.filters, sort=body.sort)
    except Exception as e:  # noqa: BLE001 - report the failure, keep the server up
        app_logger.log_error("reports", f"Closed trades PDF failed: {e}")
        raise HTTPException(status_code=500, detail=f"Could not build the PDF: {e}") from e
    name = f"Closed_Option_Trades_{datetime.now(closed_trades_pdf.IST).strftime('%Y-%m-%d_%H%M')}.pdf"
    return Response(content=pdf, media_type="application/pdf",
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})
