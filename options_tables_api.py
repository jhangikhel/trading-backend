"""
Paged / sorted / filtered tables for the Options tab (MUI data grids)
======================================================================
Same grid contract as tables_api.py (see listing.py):

    GET /options/positions/open/page     open option positions, live mark/bid/ask + P&L
    GET /options/positions/closed/page   closed / expired option positions
    GET /options/triggers/page           option triggers
    GET /options/chain/page              one expiry's chain, one row per strike
                                         (?underlying=&expiry=, filter "near": strikes
                                         around the at-the-money strike)

Live pricing comes from options_trading.positions() / options_market.chain(),
unchanged; this module only pages, sorts and filters their output.
"""
from fastapi import APIRouter, Depends, HTTPException, Query

import db
import options_market as om
import options_trading as ot
from db import option_positions, option_triggers
from listing import Col, GridParams, grid_params, query_list, query_table, time_range_bar

router = APIRouter(prefix="/options", tags=["options tables"])


def _eq(expr):
    return lambda v: expr == v


# ---------------------------------------------------------------- open positions
OPEN_KINDS = {
    "id": "number", "underlying": "text", "product_symbol": "text", "option_type": "text", "strike": "number",
    "expiry": "time", "side": "text", "mode": "text", "source": "text", "contracts": "number",
    "entry_price": "number", "mark": "number", "bid": "number", "ask": "number", "premium_value": "number",
    "unrealized_pnl": "number", "close_now_pnl": "number", "realized_pnl": "number", "fees": "number",
    "margin_usd": "number", "opened_at": "time",
}


@router.get("/positions/open/page", summary="Open option positions with live P&L (paged)")
def open_positions_page(p: GridParams = Depends(grid_params)):
    book = ot.positions(include_closed=0)
    bar = {
        "underlying": lambda i, v: i["underlying"] == v,
        "option_type": lambda i, v: i["option_type"] == v,
        "side": lambda i, v: i["side"] == v,
        "mode": lambda i, v: i["mode"] == v,
    }
    page = query_list(book["open"], p, OPEN_KINDS, search=("product_symbol", "underlying", "note"), bar=bar,
                      default_sort="opened_at",
                      sums=("premium_value", "unrealized_pnl", "close_now_pnl", "realized_pnl", "fees"))
    page["summary"] = book["summary"]
    page["mode"] = book["mode"]
    return page


# ---------------------------------------------------------------- closed positions
CLOSED_COLUMNS = {
    "id": Col(option_positions.c.id, "number"),
    "underlying": Col(option_positions.c.underlying),
    "product_symbol": Col(option_positions.c.product_symbol),
    "option_type": Col(option_positions.c.option_type),
    "strike": Col(option_positions.c.strike, "number"),
    "expiry": Col(option_positions.c.expiry, "time"),
    "side": Col(option_positions.c.side),
    "mode": Col(option_positions.c.mode),
    "status": Col(option_positions.c.status),
    "entry_price": Col(option_positions.c.entry_price, "number"),
    "exit_price": Col(option_positions.c.exit_price, "number"),
    "realized_pnl": Col(option_positions.c.realized_pnl, "number"),
    "fees": Col(option_positions.c.fees, "number"),
    "margin_usd": Col(option_positions.c.margin_usd, "number"),
    "opened_at": Col(option_positions.c.opened_at, "time"),
    "closed_at": Col(option_positions.c.closed_at, "time"),
}


@router.get("/positions/closed/page", summary="Closed / expired option positions (paged)")
def closed_positions_page(p: GridParams = Depends(grid_params)):
    t = option_positions
    bar = {
        "underlying": _eq(t.c.underlying), "option_type": _eq(t.c.option_type), "side": _eq(t.c.side),
        "mode": _eq(t.c.mode), "status": _eq(t.c.status), **time_range_bar(t.c.closed_at),
    }
    return query_table(t, p, CLOSED_COLUMNS, search=("product_symbol", "underlying"), bar=bar, default_sort="id",
                       base_where=t.c.status != "open", row=ot._pos_view, sums=("realized_pnl", "fees"))


# ---------------------------------------------------------------- triggers
TRIGGER_COLUMNS = {
    "id": Col(option_triggers.c.id, "number"),
    "underlying": Col(option_triggers.c.underlying),
    "condition": Col(option_triggers.c.direction),
    "trigger_price": Col(option_triggers.c.trigger_price, "number"),
    "product_symbol": Col(option_triggers.c.product_symbol),
    "option_type": Col(option_triggers.c.option_type),
    "strike": Col(option_triggers.c.strike, "number"),
    "expiry": Col(option_triggers.c.expiry, "time"),
    "side": Col(option_triggers.c.side),
    "contracts": Col(option_triggers.c.contracts, "number"),
    "max_slippage_pct": Col(option_triggers.c.max_slippage_pct, "number"),
    "mode": Col(option_triggers.c.mode),
    "status": Col(option_triggers.c.status),
    "created_at": Col(option_triggers.c.created_at, "time"),
    "triggered_at": Col(option_triggers.c.triggered_at, "time"),
    "fired_price": Col(option_triggers.c.fired_price, "number"),
    "result": Col(option_triggers.c.result),
}


@router.get("/triggers/page", summary="Option triggers (paged, sorted, filtered on the server)")
def option_triggers_page(p: GridParams = Depends(grid_params)):
    t = option_triggers
    st = t.c.status
    bar = {
        "underlying": _eq(t.c.underlying), "side": _eq(t.c.side), "mode": _eq(t.c.mode),
        "option_type": _eq(t.c.option_type),
        "status": lambda v: st.in_(("active", "executing")) if v == "open" else (
            st.notin_(("active", "executing")) if v == "done" else st == v),
        **time_range_bar(t.c.created_at),
    }
    return query_table(t, p, TRIGGER_COLUMNS, search=("product_symbol", "underlying", "result", "note"), bar=bar,
                       default_sort="id", row=ot._trigger_view)


# ---------------------------------------------------------------- chain
CHAIN_FIELDS = ("delta", "iv", "mark", "bid", "ask")
CHAIN_KINDS = {"strike": "number", **{f"{s}_{f}": "number" for s in ("call", "put") for f in CHAIN_FIELDS}}


@router.get("/chain/page", summary="Option chain for one expiry, one row per strike (paged)")
def chain_page(underlying: str = Query(...), expiry: str = Query(...), p: GridParams = Depends(grid_params)):
    try:
        chain = om.chain(underlying, expiry)
    except Exception as e:  # unknown underlying/expiry or exchange error
        raise HTTPException(400, str(e)) from e
    strikes = [r["strike"] for r in chain["rows"]]
    atm = chain.get("atm_strike")
    atm_i = strikes.index(atm) if atm in strikes else None
    items = []
    for i, r in enumerate(chain["rows"]):
        row = {"strike": r["strike"], "is_atm": r["strike"] == atm, "atm_distance": abs(i - atm_i) if atm_i is not None else None}
        for side in ("call", "put"):
            opt = r.get(side) or {}
            row[f"{side}_symbol"] = opt.get("symbol")
            for f in CHAIN_FIELDS:
                row[f"{side}_{f}"] = opt.get(f)
        items.append(row)

    def near(item, v):
        try:
            n = int(v)
        except (TypeError, ValueError):
            raise HTTPException(400, "near must be a whole number of strikes")
        return item["atm_distance"] is None or item["atm_distance"] <= n

    page = query_list(items, p, CHAIN_KINDS, search=(), bar={"near": near}, default_sort="strike")
    page.update({k: chain.get(k) for k in ("underlying", "label", "watch_symbol", "expiry", "hours_left", "spot",
                                          "atm_strike", "contract_value", "ts")})
    return page
