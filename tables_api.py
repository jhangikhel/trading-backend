"""
Paged / sorted / filtered table endpoints for the dashboard's data grids,
plus the Dashboard's P&L summaries.
==========================================================================
Every list endpoint here takes the shared grid parameters (see listing.py)
and returns {"items", "total", "page", "page_size"}. Sorting, filtering and
paging all happen on the server; the field names in each `columns` map are
the only ones accepted.

    GET /trading/trades/page               closed trades
    GET /trading/decisions/page            decision log
    GET /trading/positions/page            open positions + live P&L, SL/TP amounts
    GET /trading/triggers/page             price triggers
    GET /trading/scheduler/symbols/page    scheduler per-symbol status
    GET /logs/page                         application log (admin only)
    GET /backtest/runs/{run_id}/trades     one backtest's trade log
    GET /backtest/runs/{run_id}/by-symbol  per-symbol stats of one backtest
    GET /backtest/runs/{run_id}/by-tier    per-confluence-tier stats
    GET /trading/pnl/today                 today's realized + unrealized P&L (IST day)
    GET /trading/pnl/periods               realized P&L per IST week or month

All times are stored in UTC and returned as ISO-8601 with an offset; the
frontend shows them in IST. Date filters without an offset are read as IST.
"""
import re
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import Text, cast, func, or_, select

import contracts
import db
import listing
import price_triggers as pt
import risk_manager as rm
import strategy_core
import trading_scheduler as ts
from db import app_logs, backtest_decisions, backtest_runs, backtest_trades, decisions, price_triggers, trades
from listing import IST, Col, GridParams, grid_params, query_list, query_table, time_range_bar

router = APIRouter(tags=["tables"])


def _eq(expr):
    return lambda v: expr == v


def _iso_row(*time_fields):
    def convert(r):
        d = dict(r._mapping)
        for f in time_fields:
            d[f] = db.iso(d.get(f))
        return d
    return convert


# ---------------------------------------------------------------- trades
TRADE_COLUMNS = {
    "id": Col(trades.c.id, "number"),
    "symbol": Col(trades.c.symbol),
    "side": Col(trades.c.side),
    "entry_price": Col(trades.c.entry_price, "number"),
    "exit_price": Col(trades.c.exit_price, "number"),
    "stop_loss": Col(trades.c.stop_loss, "number"),
    "take_profit": Col(trades.c.take_profit, "number"),
    "size": Col(trades.c.size, "number"),
    "exit_reason": Col(trades.c.exit_reason),
    "pnl": Col(trades.c.pnl, "number"),
    "margin_usd": Col(trades.c.margin_usd, "number"),
    "fees": Col(trades.c.fees, "number"),
    "funding_usd": Col(trades.c.funding_usd, "number"),
    "fee_src": Col(trades.c.fee_src),
    "opened_at": Col(trades.c.opened_at, "time"),
    "closed_at": Col(trades.c.closed_at, "time"),
    "is_paper": Col(trades.c.is_paper, "bool"),
    "strategy": Col(trades.c.strategy),
}


def _trade_row(r):
    d = dict(r._mapping)
    d["opened_at"], d["closed_at"] = db.iso(d["opened_at"]), db.iso(d["closed_at"])
    d["is_paper"] = bool(d["is_paper"])
    d["mode"] = "paper" if d["is_paper"] else "live"
    return d


@router.get("/trading/trades/page", summary="Closed trades (paged, sorted, filtered on the server)")
def trades_page(p: GridParams = Depends(grid_params)):
    bar = {
        "symbol": _eq(trades.c.symbol),
        "side": _eq(trades.c.side),
        "exit_reason": _eq(trades.c.exit_reason),
        "strategy": _eq(trades.c.strategy),
        "mode": lambda v: trades.c.is_paper.is_(v == "paper"),
        "result": lambda v: trades.c.pnl > 0 if v == "win" else trades.c.pnl <= 0,
        **time_range_bar(trades.c.closed_at),
    }
    from sqlalchemy import case
    aggregates = {
        "total_pnl": func.coalesce(func.sum(trades.c.pnl), 0.0),
        "wins": func.coalesce(func.sum(case((trades.c.pnl > 0, 1), else_=0)), 0),
        "losses": func.coalesce(func.sum(case((trades.c.pnl <= 0, 1), else_=0)), 0),
        "total_fees": func.coalesce(func.sum(trades.c.fees), 0.0),
        "total_funding": func.coalesce(func.sum(trades.c.funding_usd), 0.0),
    }
    return query_table(trades, p, TRADE_COLUMNS, search=("symbol", "exit_reason"), bar=bar,
                       default_sort="id", row=_trade_row, aggregates=aggregates, sums=("pnl",))


# ---------------------------------------------------------------- decisions
DECISION_COLUMNS = {
    "id": Col(decisions.c.id, "number"),
    "ts": Col(decisions.c.ts, "time"),
    "symbol": Col(decisions.c.symbol),
    "strategy": Col(decisions.c.strategy),
    "action": Col(decisions.c.action),
    "bar_time": Col(decisions.c.bar_time),
    "reason": Col(decisions.c.reason),
}

# Legacy rows (before decisions.strategy existed) only carry the strategy as a
# "[label] ..." prefix of the reason; the strategy filter matches those too.
STRATEGY_LABELS = {"price_action": "Price Action (MTF-TASR)", "smc": "Smart Money Concepts (OB + FVG)"}


def _strategy_filter(column, reason_column):
    def cond(v):
        label = STRATEGY_LABELS.get(v)
        legacy = (column.is_(None) & reason_column.like(f"[{label}]%")) if label else None
        return or_(column == v, legacy) if legacy is not None else column == v
    return cond


@router.get("/trading/decisions/page", summary="Decision log (paged, sorted, filtered on the server)")
def decisions_page(p: GridParams = Depends(grid_params)):
    bar = {"symbol": _eq(decisions.c.symbol), "action": _eq(decisions.c.action),
           "strategy": _strategy_filter(decisions.c.strategy, decisions.c.reason), **time_range_bar(decisions.c.ts)}
    return query_table(decisions, p, DECISION_COLUMNS, search=("reason", "symbol", "action"), bar=bar,
                       default_sort="id", row=_decision_row)


def _decision_row(r):
    d = dict(r._mapping)
    d["ts"] = db.iso(d["ts"])
    d["strategy"] = d.get("strategy") or _legacy_strategy(d.get("reason"))
    return d


def _legacy_strategy(reason):
    for name, label in STRATEGY_LABELS.items():
        if reason and reason.startswith(f"[{label}]"):
            return name
    return None


@router.get("/trading/decisions/facets", summary="Distinct symbols and actions in the decision log (for filters)")
def decisions_facets():
    with db.begin() as conn:
        symbols = conn.execute(select(decisions.c.symbol).distinct().order_by(decisions.c.symbol)).scalars().all()
        actions = conn.execute(select(decisions.c.action).distinct().order_by(decisions.c.action)).scalars().all()
    return {"symbol": symbols, "action": actions,
            "strategy": [{"value": k, "label": v} for k, v in STRATEGY_LABELS.items()]}


# ---------------------------------------------------------------- open positions
def _liquidation_price(p, paper):
    """Paper: Delta's formula from the leverage (liq_guard, stored at the entry).
    Live: Delta's own figure, stored by liq_guard after the fill (None until then)."""
    try:
        import liq_guard   # local: liq_guard imports the exit manager
        if paper:
            v = liq_guard.paper_levels_of(p).get("liquidation_price")
        else:
            ids = p.get("order_ids")
            if isinstance(ids, str):
                import json
                ids = json.loads(ids)
            v = ((ids or {}).get("liq_guard") or {}).get("liquidation_price")
        return float(v) if v not in (None, "") else None
    except Exception:
        return None


def open_positions_with_pnl():
    """Open positions priced at the current mark: P&L, P&L %, and the money
    at stake if the stop-loss / take-profit is hit (live sizes converted
    from contracts to coin units)."""
    positions = rm.get_all_open_positions()
    prices = pt.cached_mark_prices() if positions else {}
    cfg = rm.get_config() if positions else {}
    out = []
    for p in positions:
        symbol, entry = p["symbol"], p["entry_price"]
        paper = bool(contracts.is_paper_position(p.get("order_ids"), default=False))
        try:
            units = contracts.units(symbol, p["size"], paper)
        except Exception:
            units = None
        direction = 1 if p["side"] == "buy" else -1
        mark = prices.get(symbol)
        pnl = units * (mark - entry) * direction if units is not None and mark is not None else None
        # Leverage stored at entry (older positions: the current setting).
        leverage = p.get("leverage") or rm.get_leverage(cfg)
        margin = units * entry / leverage if units is not None and entry else None
        # Capital used: a live position's margin read from Delta (delta_margin.py, every minute),
        # otherwise entry value / leverage - Delta's isolated margin, an estimate.
        from_delta = not paper and p.get("margin_usd") is not None
        if from_delta:
            margin = p["margin_usd"]
        out.append({
            "liquidation_price": _liquidation_price(p, paper),
            "symbol": symbol, "side": p["side"], "mode": "paper" if paper else "live", "is_paper": paper,
            "entry_price": entry, "mark_price": mark, "stop_loss": p["stop_loss"], "take_profit": p["take_profit"],
            # Three targets + trailing stop: stop_loss is the CURRENT stop.
            "take_profit_2": p.get("take_profit_2"), "take_profit_3": p.get("take_profit_3"),
            "targets": p.get("targets"), "targets_hit": p.get("targets_hit"), "next_target": p.get("next_target"),
            "initial_stop_loss": p.get("initial_stop_loss"), "trailing_active": p.get("trailing_active"),
            "initial_size": p.get("initial_size"), "strategy": p.get("strategy"),
            "size": p["size"], "units": units,
            "notional": units * mark if units is not None and mark is not None else None,
            "entry_value": units * entry if units is not None and entry else None,
            "leverage": leverage, "leverage_assumed": p.get("leverage") is None,
            # Capital invested = margin locked (live: Delta's figure; otherwise entry value / leverage).
            "margin": margin, "margin_src": "delta" if from_delta else "estimate",
            "margin_at": p.get("margin_at") if from_delta else None,
            "roe_pct": pnl / margin * 100 if pnl is not None and margin else None,
            "pnl": pnl,
            "pnl_pct": (mark - entry) / entry * 100 * direction if mark is not None and entry else None,
            # Money lost (or locked in, once trailing) if the current stop is hit /
            # gained if what's still open exits at the NEXT target.
            "sl_amount": units * (p["stop_loss"] - entry) * direction if units is not None else None,
            "tp_amount": (units * ((p.get("next_target") or p["take_profit"]) - entry) * direction
                          if units is not None else None),
            "opened_at": p["opened_at"],
        })
    return out


POSITION_KINDS = {k: "number" for k in ("entry_price", "mark_price", "stop_loss", "take_profit", "size", "units",
                                          "notional", "pnl", "pnl_pct", "sl_amount", "tp_amount", "leverage",
                                          "margin", "roe_pct", "entry_value", "liquidation_price")}
POSITION_KINDS.update(symbol="text", side="text", mode="text", opened_at="time")


@router.get("/trading/positions/page", summary="Open positions with live P&L and SL/TP amounts (paged)")
def positions_page(p: GridParams = Depends(grid_params)):
    items = open_positions_with_pnl()
    bar = {"symbol": lambda i, v: i["symbol"] == v, "side": lambda i, v: i["side"] == v,
           "mode": lambda i, v: i["mode"] == v}
    page = query_list(items, p, POSITION_KINDS, search=("symbol",), bar=bar, default_sort="opened_at",
                      sums=("pnl", "sl_amount", "tp_amount", "notional", "margin"))
    page["total_pnl"] = page["totals"]["pnl"]
    page["total_margin"] = page["totals"]["margin"]
    page["total_sl_amount"] = page["totals"]["sl_amount"]
    return page


# ---------------------------------------------------------------- price triggers
TRIGGER_COLUMNS = {
    "id": Col(price_triggers.c.id, "number"),
    "status": Col(price_triggers.c.status),
    "symbol": Col(price_triggers.c.symbol),
    "condition": Col(price_triggers.c.direction),
    "trigger_price": Col(price_triggers.c.trigger_price, "number"),
    "side": Col(price_triggers.c.side),
    "stop_loss": Col(price_triggers.c.stop_loss, "number"),
    "take_profit": Col(price_triggers.c.take_profit, "number"),
    "mode": Col(price_triggers.c.mode),
    "note": Col(price_triggers.c.note),
    "created_at": Col(price_triggers.c.created_at, "time"),
    "created_by": Col(price_triggers.c.created_by),
    "triggered_at": Col(price_triggers.c.triggered_at, "time"),
    "fired_price": Col(price_triggers.c.fired_price, "number"),
    "result": Col(price_triggers.c.result),
}


@router.get("/trading/triggers/page", summary="Price triggers (paged, sorted, filtered on the server)")
def triggers_page(p: GridParams = Depends(grid_params)):
    st = price_triggers.c.status
    bar = {
        "symbol": _eq(price_triggers.c.symbol),
        "side": _eq(price_triggers.c.side),
        "status": lambda v: st.in_(("active", "executing")) if v == "open" else (
            st.notin_(("active", "executing")) if v == "done" else st == v),
        "mode": _eq(price_triggers.c.mode),
        **time_range_bar(price_triggers.c.created_at),
    }
    return query_table(price_triggers, p, TRIGGER_COLUMNS, search=("symbol", "note", "result"), bar=bar,
                       default_sort="id", row=pt._row)


# ---------------------------------------------------------------- scheduler symbols
@router.get("/trading/scheduler/symbols/page", summary="Scheduler per-symbol status (paged)")
def scheduler_symbols_page(p: GridParams = Depends(grid_params)):
    symbols = ts.get_schedule_status().get("symbols") or {}
    items = [{"symbol": s, **(v or {})} for s, v in symbols.items()]
    kinds = {"symbol": "text", "bias": "text", "current_price": "number", "last_action": "text",
             "last_reason": "text", "updated_at": "time"}
    bar = {"symbol": lambda i, v: i["symbol"] == v, "last_action": lambda i, v: i.get("last_action") == v}
    return query_list(items, p, kinds, search=("symbol", "bias", "last_reason"), bar=bar, default_sort="symbol")


# ---------------------------------------------------------------- logs (admin: /logs prefix)
LOG_COLUMNS = {
    "id": Col(app_logs.c.id, "number"),
    "ts": Col(app_logs.c.ts, "time"),
    "level": Col(app_logs.c.level),
    "source": Col(app_logs.c.source),
    "message": Col(app_logs.c.message),
}


# Sources whose entries are failed API calls (they carry details.status_code).
API_SOURCES = ("http", "delta_api", "unhandled_exception")


def _log_row(r):
    d = dict(r._mapping)
    d["ts"] = db.iso(d["ts"])
    details = d.get("details") if isinstance(d.get("details"), dict) else {}
    d["status_code"] = details.get("status_code")
    return d


@router.get("/logs/page", summary="Application log (paged, sorted, filtered on the server; admin only)")
def logs_page(p: GridParams = Depends(grid_params)):
    bar = {
        "level": lambda v: app_logs.c.level == str(v).upper(),
        "source": _eq(app_logs.c.source),
        "api_only": lambda v: app_logs.c.source.in_(API_SOURCES) if str(v).lower() in ("1", "true", "yes") else None,
        "text": lambda v: or_(func.lower(app_logs.c.message).like(f"%{str(v).lower()}%"),
                              func.lower(cast(app_logs.c.details, Text)).like(f"%{str(v).lower()}%")),
        **time_range_bar(app_logs.c.ts),
    }
    return query_table(app_logs, p, LOG_COLUMNS, search=("message", "source"), bar=bar, default_sort="id",
                       row=_log_row)


@router.get("/logs/stats", summary="Log totals: errors, warnings, failed API calls (admin only)")
def logs_stats():
    with db.begin() as conn:
        by_level = dict(conn.execute(select(app_logs.c.level, func.count()).group_by(app_logs.c.level)).all())
        api_rows = conn.execute(select(app_logs.c.details).where(app_logs.c.source.in_(API_SOURCES))).scalars().all()
    codes = [(d or {}).get("status_code") if isinstance(d, dict) else None for d in api_rows]
    return {
        "total": sum(by_level.values()),
        "errors": by_level.get("ERROR", 0), "warnings": by_level.get("WARNING", 0), "info": by_level.get("INFO", 0),
        "api_4xx": sum(1 for c in codes if isinstance(c, int) and 400 <= c < 500),
        "api_5xx": sum(1 for c in codes if isinstance(c, int) and c >= 500),
        "api_no_response": sum(1 for c in codes if c is None),
    }


@router.get("/logs/facets", summary="Distinct log sources (for filters; admin only)")
def logs_facets():
    with db.begin() as conn:
        sources = conn.execute(select(app_logs.c.source).distinct().order_by(app_logs.c.source)).scalars().all()
    return {"source": sources, "level": ["INFO", "WARNING", "ERROR"]}


# ---------------------------------------------------------------- backtest results
BT_COLUMNS = {
    "seq": Col(backtest_trades.c.seq, "number"),
    "symbol": Col(backtest_trades.c.symbol),
    "side": Col(backtest_trades.c.side),
    "entry_time": Col(backtest_trades.c.entry_time, "text"),
    "exit_time": Col(backtest_trades.c.exit_time, "text"),
    "exit_reason": Col(backtest_trades.c.exit_reason),
    "pnl": Col(backtest_trades.c.pnl, "number"),
}


def _bt_row(r):
    d = dict(r.trade_json or {})
    d["seq"] = r.seq
    return d


def _run_summary(run_id):
    with db.begin() as conn:
        s = conn.execute(select(backtest_runs.c.summary_json).where(backtest_runs.c.run_id == run_id)).scalar()
    if s is None:
        raise HTTPException(404, f"Backtest run {run_id} not found - run the backtest again.")
    return s


# ---------------------------------------------------------------- backtest report selection
# The backtest report's chip bar: one selection narrows the whole report (trade
# log, by symbol, by tier, summary, equity curve). Every value list is a comma
# list; values inside one list are OR-ed, the lists are AND-ed. Nothing chosen
# = the whole run, served from the stored summary as before.
BT_RESULTS = ("win", "loss", "time", "open")


def _bt_result(t):
    """win / loss / time / open, counted the same way as strategy_core._stats."""
    reason = t.get("exit_reason")
    if reason in strategy_core.EXIT_REASONS or reason == "LOCK_STOP":
        return "win"
    return {"SL": "loss", "TIME": "time", "OPEN": "open"}.get(reason)


def _csv(v):
    return [x.strip() for x in str(v).split(",") if x.strip()] if v else []


def bt_selection(symbols: str | None = Query(None, description="comma list, e.g. BTCUSD,ETHUSD"),
                 sides: str | None = Query(None, description="BUY and/or SELL"),
                 results: str | None = Query(None, description="comma list of win, loss, time, open"),
                 exit_reasons: str | None = Query(None, description="comma list, e.g. T2,T3"),
                 strategies: str | None = Query(None, description="comma list, e.g. price_action,smc"),
                 entry_from: str | None = Query(None, description="first entry day (IST), YYYY-MM-DD"),
                 entry_to: str | None = Query(None, description="last entry day (IST), YYYY-MM-DD")) -> dict:
    """FastAPI dependency: the report selection, {} when nothing is chosen."""
    sel = {k: _csv(v) for k, v in (("symbols", symbols), ("sides", sides), ("results", results),
                                    ("exit_reasons", exit_reasons), ("strategies", strategies)) if _csv(v)}
    bad = [r for r in sel.get("results", []) if r not in BT_RESULTS]
    if bad:
        raise HTTPException(400, f"Unknown result: {bad[0]} (use {', '.join(BT_RESULTS)})")
    if entry_from:
        sel["entry_from"] = listing.parse_time(entry_from)
    if entry_to:
        sel["entry_to"] = listing.parse_time(entry_to) + timedelta(days=1)  # the whole last day
    if sel.get("entry_from") and sel.get("entry_to") and sel["entry_to"] <= sel["entry_from"]:
        raise HTTPException(400, "Entry 'to' day must not be before the 'from' day.")
    return sel


def _bt_trades(run_id, summary):
    """Every trade of the run as the trade log shows it. Single-strategy runs
    don't store a strategy per trade: they get the run's."""
    with db.begin() as conn:
        rows = conn.execute(select(backtest_trades.c.seq, backtest_trades.c.trade_json)
                            .where(backtest_trades.c.run_id == run_id).order_by(backtest_trades.c.seq)).all()
    out = [_bt_row(r) for r in rows]
    for t in out:
        t.setdefault("strategy", summary.get("strategy"))
    return out


def _bt_select(trades_, sel):
    def keep(t):
        if "symbols" in sel and t.get("symbol") not in sel["symbols"]:
            return False
        if "sides" in sel and t.get("side") not in sel["sides"]:
            return False
        if "results" in sel and _bt_result(t) not in sel["results"]:
            return False
        if "exit_reasons" in sel and t.get("exit_reason") not in sel["exit_reasons"]:
            return False
        if "strategies" in sel and t.get("strategy") not in sel["strategies"]:
            return False
        if "entry_from" in sel or "entry_to" in sel:
            if not t.get("entry_time"):
                return False
            at = listing.parse_time(t["entry_time"])
            if "entry_from" in sel and at < sel["entry_from"]:
                return False
            if "entry_to" in sel and at >= sel["entry_to"]:
                return False
        return True
    return [t for t in trades_ if keep(t)]


def _bt_stats(group):
    wins, losses, win_rate = strategy_core._stats(group)
    return {"trades": len(group), "wins": len(wins), "losses": len(losses),
            "time_exits": len(group) - len(wins) - len(losses), "win_rate": round(win_rate, 1),
            "total_pnl": round(sum(t.get("pnl") or 0 for t in group), 2)}, wins


def _bt_selection_report(stored, picked, all_count):
    """Summary + equity curve of the chosen trades. Each trade keeps the P&L it
    had in the full run (its size came from the run's equity at the time); the
    curve adds them up in exit order from the starting capital."""
    start = float(stored.get("start_capital") or strategy_core.START_CAPITAL)
    equity = peak = start
    max_dd = 0.0
    curve = [{"time": stored.get("from_date"), "equity": round(start, 2)}]
    for t in sorted(picked, key=lambda t: (str(t.get("exit_time") or t.get("entry_time") or ""), t["seq"])):
        equity += float(t.get("pnl") or 0)
        peak = max(peak, equity)
        max_dd = max(max_dd, (peak - equity) / peak * 100 if peak > 0 else 0)
        curve.append({"time": t.get("exit_time") or t.get("entry_time"), "equity": round(equity, 2)})

    overall, wins = _bt_stats(picked)
    bars = lambda group: round(sum(t.get("bars_held") or 0 for t in group) / len(group), 1) if group else None
    by_symbol = {}
    for symbol in list(stored.get("by_symbol") or {}) + sorted({t.get("symbol") for t in picked} - set(stored.get("by_symbol") or {})):
        st = [t for t in picked if t.get("symbol") == symbol]
        stats, sw = _bt_stats(st)
        by_symbol[symbol] = {**stats, "avg_bars_to_win": bars(sw)}
    tiers = list(stored.get("by_confluence_tier") or stored.get("by_tier") or {})
    tiers += sorted({str(t.get("confluence_tier")) for t in picked if t.get("confluence_tier")} - set(tiers))
    by_tier = {}
    for tier in tiers:
        stats, _ = _bt_stats([t for t in picked if t.get("confluence_tier") == tier])
        by_tier[tier] = {k: stats[k] for k in ("trades", "wins", "losses", "win_rate", "total_pnl")}
    by_strategy = {}
    for name in sorted({t.get("strategy") for t in picked if t.get("strategy")}):
        stats, _ = _bt_stats([t for t in picked if t.get("strategy") == name])
        by_strategy[name] = stats

    gross_win = sum(t["pnl"] for t in picked if (t.get("pnl") or 0) > 0)
    gross_loss = sum(-t["pnl"] for t in picked if (t.get("pnl") or 0) < 0)
    summary = {
        **stored,
        "final_equity": round(equity, 2),
        "total_return_pct": round((equity - start) / start * 100, 2) if start else 0.0,
        "total_trades": len(picked), "wins": overall["wins"], "losses": overall["losses"],
        "time_exits": len([t for t in picked if t.get("exit_reason") == "TIME"]),
        "open_trades": len([t for t in picked if t.get("exit_reason") == "OPEN"]),
        "win_rate_pct": overall["win_rate"], "max_drawdown_pct": round(max_dd, 2),
        "avg_bars_to_win_1h": bars(wins), "avg_hours_to_win": bars(wins),
        "profit_factor": round(gross_win / gross_loss, 2) if gross_loss else None,
        "expectancy_r_per_trade": round(sum(t.get("r_multiple") or 0 for t in picked) / len(picked), 3) if picked else 0.0,
        "total_fees": round(sum(t.get("fees") or 0 for t in picked), 2),
        "by_symbol": by_symbol, "by_confluence_tier": by_tier, "by_strategy": by_strategy,
        "selected": True, "selected_trades": len(picked), "all_trades": all_count,
    }
    timeframe = stored.get("timeframe") or "1h"
    if timeframe in strategy_core.TIMEFRAMES:
        strategy_core.per_hour(summary, timeframe)
    return summary, curve


def _bt_selected(run_id, sel):
    """(stored summary, chosen trades, all trades) of a run."""
    stored = _run_summary(run_id)
    all_trades = _bt_trades(run_id, stored)
    return stored, _bt_select(all_trades, sel), all_trades


BT_KINDS = {"seq": "number", "symbol": "text", "side": "text", "entry_time": "text", "exit_time": "text",
            "exit_reason": "text", "pnl": "number"}


@router.get("/backtest/runs/{run_id}/trades", summary="Trade log of one backtest run (paged)")
def backtest_trades_page(run_id: str, p: GridParams = Depends(grid_params), sel: dict = Depends(bt_selection)):
    if not p.sort:
        p.sort, p.order = "seq", "asc"
    if sel:
        _, picked, _ = _bt_selected(run_id, sel)
        bar = {k: (lambda key: lambda i, v: i.get(key) == v)(k) for k in ("symbol", "side", "exit_reason")}
        return query_list(picked, p, BT_KINDS, search=("symbol", "exit_reason"), bar=bar, default_sort="seq",
                          sums=("pnl",))
    _run_summary(run_id)  # 404 for unknown runs
    bar = {"symbol": _eq(backtest_trades.c.symbol), "side": _eq(backtest_trades.c.side),
           "exit_reason": _eq(backtest_trades.c.exit_reason)}
    return query_table(backtest_trades, p, BT_COLUMNS, search=("symbol", "exit_reason"), bar=bar,
                       default_sort="seq", base_where=backtest_trades.c.run_id == run_id, row=_bt_row, sums=("pnl",))


@router.get("/backtest/runs/{run_id}/selection",
            summary="Summary, equity curve and filter choices of one backtest run for a selection")
def backtest_selection(run_id: str, sel: dict = Depends(bt_selection)):
    """facets: the values the run's trades have (the chips to offer).
    summary / equity_curve: recomputed for the selection; null with no selection
    (the stored ones apply)."""
    stored, picked, all_trades = _bt_selected(run_id, sel)
    facets = {
        "symbols": [s for s in (stored.get("by_symbol") or {}) if any(t.get("symbol") == s for t in all_trades)]
                   + sorted({t.get("symbol") for t in all_trades if t.get("symbol")} - set(stored.get("by_symbol") or {})),
        "sides": [s for s in ("BUY", "SELL") if any(t.get("side") == s for t in all_trades)],
        "results": [r for r in BT_RESULTS if any(_bt_result(t) == r for t in all_trades)],
        "exit_reasons": [r for r in ("T1", "T2", "T3", "LOCK_STOP", "SL", "TIME", "OPEN")
                         if any(t.get("exit_reason") == r for t in all_trades)]
                        + sorted({str(t.get("exit_reason")) for t in all_trades if t.get("exit_reason")}
                                 - {"T1", "T2", "T3", "LOCK_STOP", "SL", "TIME", "OPEN"}),
        "strategies": sorted({t.get("strategy") for t in all_trades if t.get("strategy")}),
    }
    if not sel:
        return {"facets": facets, "summary": None, "equity_curve": None}
    summary, curve = _bt_selection_report(stored, picked, len(all_trades))
    return {"facets": facets, "summary": summary, "equity_curve": curve}


@router.get("/backtest/runs/{run_id}/by-symbol", summary="Per-symbol stats of one backtest run (paged)")
def backtest_by_symbol(run_id: str, p: GridParams = Depends(grid_params), sel: dict = Depends(bt_selection)):
    s = _run_summary(run_id)
    if sel:
        _, picked, all_trades = _bt_selected(run_id, sel)
        s, _ = _bt_selection_report(s, picked, len(all_trades))
    items = [{"symbol": k, **v} for k, v in (s.get("by_symbol") or {}).items()]
    kinds = {"symbol": "text", "trades": "number", "wins": "number", "losses": "number", "time_exits": "number",
             "win_rate": "number", "total_pnl": "number", "avg_bars_to_win": "number"}
    return query_list(items, p, kinds, search=("symbol",), default_sort="symbol", sums=("total_pnl",))


@router.get("/backtest/runs/{run_id}/by-strategy", summary="Per-strategy stats of one backtest run (paged)")
def backtest_by_strategy(run_id: str, p: GridParams = Depends(grid_params), sel: dict = Depends(bt_selection)):
    """Price Action vs SMC in a portfolio run (one row in a single-strategy run),
    over the report selection when one is given."""
    stored, picked, _ = _bt_selected(run_id, sel)
    names = list(stored.get("by_strategy") or {})
    names += sorted({t["strategy"] for t in picked if t.get("strategy")} - set(names))
    items = []
    for name in names:
        group = [t for t in picked if t.get("strategy") == name]
        stats, _ = _bt_stats(group)
        gross_win = sum(t["pnl"] for t in group if (t.get("pnl") or 0) > 0)
        gross_loss = sum(-t["pnl"] for t in group if (t.get("pnl") or 0) < 0)
        items.append({"strategy": name, **stats,
                      "profit_factor": round(gross_win / gross_loss, 2) if gross_loss else None,
                      "avg_r": round(sum(t.get("r_multiple") or 0 for t in group) / len(group), 3) if group else None,
                      "fees": round(sum(t.get("fees") or 0 for t in group), 2)})
    kinds = {"strategy": "text", "trades": "number", "wins": "number", "losses": "number", "time_exits": "number",
             "win_rate": "number", "profit_factor": "number", "avg_r": "number", "fees": "number", "total_pnl": "number"}
    return query_list(items, p, kinds, search=("strategy",), default_sort="strategy", sums=("total_pnl", "fees"))


@router.get("/backtest/runs/{run_id}/by-tier", summary="Per-confluence-tier stats of one backtest run (paged)")
def backtest_by_tier(run_id: str, p: GridParams = Depends(grid_params), sel: dict = Depends(bt_selection)):
    s = _run_summary(run_id)
    if sel:
        _, picked, all_trades = _bt_selected(run_id, sel)
        s, _ = _bt_selection_report(s, picked, len(all_trades))
    items = [{"tier": k, **v} for k, v in (s.get("by_confluence_tier") or s.get("by_tier") or {}).items()]
    kinds = {"tier": "text", "trades": "number", "wins": "number", "losses": "number", "win_rate": "number",
             "total_pnl": "number"}
    return query_list(items, p, kinds, search=("tier",), default_sort="tier")


# ---------------------------------------------------------------- P&L summaries
@router.get("/trading/pnl/today", summary="Today's P&L (IST day): realized from closed trades + unrealized")
def pnl_today():
    start = listing.ist_day_start()
    with db.begin() as conn:
        rows = conn.execute(select(trades.c.pnl, trades.c.is_paper).where(trades.c.closed_at >= start)).all()
    realized = sum(r.pnl or 0 for r in rows)
    wins = sum(1 for r in rows if (r.pnl or 0) > 0)
    unrealized = sum(i["pnl"] for i in open_positions_with_pnl() if i["pnl"] is not None)
    return {
        "date": start.date().isoformat(), "since": start.isoformat(),
        "realized": realized, "unrealized": unrealized, "total": realized + unrealized,
        "closed_trades": len(rows), "wins": wins, "losses": len(rows) - wins,
    }


def _period_start(dt, period):
    d = dt.astimezone(IST)
    if period == "month":
        return d.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    d = d.replace(hour=0, minute=0, second=0, microsecond=0)
    return d - timedelta(days=d.weekday())  # Monday


def _shift(start, period, n):
    if period == "week":
        return start + timedelta(weeks=n)
    m = start.month - 1 + n
    return start.replace(year=start.year + m // 12, month=m % 12 + 1)


@router.get("/trading/pnl/periods", summary="Realized P&L per IST week or month (for the Dashboard chart)")
def pnl_periods(period: str = Query("week", pattern="^(week|month)$"),
                mode: str = Query("all", pattern="^(all|paper|live)$"),
                count: int = Query(12, ge=1, le=60)):
    current = _period_start(datetime.now(timezone.utc), period)
    first = _shift(current, period, -(count - 1))
    q = select(trades.c.closed_at, trades.c.pnl).where(trades.c.closed_at >= first)
    if mode != "all":
        q = q.where(trades.c.is_paper.is_(mode == "paper"))
    with db.begin() as conn:
        rows = conn.execute(q).all()
    buckets = []
    for n in range(count):
        start = _shift(first, period, n)
        buckets.append({"start": start.date().isoformat(), "end": (_shift(start, period, 1) - timedelta(days=1)).date().isoformat(),
                        "pnl": 0.0, "trades": 0, "wins": 0})
    index = {b["start"]: b for b in buckets}
    for r in rows:
        if r.closed_at is None:
            continue
        b = index.get(_period_start(r.closed_at, period).date().isoformat())
        if b:
            b["pnl"] += r.pnl or 0
            b["trades"] += 1
            b["wins"] += 1 if (r.pnl or 0) > 0 else 0
    return {"period": period, "mode": mode, "buckets": buckets,
            "total": sum(b["pnl"] for b in buckets), "trades": sum(b["trades"] for b in buckets)}


# ---------------------------------------------------------------- backtest decision log
BT_DECISION_COLUMNS = {
    "seq": Col(backtest_decisions.c.seq, "number"),
    "ts": Col(backtest_decisions.c.ts, "time"),
    "symbol": Col(backtest_decisions.c.symbol),
    "strategy": Col(backtest_decisions.c.strategy),
    "action": Col(backtest_decisions.c.action),
    "side": Col(backtest_decisions.c.side),
    "price": Col(backtest_decisions.c.price, "number"),
    "bar_time": Col(backtest_decisions.c.bar_time),
    "reason": Col(backtest_decisions.c.reason),
}


@router.get("/backtest/runs/{run_id}/decisions", summary="Per-bar decision log of one backtest run (paged)")
def backtest_decisions_page(run_id: str, p: GridParams = Depends(grid_params)):
    _run_summary(run_id)
    t = backtest_decisions
    bar = {"symbol": _eq(t.c.symbol), "action": _eq(t.c.action), "strategy": _eq(t.c.strategy),
           **time_range_bar(t.c.ts)}
    return query_table(t, p, BT_DECISION_COLUMNS, search=("reason", "symbol", "action"), bar=bar, default_sort="seq",
                       base_where=t.c.run_id == run_id, row=_iso_row("ts"))


@router.get("/backtest/runs/{run_id}/decisions/facets", summary="Distinct symbols/actions/strategies of a run's decisions")
def backtest_decisions_facets(run_id: str):
    t = backtest_decisions
    with db.begin() as conn:
        out = {f: conn.execute(select(getattr(t.c, f)).where(t.c.run_id == run_id).distinct()
                               .order_by(getattr(t.c, f))).scalars().all() for f in ("symbol", "action", "strategy")}
    out["strategy"] = [{"value": v, "label": STRATEGY_LABELS.get(v, v)} for v in out["strategy"]]
    return out


# ---------------------------------------------------------------- live vs backtest
_BAR_RE = re.compile(r"^\[[^\]]+\] (\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}[+-]\d{2}:\d{2}):")
_PRICE_RE = re.compile(r"@ ~?([\d.]+)")

COMPARE_KINDS = {"symbol": "text", "strategy": "text", "bar_time": "time", "status": "text",
                 "backtest_kind": "text", "live_kind": "text", "backtest_price": "number", "live_price": "number"}

STATUS_TEXT = {
    "match": "Same decision",
    "mismatch": "Different decision",
    "explained": "Different, explained",
    "backtest_only": "Not evaluated live",
    "live_only": "Live only",
}


def _bt_kind(action, reason):
    if action == "ENTRY":
        return "entry"
    if action == "SKIP":
        return "skip"
    if action == "NO_SIGNAL":
        return "filtered" if "failed the confirmation filters" in (reason or "") else "no_touch"
    return None


def _live_kind(action, reason):
    if action in ("PAPER_ENTRY", "LIVE_ENTRY"):
        return "entry"
    if action == "NO_SIGNAL":
        return "filtered" if "failed the confirmation filters" in (reason or "") else "no_touch"
    if action in ("SKIP", "ERROR"):
        return "skip"
    return None


def _compare_rows(run_id):
    """Backtest vs live decisions of one run's window, keyed by (symbol,
    strategy, bar_time) - the closed 1H bar's open time, UTC."""
    summary = _run_summary(run_id)
    t = backtest_decisions
    with db.begin() as conn:
        bt = conn.execute(select(t.c.symbol, t.c.strategy, t.c.bar_time, t.c.action, t.c.side, t.c.price, t.c.reason)
                          .where(t.c.run_id == run_id, t.c.action.in_(("ENTRY", "NO_SIGNAL", "SKIP")))).all()
        trade_rows = conn.execute(select(backtest_trades.c.symbol, backtest_trades.c.entry_time, backtest_trades.c.exit_time)
                                  .where(backtest_trades.c.run_id == run_id)).all()
    strategies = {r.strategy for r in bt} or {summary.get("strategy") or "price_action"}
    start = listing.parse_time(summary["from_date"])
    end = listing.parse_time(summary["to_date"]) + timedelta(days=1, hours=2)  # decisions land up to ~10 min after a bar
    with db.begin() as conn:
        live = conn.execute(select(decisions.c.ts, decisions.c.symbol, decisions.c.strategy, decisions.c.bar_time,
                                   decisions.c.action, decisions.c.reason)
                            .where(decisions.c.ts >= start, decisions.c.ts <= end,
                                   decisions.c.action.in_(("NO_SIGNAL", "PAPER_ENTRY", "LIVE_ENTRY", "SKIP", "ERROR")))).all()

    rows = {}
    for r in bt:
        key = (r.symbol, r.strategy, r.bar_time)
        rows[key] = {"symbol": r.symbol, "strategy": r.strategy, "bar_time": r.bar_time,
                     "backtest_kind": _bt_kind(r.action, r.reason), "backtest_side": r.side, "backtest_price": r.price,
                     "backtest_reason": r.reason, "live_kind": None, "live_price": None, "live_reason": None,
                     "live_action": None, "live_ts": None}
    for r in live:
        strategy = r.strategy or _legacy_strategy(r.reason)
        if strategy not in strategies:
            continue
        bar_time = r.bar_time
        if not bar_time:
            m = _BAR_RE.match(r.reason or "")
            bar_time = m.group(1) if m else None
        if not bar_time:
            continue
        kind = _live_kind(r.action, r.reason)
        if kind is None:
            continue
        key = (r.symbol, strategy, bar_time)
        row = rows.setdefault(key, {"symbol": r.symbol, "strategy": strategy, "bar_time": bar_time,
                                    "backtest_kind": None, "backtest_side": None, "backtest_price": None,
                                    "backtest_reason": None})
        m = _PRICE_RE.search(r.reason or "") if kind == "entry" else None
        row.update(live_kind=kind, live_action=r.action, live_reason=r.reason, live_ts=db.iso(r.ts),
                   live_price=float(m.group(1)) if m else None)

    # Bars the backtest spent inside a trade (it doesn't evaluate entries then).
    in_trade = {}
    for tr in trade_rows:
        if tr.entry_time:
            in_trade.setdefault(tr.symbol, []).append((tr.entry_time, tr.exit_time or "9999"))

    out = []
    for row in rows.values():
        b, l = row["backtest_kind"], row.get("live_kind")
        note = None
        if b and l:
            if b == l:
                status = "match"
                if b == "entry":
                    note = ("Both entered at market after the bar closed (backtest: the bar's close; live: the mark "
                            "price at the scheduler check a few minutes later), so prices differ slightly.")
                elif b == "skip":
                    note = "Both had the signal and both skipped it: the price was already past the stop / T1."
            elif {b, l} == {"skip", "entry"}:
                status, note = "explained", ("Same signal; one side skipped it - live's risk gates (max positions, "
                                             "daily loss limit) or the price moved past SL/T1 between the bar close "
                                             "and the live check.")
            else:
                status = "mismatch"
                note = "Different outcome on the same closed bar - check the candle data both used."
        elif b:
            status = "backtest_only"
            note = ("Live didn't evaluate this bar: scheduler stopped, a position was already open on the symbol, "
                    "or the other strategy entered first.")
        else:
            busy = any(e <= row["bar_time"] < x for e, x in in_trade.get(row["symbol"], []))
            if busy:
                status, note = "explained", "The backtest was in a trade on this bar, so it didn't look for entries."
            else:
                status, note = "live_only", "Live decided on a bar the backtest didn't evaluate."
        row.update(status=status, status_text=STATUS_TEXT[status], note=note,
                   id=f"{row['symbol']}|{row['strategy']}|{row['bar_time']}")
        out.append(row)
    return out


@router.get("/backtest/runs/{run_id}/compare", summary="Live vs backtest decisions for a run's window (paged)")
def backtest_compare(run_id: str, p: GridParams = Depends(grid_params)):
    rows = _compare_rows(run_id)
    bar = {
        "status": lambda i, v: i["status"] == v,
        "symbol": lambda i, v: i["symbol"] == v,
        "strategy": lambda i, v: i["strategy"] == v,
        "kind": lambda i, v: v in (i.get("backtest_kind"), i.get("live_kind")),
        "from": lambda i, v: listing.parse_time(i["bar_time"]) >= listing.parse_time(v),
        "to": lambda i, v: listing.parse_time(i["bar_time"]) <= listing.parse_time(v),
    }
    page = query_list(rows, p, COMPARE_KINDS, search=("symbol", "backtest_reason", "live_reason"), bar=bar,
                      default_sort="bar_time")
    counts = {k: 0 for k in STATUS_TEXT}
    for r in rows:
        counts[r["status"]] += 1
    page["counts"] = counts
    page["live_evaluated"] = sum(1 for r in rows if r.get("live_kind"))
    page["backtest_evaluated"] = sum(1 for r in rows if r["backtest_kind"])
    return page


# ---------------------------------------------------------------- next signal per symbol
# When the scheduler will next decide on each symbol (Price Action and SMC) and at
# which prices that decision would be an entry - from the same
# strategy_core.live_signal() the scheduler trades with, so the levels shown
# are exactly the ones it will test against the next closed 1H bar.
_next_cache = {}          # (symbol, strategy name) -> (last_closed_bar, computed dict)
_NEXT_STALE_SECONDS = 15 * 60


def _ensure_fresh_candles():
    """The scheduler refreshes data/ every 10 minutes while it runs; when it's
    stopped, fetch here if the candles are stale."""
    import os
    import time as _time
    import fetch_data
    import smc_api
    p = os.path.join(smc_api.DATA_DIR, f"{strategy_core.SYMBOLS[0]}_1h.csv")
    if not os.path.exists(p) or _time.time() - os.path.getmtime(p) > _NEXT_STALE_SECONDS:
        with smc_api._fetch_lock:
            fetch_data.main()


def _next_check_time(bar_close, scheduler):
    """First scheduler tick at/after the bar close (ticks every interval)."""
    if not scheduler.get("running") or not scheduler.get("next_run"):
        return None
    tick = listing.parse_time(scheduler["next_run"])
    step = timedelta(minutes=scheduler.get("interval_minutes") or 10)
    while tick < bar_close:
        tick += step
    return tick


def _pct(price, level):
    return (level - price) / price * 100 if price and level is not None else None


_LEVEL_KEYS = ("buy_entry", "buy_sl", "buy_t1", "sell_entry", "sell_sl", "sell_t1")


def _num_or_none(v):
    return float(v) if v is not None else None


def _next_base(strategy, symbol, df_1h, df_4h):
    """Strategy-independent view of live_signal()'s next plan: bias, confluence,
    which sides it would take and their entry/SL/T1."""
    sig = strategy_core.live_signal(strategy, symbol, df_1h, df_4h)
    plan = sig["next_plan"] or {}
    bias = plan.get("bias") or ""
    base = {"last_closed_bar": sig["bar_time"], "bias": bias or None, "confluence": plan.get("confluence")}
    if strategy.name == "smc":
        # SMC nests one setup per side: plan["buy"] / plan["sell"] = {entry, sl, t1, ...}
        for side in ("buy", "sell"):
            setup = plan.get(side) or {}
            base[f"take_{side}"] = bool(setup)
            for k in ("entry", "sl", "t1"):
                base[f"{side}_{k}"] = _num_or_none(setup.get(k))
    else:
        base["take_buy"] = "BUY-ON-DIPS" in bias or "RANGE" in bias
        base["take_sell"] = "SELL-ON-RISE" in bias or "RANGE" in bias
        base.update({k: _num_or_none(plan.get(k)) for k in _LEVEL_KEYS})
    return base


def _next_signal_rows():
    import smc_api
    from smc import SMC
    from strategy_pa import PriceAction
    _ensure_fresh_candles()
    strategies = [PriceAction(), SMC()]          # the same two the scheduler trades
    scheduler = ts.get_schedule_status()
    prices = pt.cached_mark_prices()
    rows = []
    for symbol in strategy_core.SYMBOLS:
        try:
            df_1h, df_4h = smc_api._candles(symbol)
            last_bar = str(strategy_core.closed_only(df_1h, strategy_core.H1)["datetime"].iloc[-1])
            position = rm.get_open_position(symbol)
        except Exception as e:
            for strategy in strategies:
                rows.append({"symbol": symbol, "strategy": strategy.name, "strategy_label": strategy.label,
                             "status": "error", "note": f"Couldn't compute: {e}"})
            continue
        price = prices.get(symbol)
        for strategy in strategies:
            try:
                key = (symbol, strategy.name)
                cached = _next_cache.get(key)
                if cached and cached[0] == last_bar:
                    base = cached[1]
                else:
                    base = _next_base(strategy, symbol, df_1h, df_4h)
                    _next_cache[key] = (last_bar, base)
                bar_open = listing.parse_time(base["last_closed_bar"]) + timedelta(hours=1)   # the forming bar
                bar_close = bar_open + timedelta(hours=1)
                check = _next_check_time(bar_close, scheduler)
                if position:
                    status, note = "position_open", "A position is open on this symbol - entries aren't checked until it closes."
                elif not scheduler.get("running"):
                    status, note = "scheduler_stopped", "The scheduler is stopped - nothing is checked until it starts."
                elif not (base["take_buy"] or base["take_sell"]):
                    why = base["confluence"] if strategy.name == "smc" and base["confluence"] else f"bias {base['bias'] or 'none'}"
                    status, note = "no_setup", f"No buy or sell setup ({why})."
                else:
                    status, note = "waiting", "Checked when the 1H candle closes."
                buy = base["take_buy"] and base["buy_entry"] is not None
                sell = base["take_sell"] and base["sell_entry"] is not None
                rows.append({
                    "symbol": symbol, "strategy": strategy.name, "strategy_label": strategy.label,
                    "status": status, "note": note,
                    "bias": base["bias"], "confluence": base["confluence"], "price": price,
                    "last_closed_bar": base["last_closed_bar"], "bar_open": bar_open.isoformat(),
                    "bar_close": bar_close.isoformat(), "next_check": check.isoformat() if check else None,
                    "buy_entry": base["buy_entry"] if buy else None, "buy_sl": base["buy_sl"] if buy else None,
                    "buy_t1": base["buy_t1"] if buy else None,
                    "buy_distance_pct": _pct(price, base["buy_entry"]) if buy else None,
                    "sell_entry": base["sell_entry"] if sell else None, "sell_sl": base["sell_sl"] if sell else None,
                    "sell_t1": base["sell_t1"] if sell else None,
                    "sell_distance_pct": _pct(price, base["sell_entry"]) if sell else None,
                })
            except Exception as e:
                rows.append({"symbol": symbol, "strategy": strategy.name, "strategy_label": strategy.label,
                             "status": "error", "note": f"Couldn't compute: {e}"})
    return rows, scheduler


NEXT_KINDS = {"symbol": "text", "strategy": "text", "status": "text", "bias": "text", "price": "number",
              "bar_close": "time", "next_check": "time", "buy_entry": "number", "buy_distance_pct": "number",
              "sell_entry": "number", "sell_distance_pct": "number"}


@router.get("/trading/next-signals/page",
            summary="When each symbol is next checked, per strategy (Price Action and SMC), and its entry levels")
def next_signals_page(p: GridParams = Depends(grid_params)):
    rows, scheduler = _next_signal_rows()
    bar = {"symbol": lambda i, v: i["symbol"] == v, "status": lambda i, v: i["status"] == v,
           "strategy": lambda i, v: i["strategy"] == v}
    page = query_list(rows, p, NEXT_KINDS, search=("symbol", "bias", "note", "confluence"), bar=bar,
                      default_sort="symbol")
    page.update(scheduler_running=bool(scheduler.get("running")), interval_minutes=scheduler.get("interval_minutes"),
                server_time=datetime.now(timezone.utc).isoformat())
    return page
