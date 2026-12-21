"""
Analysis & backtest result storage (replaces the JSON files in data/ and
data_backtest/<run_id>/).

Each live-report pipeline step saves its whole output as one batch (all
symbols, one batch_id, one transaction); the next step loads the newest
batch. Return values are exactly what json.load() used to return from the
old files (same keys, same JSON round-trip of numpy/pandas values), so the
pipeline scripts and PDF builders didn't need any other change.

    step               old file                    table
    fetch_data         data/tickers.json           market_tickers
    analyze            data/plans.json             trade_plans
    options_fetch      data/options_plan.json      options_plans
    options_summary    data/options_summary.json   options_summaries
    iron_condor        data/iron_condors.json      iron_condors
    today_chain_fetch  data/today_chain.json       option_chain_snapshots
    backtest           data_backtest/<id>/*.json   backtest_runs / _trades / _equity_points

Candle CSVs (data/*.csv, data_backtest/<id>/*.csv) are a download cache of
exchange data and stay on disk.
"""
import json
import uuid

from sqlalchemy import func, select

import db
from db import (
    backtest_decisions, backtest_equity_points, backtest_runs, backtest_trades, iron_condors, market_tickers,
    option_chain_snapshots, options_plans, options_summaries, trade_plans,
)

KEEP_BATCHES = 30        # newest pipeline batches kept per table
KEEP_BACKTEST_RUNS = 200  # newest backtest runs kept
KEEP_DECISION_ROWS = 5_000_000      # decision-log rows over all stored backtests (~0.5 KB each)


class NoDataError(LookupError):
    """Raised when a pipeline step needs data an earlier step never saved."""


def _normalize(value):
    """The same JSON round-trip the old json.dump(default=str)/json.load did."""
    return json.loads(db.dumps(value))


def _new_batch():
    return uuid.uuid4().hex


def _prune(conn, table):
    batches = conn.execute(
        select(table.c.batch_id).group_by(table.c.batch_id)
        .order_by(func.max(table.c.id).desc()).offset(KEEP_BATCHES)
    ).scalars().all()
    if batches:
        conn.execute(table.delete().where(table.c.batch_id.in_(batches)))


def _save_batch(table, rows):
    batch = _new_batch()
    with db.begin() as conn:
        if rows:
            conn.execute(table.insert(), [dict(r, batch_id=batch) for r in rows])
            _prune(conn, table)
        else:
            # An empty result must read back as empty, not as the previous batch.
            conn.execute(table.delete())
    return batch


def _latest_rows(table, what):
    with db.begin() as conn:
        last_id = conn.execute(select(func.max(table.c.id))).scalar()
        if last_id is None:
            raise NoDataError(f"No {what} saved yet - run the earlier pipeline step first.")
        batch = conn.execute(select(table.c.batch_id).where(table.c.id == last_id)).scalar_one()
        return conn.execute(select(table).where(table.c.batch_id == batch).order_by(table.c.id)).all()


# ---------------------------------------------------------------- tickers
def save_tickers(summary):
    """summary: {symbol: {"ticker": {...}}} (fetch_data.main)."""
    rows = []
    for symbol, info in summary.items():
        ticker = (info or {}).get("ticker")
        rows.append({"symbol": symbol, "mark_price": db.num((ticker or {}).get("mark_price")),
                     "ticker_json": ticker})
    return _save_batch(market_tickers, rows)


def load_tickers():
    return {r.symbol: {"ticker": r.ticker_json} for r in _latest_rows(market_tickers, "tickers")}


# ---------------------------------------------------------------- trade plans
def save_plans(all_plans):
    """all_plans: {symbol: {"h4","h1","m15","plan"}} (analyze.run_live_analysis)."""
    rows = []
    for symbol, info in all_plans.items():
        plan = _normalize(info.get("plan"))
        p = plan or {}
        rows.append({
            "symbol": symbol,
            "bias": None if p.get("bias") is None else str(p.get("bias"))[:32],
            "confluence": None if p.get("confluence") is None else str(p.get("confluence"))[:64],
            "current_price": db.num(p.get("current_price")),
            **{k: db.num(p.get(k)) for k in ("buy_entry", "buy_sl", "buy_t1", "buy_t2",
                                              "sell_entry", "sell_sl", "sell_t1", "sell_t2")},
            "h4_json": _normalize(info.get("h4")),
            "h1_json": _normalize(info.get("h1")),
            "m15_json": _normalize(info.get("m15")),
            "plan_json": plan,
        })
    return _save_batch(trade_plans, rows)


def load_plans():
    return {r.symbol: {"h4": r.h4_json, "h1": r.h1_json, "m15": r.m15_json, "plan": r.plan_json}
            for r in _latest_rows(trade_plans, "trade plans")}



def load_plan_levels():
    """Latest buy/sell levels per symbol (the lines drawn on the charts).
    Returns (generated_at, [row dicts]); (None, []) if nothing saved yet."""
    try:
        rows = _latest_rows(trade_plans, "trade plans")
    except NoDataError:
        return None, []
    out = []
    for r in rows:
        out.append({
            "symbol": r.symbol, "bias": r.bias, "confluence": r.confluence, "plan_price": r.current_price,
            "buy": {"entry": r.buy_entry, "stop_loss": r.buy_sl, "target1": r.buy_t1, "target2": r.buy_t2,
                    "target3": (r.plan_json or {}).get("buy_t3")},
            "sell": {"entry": r.sell_entry, "stop_loss": r.sell_sl, "target1": r.sell_t1, "target2": r.sell_t2,
                     "target3": (r.plan_json or {}).get("sell_t3")},
        })
    return db.iso(rows[0].created_at), out

# ---------------------------------------------------------------- options plan
def save_options_plan(out):
    """out: {symbol: {"spot","bias","chain"}} (options_fetch.main)."""
    rows = [{"symbol": s, "spot": db.num((v or {}).get("spot")),
             "bias": None if (v or {}).get("bias") is None else str(v["bias"])[:32],
             "chain_json": _normalize(v)} for s, v in out.items()]
    return _save_batch(options_plans, rows)


def load_options_plan():
    try:
        rows = _latest_rows(options_plans, "options plan")
    except NoDataError:
        return {}
    return {r.symbol: r.chain_json for r in rows}


# ---------------------------------------------------------------- options summary
def save_options_summary(rows_in):
    """rows_in: list of flat dicts (options_summary.main)."""
    rows = []
    for i, r in enumerate(rows_in):
        rows.append({"seq": i, "symbol": r.get("symbol"), "horizon": r.get("horizon"),
                     "expiry": None if r.get("expiry") is None else str(r.get("expiry"))[:40],
                     "spot": db.num(r.get("spot")), "call_strike": db.num(r.get("call_strike")),
                     "put_strike": db.num(r.get("put_strike")), "row_json": _normalize(r)})
    return _save_batch(options_summaries, rows)


def load_options_summary():
    try:
        rows = _latest_rows(options_summaries, "options summary")
    except NoDataError:
        return []
    return [r.row_json for r in sorted(rows, key=lambda r: r.seq)]


# ---------------------------------------------------------------- iron condors
def save_iron_condors(out):
    """out: {symbol: condor dict or None} (iron_condor.main)."""
    rows = []
    for symbol, c in out.items():
        c = _normalize(c)
        d = c or {}
        rows.append({"symbol": symbol, "underlying": d.get("underlying"),
                     "expiry": None if d.get("expiry") is None else str(d.get("expiry"))[:40],
                     "net_credit": db.num(d.get("net_credit")), "max_profit": db.num(d.get("max_profit")),
                     "max_loss": db.num(d.get("max_loss")), "condor_json": c})
    return _save_batch(iron_condors, rows)


def load_iron_condors():
    try:
        rows = _latest_rows(iron_condors, "iron condors")
    except NoDataError:
        return {}
    return {r.symbol: r.condor_json for r in rows}


# ---------------------------------------------------------------- 0DTE chain
def save_today_chain(results):
    rows = [{"symbol": s, "snapshot_json": _normalize(v)} for s, v in results.items()]
    return _save_batch(option_chain_snapshots, rows)


def load_today_chain():
    return {r.symbol: r.snapshot_json for r in _latest_rows(option_chain_snapshots, "option chain snapshot")}


# ---------------------------------------------------------------- backtests
def save_backtest(summary, trades, equity_curve, decisions=None):
    summary_n = _normalize(summary)
    trades_n = _normalize(trades)
    curve_n = _normalize(equity_curve)
    run_id = summary_n["run_id"]
    with db.begin() as conn:
        conn.execute(backtest_runs.delete().where(backtest_runs.c.run_id == run_id))
        conn.execute(backtest_trades.delete().where(backtest_trades.c.run_id == run_id))
        conn.execute(backtest_equity_points.delete().where(backtest_equity_points.c.run_id == run_id))
        conn.execute(backtest_decisions.delete().where(backtest_decisions.c.run_id == run_id))
        conn.execute(backtest_runs.insert().values(
            run_id=run_id, from_date=str(summary_n.get("from_date")), to_date=str(summary_n.get("to_date")),
            total_trades=summary_n.get("total_trades"), win_rate_pct=db.num(summary_n.get("win_rate_pct")),
            total_return_pct=db.num(summary_n.get("total_return_pct")),
            final_equity=db.num(summary_n.get("final_equity")),
            max_drawdown_pct=db.num(summary_n.get("max_drawdown_pct")), summary_json=summary_n))
        if trades_n:
            conn.execute(backtest_trades.insert(), [{
                "run_id": run_id, "seq": i, "symbol": t.get("symbol"), "side": t.get("side"),
                "entry_time": None if t.get("entry_time") is None else str(t["entry_time"])[:40],
                "exit_time": None if t.get("exit_time") is None else str(t["exit_time"])[:40],
                "exit_reason": None if t.get("exit_reason") is None else str(t["exit_reason"])[:16],
                "pnl": db.num(t.get("pnl")), "trade_json": t,
            } for i, t in enumerate(trades_n)])
        if decisions:
            # Per-bar decision log of the run (strategy_core.decide wording).
            # In parts: an 800-day run has ~80,000 rows per strategy.
            for a in range(0, len(decisions), 5000):
                conn.execute(backtest_decisions.insert(), [{
                    "run_id": run_id, "seq": i, "ts": d["bar_time"], "bar_time": str(d["bar_time"])[:40],
                    "symbol": d["symbol"], "strategy": d["strategy"], "action": str(d["action"])[:32],
                    "side": d.get("side"), "price": db.num(d.get("price")), "reason": d["reason"],
                } for i, d in enumerate(decisions[a:a + 5000], a)])
        if curve_n:
            conn.execute(backtest_equity_points.insert(), [{
                "run_id": run_id, "seq": i, "point_time": None if p.get("time") is None else str(p["time"])[:40],
                "equity": db.num(p.get("equity")),
            } for i, p in enumerate(curve_n)])
        old = conn.execute(select(backtest_runs.c.run_id).order_by(backtest_runs.c.created_at.desc())
                           .offset(KEEP_BACKTEST_RUNS)).scalars().all()
        if old:
            conn.execute(backtest_trades.delete().where(backtest_trades.c.run_id.in_(old)))
            conn.execute(backtest_equity_points.delete().where(backtest_equity_points.c.run_id.in_(old)))
            conn.execute(backtest_decisions.delete().where(backtest_decisions.c.run_id.in_(old)))
            conn.execute(backtest_runs.delete().where(backtest_runs.c.run_id.in_(old)))
        # Long runs have big decision logs: only the newest ones keep theirs.
        total, full = 0, []
        for rid, summ in conn.execute(select(backtest_runs.c.run_id, backtest_runs.c.summary_json)
                                      .order_by(backtest_runs.c.created_at.desc())):
            total += int((summ or {}).get("decisions_logged") or 0)
            if total > KEEP_DECISION_ROWS and rid != run_id:
                full.append(rid)
        if full:
            conn.execute(backtest_decisions.delete().where(backtest_decisions.c.run_id.in_(full)))
    return run_id


def load_backtest(run_id):
    """Returns (summary, trades, equity_curve) as the old JSON files held them."""
    with db.begin() as conn:
        run = conn.execute(select(backtest_runs).where(backtest_runs.c.run_id == run_id)).first()
        if run is None:
            raise NoDataError(f"Backtest run {run_id} not found.")
        trades = conn.execute(select(backtest_trades.c.trade_json).where(backtest_trades.c.run_id == run_id)
                              .order_by(backtest_trades.c.seq)).scalars().all()
        points = conn.execute(select(backtest_equity_points.c.point_time, backtest_equity_points.c.equity)
                              .where(backtest_equity_points.c.run_id == run_id)
                              .order_by(backtest_equity_points.c.seq)).all()
    return run.summary_json, list(trades), [{"time": t, "equity": e} for t, e in points]
