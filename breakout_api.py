"""Breakout strategy endpoints - the Breakouts chart page.

  GET /breakout/levels?symbol=BTCUSD   closed 1H candles, the 200 MA and every
                                       line the strategy trades on the next
                                       candle (trendlines, support / resistance,
                                       range, 200 MA, patterns), plus the signal
                                       on the last closed candle, if any

The lines come from strategy_core.live_signal with the Breakout strategy -
exactly what the scheduler would trade and the backtest replays.
"""
from datetime import datetime, timezone

import pandas as pd
from fastapi import APIRouter, HTTPException, Query

import strategy_core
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
