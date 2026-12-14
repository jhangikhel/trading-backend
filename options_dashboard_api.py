"""
Options on the Dashboard: open option positions and option ideas for the next
signal, each with stop-loss and T1/T2/T3 from the strategy's levels on the
UNDERLYING (display only - options are still closed manually).

    GET /options/dashboard/positions/page   open option positions + SL/T1-T3
    GET /options/dashboard/ideas/page       a call (buy setup) / put (sell setup)
                                            per active setup, BTC / ETH / Gold

Levels come from the same strategy_core.live_signal() next_plan the scheduler
trades (Price Action for positions; Price Action and SMC for ideas). At each
level the option's value is ESTIMATED with Black-Scholes (r = 0) from the
option's current implied volatility and the time left to expiry, i.e. "if the
underlying got there now" - a guide, not a quote.

Same grid contract as tables_api.py (listing.query_list), with footer totals.
"""
import math
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

from fastapi import APIRouter, Depends

import options_market as om
import options_trading as ot
import strategy_core
from listing import GridParams, grid_params, parse_time, query_list

router = APIRouter(prefix="/options/dashboard", tags=["options dashboard"])

LEVELS = ("sl", "t1", "t2", "t3")
MIN_IDEA_HOURS = 24          # ideas use the nearest expiry with at least this much time left
IDEAS_CACHE_SECONDS = 55     # the Dashboard grid reloads every 60s
_plan_cache = {}             # (perp, strategy) -> (last closed bar, levels)
_ideas_cache = {"at": 0.0, "rows": None}
_ideas_lock = threading.Lock()


# ---------------------------------------------------------------- pricing
def _ncdf(x):
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def bs_price(option_type, spot, strike, years, iv):
    """Black-Scholes value per 1 unit of the underlying (r = 0). Falls back to
    intrinsic value at/after expiry or without a usable volatility."""
    if spot is None or strike is None:
        return None
    intrinsic = max(spot - strike, 0.0) if option_type == "call" else max(strike - spot, 0.0)
    if not years or years <= 0 or not iv or iv <= 0 or spot <= 0:
        return intrinsic
    vol = iv * math.sqrt(years)
    d1 = (math.log(spot / strike) + 0.5 * vol * vol) / vol
    d2 = d1 - vol
    if option_type == "call":
        return spot * _ncdf(d1) - strike * _ncdf(d2)
    return strike * _ncdf(-d2) - spot * _ncdf(-d1)


def _years_left(expiry):
    if not expiry:
        return 0.0
    return max((parse_time(expiry) - datetime.now(timezone.utc)).total_seconds(), 0.0) / (365.0 * 24 * 3600)


# ---------------------------------------------------------------- strategy levels
def _strategies():
    from smc import SMC
    from strategy_pa import PriceAction
    return [PriceAction(), SMC()]


def _num(v):
    try:
        f = float(v)
        return f if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def plan_levels(strategy, perp):
    """{"bias", "confluence", "last_closed_bar", "buy": {entry, sl, t1, t2, t3, active},
    "sell": {...}} from live_signal()'s next plan, cached per closed bar."""
    import smc_api
    df_1h, df_4h = smc_api._candles(perp)
    last_bar = str(strategy_core.closed_only(df_1h, strategy_core.H1)["datetime"].iloc[-1])
    cached = _plan_cache.get((perp, strategy.name))
    if cached and cached[0] == last_bar:
        return cached[1]
    sig = strategy_core.live_signal(strategy, perp, df_1h, df_4h)
    plan = sig["next_plan"] or {}
    bias = plan.get("bias") or ""
    out = {"bias": bias or None, "confluence": plan.get("confluence"), "last_closed_bar": sig["bar_time"]}
    for side in ("buy", "sell"):
        if strategy.name == "smc":
            setup = plan.get(side) or {}
            lv = {k: _num(setup.get(k)) for k in ("entry", "sl", "t1", "t2", "t3")}
            lv["active"] = bool(setup)
        else:
            lv = {k: _num(plan.get(f"{side}_{k}")) for k in ("entry", "sl", "t1", "t2", "t3")}
            want = "BUY-ON-DIPS" if side == "buy" else "SELL-ON-RISE"
            lv["active"] = (want in bias or "RANGE" in bias) and lv["entry"] is not None
        out[side] = lv
    _plan_cache[(perp, strategy.name)] = (last_bar, out)
    return out


def _fresh():
    import tables_api
    tables_api._ensure_fresh_candles()


# ---------------------------------------------------------------- open option positions
POSITION_KINDS = {k: "number" for k in (
    "contracts", "entry_price", "mark", "spot", "unrealized_pnl",
    "sl_level", "t1_level", "t2_level", "t3_level", "sl_pnl", "t1_pnl", "t2_pnl", "t3_pnl")}
POSITION_KINDS.update(underlying="text", product_symbol="text", option_type="text", side="text", view="text",
                      mode="text", expiry="time", opened_at="time")


@router.get("/positions/page", summary="Open option positions with SL and T1-T3 from the underlying's levels")
def positions_page(p: GridParams = Depends(grid_params)):
    from strategy_pa import PriceAction
    book = ot.positions(include_closed=0)
    strategy = PriceAction()
    if book["open"]:
        _fresh()
    rows = []
    for pos in book["open"]:
        u = pos["underlying"]
        perp = om.UNDERLYINGS.get(u)
        bullish = (pos["option_type"] == "call") == (pos["side"] == "long")
        row = {**pos, "view": "bullish" if bullish else "bearish", "levels_from": strategy.label}
        try:
            lv = plan_levels(strategy, perp)[("buy" if bullish else "sell")]
        except Exception as e:  # candles/plan unavailable: show the position without levels
            lv, row["levels_note"] = {}, f"Levels unavailable: {e}"
        years = _years_left(pos.get("expiry"))
        iv = pos.get("iv")
        direction = 1 if pos["side"] == "long" else -1
        scale = (pos.get("contracts") or 0) * (pos.get("contract_value") or 0)
        for k in LEVELS:
            level = lv.get(k)
            prem = bs_price(pos["option_type"], level, pos["strike"], years, iv) if level is not None else None
            row[f"{k}_level"] = level
            row[f"{k}_premium"] = prem
            row[f"{k}_pnl"] = (prem - pos["entry_price"]) * scale * direction if prem is not None else None
        rows.append(row)
    bar = {"underlying": lambda i, v: i["underlying"] == v, "side": lambda i, v: i["side"] == v,
           "view": lambda i, v: i["view"] == v, "mode": lambda i, v: i["mode"] == v}
    page = query_list(rows, p, POSITION_KINDS, search=("product_symbol", "underlying"), bar=bar,
                      default_sort="opened_at", sums=("unrealized_pnl", "sl_pnl", "t1_pnl", "t2_pnl", "t3_pnl"))
    page["mode"] = book["mode"]
    return page


# ---------------------------------------------------------------- option ideas for the next signal
IDEA_KINDS = {k: "number" for k in (
    "entry_level", "spot", "entry_distance_pct", "strike", "ask", "iv",
    "sl_level", "t1_level", "t2_level", "t3_level", "sl_pnl", "t1_pnl", "t2_pnl", "t3_pnl", "entry_pnl")}
IDEA_KINDS.update(underlying="text", strategy="text", side="text", option_type="text", product_symbol="text",
                  expiry="time")


def _pick_expiry(underlying):
    exps = om.expiries(underlying)
    return next((e for e in exps if e["hours_left"] >= MIN_IDEA_HOURS), exps[0] if exps else None)


def _chain_for(u):
    exp = _pick_expiry(u)
    return om.chain(u, exp["expiry"]) if exp else None


def _idea_rows():
    # The grid reloads every 60s; reuse a result younger than IDEAS_CACHE_SECONDS.
    if _ideas_cache["rows"] is not None and time.monotonic() - _ideas_cache["at"] < IDEAS_CACHE_SECONDS:
        return _ideas_cache["rows"]
    with _ideas_lock:
        if _ideas_cache["rows"] is not None and time.monotonic() - _ideas_cache["at"] < IDEAS_CACHE_SECONDS:
            return _ideas_cache["rows"]
        rows = _build_idea_rows()
        _ideas_cache.update(at=time.monotonic(), rows=rows)
        return rows


def _build_idea_rows():
    _fresh()
    strategies = _strategies()
    rows = []
    # The three option chains are independent exchange calls - fetch them in parallel.
    with ThreadPoolExecutor(max_workers=len(om.UNDERLYINGS)) as pool:
        futures = {u: pool.submit(_chain_for, u) for u in om.UNDERLYINGS}
    for u, perp in om.UNDERLYINGS.items():
        try:
            chain = futures[u].result()
        except Exception as e:
            rows.append({"id": f"{u}:error", "underlying": u, "status": "error", "note": f"Option chain unavailable: {e}"})
            continue
        if not chain:
            continue
        spot = chain.get("spot")
        years = _years_left(chain["expiry"])
        cv = chain.get("contract_value") or 0
        for strategy in strategies:
            try:
                levels = plan_levels(strategy, perp)
            except Exception as e:
                rows.append({"id": f"{u}:{strategy.name}:error", "underlying": u, "strategy": strategy.name,
                             "status": "error", "note": f"Levels unavailable: {e}"})
                continue
            for side in ("buy", "sell"):
                lv = levels[side]
                if not lv.get("active"):
                    continue
                opt_type = "call" if side == "buy" else "put"
                # Strike nearest the entry level among options with an ask to buy at.
                candidates = [r for r in chain["rows"] if (r.get(opt_type) or {}).get("ask")]
                if not candidates:
                    continue
                row_ = min(candidates, key=lambda r: abs(r["strike"] - lv["entry"]))
                opt = row_[opt_type]
                ask, iv = opt.get("ask"), opt.get("iv")
                idea = {
                    "id": f"{u}:{strategy.name}:{side}", "underlying": u, "perp": perp, "strategy": strategy.name,
                    "strategy_label": strategy.label, "side": side, "option_type": opt_type,
                    "product_symbol": opt.get("symbol"), "strike": row_["strike"], "expiry": chain["expiry"],
                    "hours_left": chain.get("hours_left"), "contract_value": cv, "ask": ask, "iv": iv,
                    "spot": spot, "entry_level": lv["entry"], "bias": levels["bias"],
                    "entry_distance_pct": (lv["entry"] - spot) / spot * 100 if spot else None,
                    "status": "ok",
                }
                for k in ("entry",) + LEVELS:
                    level = lv.get(k)
                    prem = bs_price(opt_type, level, row_["strike"], years, iv) if level is not None else None
                    if k != "entry":
                        idea[f"{k}_level"] = level
                    idea[f"{k}_premium"] = prem
                    # P&L of 1 contract bought now at the ask, if the underlying reached the level now.
                    idea[f"{k}_pnl"] = (prem - ask) * cv if prem is not None and ask else None
                rows.append(idea)
    return rows


@router.get("/ideas/page", summary="Option ideas for the next signal (call for a buy setup, put for a sell setup)")
def ideas_page(p: GridParams = Depends(grid_params)):
    rows = _idea_rows()
    bar = {"underlying": lambda i, v: i.get("underlying") == v, "strategy": lambda i, v: i.get("strategy") == v,
           "side": lambda i, v: i.get("side") == v}
    page = query_list(rows, p, IDEA_KINDS, search=("product_symbol", "underlying", "bias"), bar=bar,
                      default_sort="underlying")
    page["min_hours_to_expiry"] = MIN_IDEA_HOURS
    return page
