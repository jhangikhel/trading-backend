"""
Options endpoints (Price Triggers page -> Options tab).

  GET    /options/underlyings                 BTC, ETH, XAUT
  GET    /options/expiries?underlying=BTC
  GET    /options/chain?underlying=BTC&expiry=<iso>
  GET    /options/quote/{symbol}              pricing details for one option
  GET    /options/candles?underlying=BTC&resolution=1h&bars=120
  GET    /options/positions                   open (live P&L) + recent closed
  GET    /options/positions/{id}/fills
  POST   /options/orders                      buy/sell now          (admin)
  POST   /options/positions/{id}/close        close at market/limit (admin)
  POST   /options/positions/{id}/exits        set / change its stop and T1-T3 on the coin price (admin)
  GET    /options/triggers
  POST   /options/triggers                    buy/sell when price crosses (admin)
  DELETE /options/triggers/{id}               (admin)

Reads need any signed-in user; every POST/DELETE needs the admin role
(auth.authorize). Order safety rules live in options_trading.py.
"""
from typing import Literal, Optional

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field

import options_market as om
import options_trading as ot

router = APIRouter(prefix="/options", tags=["options"])


def _wrap(fn, *a, **k):
    try:
        return fn(*a, **k)
    except ot.OptionsError as e:
        raise HTTPException(400, str(e)) from e
    except om.OptionsDataError as e:
        raise HTTPException(400, str(e)) from e
    except LookupError as e:
        raise HTTPException(404, str(e)) from e


class OrderIn(BaseModel):
    symbol: str = Field(..., max_length=40)
    action: Literal["buy", "sell"]
    contracts: int = Field(..., ge=1, le=10000)
    order_type: Literal["market", "limit"] = "market"
    limit_price: Optional[float] = Field(None, gt=0)
    slippage_pct: float = Field(ot.DEFAULT_SLIPPAGE_PCT, ge=0, le=50)
    confirm: bool = False
    confirmation_phrase: Optional[str] = Field(None, max_length=40)
    note: Optional[str] = Field(None, max_length=200)


class CloseIn(BaseModel):
    order_type: Literal["market", "limit"] = "market"
    limit_price: Optional[float] = Field(None, gt=0)
    slippage_pct: float = Field(ot.DEFAULT_SLIPPAGE_PCT, ge=0, le=50)
    contracts: Optional[int] = Field(None, ge=1)
    confirm: bool = False


class ExitsIn(BaseModel):
    """Stop-loss / targets on the UNDERLYING's price; each one left out is kept."""
    stop_loss: Optional[float] = Field(None, gt=0)
    t1: Optional[float] = Field(None, gt=0)
    t2: Optional[float] = Field(None, gt=0)
    t3: Optional[float] = Field(None, gt=0)


class OptionTriggerIn(BaseModel):
    symbol: str = Field(..., max_length=40)
    condition: Literal["above", "below"]
    trigger_price: float = Field(..., gt=0)
    action: Literal["buy", "sell"]
    contracts: int = Field(..., ge=1, le=10000)
    slippage_pct: float = Field(ot.DEFAULT_SLIPPAGE_PCT, ge=0, le=50)
    confirm: bool = False
    confirmation_phrase: Optional[str] = Field(None, max_length=40)
    note: Optional[str] = Field(None, max_length=200)
    # Optional automatic exits for a BUY trigger, as UNDERLYING prices (like the
    # futures rules: 65% at T1, 25% at T2, rest at T3, trailing stop).
    stop_loss: Optional[float] = Field(None, gt=0, description="Underlying price: sell everything if crossed")
    take_profit: Optional[float] = Field(None, gt=0, description="T1 (underlying): sell 65% of the contracts")
    take_profit_2: Optional[float] = Field(None, gt=0, description="T2 (underlying): sell 25%")
    take_profit_3: Optional[float] = Field(None, gt=0, description="T3 (underlying): sell the rest")


@router.get("/underlyings", summary="Underlyings with listed options")
def underlyings():
    return {"items": [{"underlying": u, "label": om.LABELS[u], "watch_symbol": s} for u, s in om.UNDERLYINGS.items()],
            "sell_phrase": ot.SELL_PHRASE, "default_slippage_pct": ot.DEFAULT_SLIPPAGE_PCT}


@router.get("/expiries", summary="Upcoming expiries for an underlying")
def expiries(underlying: str = Query(...)):
    return {"items": _wrap(om.expiries, underlying)}


@router.get("/chain", summary="Calls and puts by strike for one expiry, with bid/ask/mark, IV and greeks")
def chain(underlying: str = Query(...), expiry: str = Query(...)):
    return _wrap(om.chain, underlying, expiry)


@router.get("/quote/{symbol}", summary="Product details and a fresh quote for one option")
def quote(symbol: str):
    return _wrap(om.option_view, symbol)


@router.get("/candles", summary="OHLC of the underlying (for the price chart)")
def candles(underlying: str = Query(...), resolution: str = Query("1h"), bars: int = Query(120, ge=20, le=500)):
    return {"items": _wrap(om.candles, underlying, resolution, bars)}


@router.get("/positions", summary="Open option positions with live P&L, and recent closed ones")
def positions():
    return ot.positions()


@router.get("/positions/{position_id}/fills", summary="Every fill of one option position")
def position_fills(position_id: int):
    return {"items": ot.fills(position_id)}


@router.post("/orders", summary="Buy or sell an option now")
def place_order(body: OrderIn):
    return _wrap(ot.place_order, body.symbol, body.action, body.contracts, body.order_type, body.limit_price,
                 body.slippage_pct, confirm=body.confirm, phrase=body.confirmation_phrase, note=body.note)


@router.post("/positions/{position_id}/close", summary="Close (all or part of) an option position")
def close_position(position_id: int, body: CloseIn):
    return _wrap(ot.close_position, position_id, body.order_type, body.limit_price, body.slippage_pct,
                 confirm=body.confirm, contracts=body.contracts)


@router.post("/positions/{position_id}/exits", summary="Set or change an open option position's stop-loss and targets")
def set_exits(position_id: int, body: ExitsIn, request: Request):
    return _wrap(ot.set_exits, position_id, body.stop_loss, body.t1, body.t2, body.t3,
                 user=(getattr(request.state, "user", None) or {}).get("username"))


@router.get("/triggers", summary="Option triggers (active first)")
def list_triggers(limit: int = Query(200, ge=1, le=1000)):
    return {"items": ot.list_triggers(limit)}


@router.post("/triggers", summary="When the underlying crosses a price, buy/sell an option")
def create_trigger(body: OptionTriggerIn, request: Request):
    return _wrap(ot.create_trigger, body.symbol, body.condition, body.trigger_price, body.action, body.contracts,
                 body.slippage_pct, confirm=body.confirm, phrase=body.confirmation_phrase, note=body.note,
                 created_by=(getattr(request.state, "user", None) or {}).get("username"),
                 exits={"stop_loss": body.stop_loss, "t1": body.take_profit, "t2": body.take_profit_2,
                        "t3": body.take_profit_3})


@router.delete("/triggers/{trigger_id}", summary="Cancel an active option trigger")
def cancel_trigger(trigger_id: int):
    return _wrap(ot.cancel_trigger, trigger_id)
