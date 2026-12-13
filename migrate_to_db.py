"""
One-time import of the old file-based state into the database (DATABASE_URL).

Imports, if present:
  trading_data/trading_state.db       config, mode, positions, trades, decisions, daily P&L
  trading_data/scheduler_status.json  scheduler state
  trading_data/app_logs.jsonl         application log
  trading_data/credentials.enc        encrypted Delta credentials (copied as-is; the
                                      matching key must be given as CREDENTIALS_KEY)
  data/*.json                         latest live-report pipeline outputs
  data_backtest/<run_id>/*.json       backtest results

Each group is skipped if its target table already has data, so running it
twice doesn't duplicate anything. Old files are left in place (rename or
delete them yourself once you've checked the import).

    python migrate_to_db.py            # import
    python migrate_to_db.py --dry-run  # only report what would be imported
"""
import argparse
import json
import os
import sqlite3
from datetime import date

from sqlalchemy import func, select

import analysis_store
import db
from db import (
    app_logs, backtest_runs, broker_credentials, daily_pnl, decisions, market_tickers, positions,
    risk_config, scheduler_state, trade_plans, trades, trading_mode,
)

BASE = os.path.dirname(os.path.abspath(__file__))
TD = os.path.join(BASE, "trading_data")
DATA = os.path.join(BASE, "data")
DATA_BT = os.path.join(BASE, "data_backtest")


def _empty(table):
    with db.begin() as conn:
        return conn.execute(select(func.count()).select_from(table)).scalar_one() == 0


def _load_json(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def import_sqlite(dry):
    path = os.path.join(TD, "trading_state.db")
    if not os.path.exists(path):
        return "trading_state.db: not found"
    src = sqlite3.connect(path)
    src.row_factory = sqlite3.Row
    get = lambda q: [dict(r) for r in src.execute(q).fetchall()]
    cfg, mode = get("SELECT * FROM config"), get("SELECT * FROM mode")
    pos, trd = get("SELECT * FROM positions"), get("SELECT * FROM trades ORDER BY id")
    dec, pnl = get("SELECT * FROM decisions ORDER BY id"), get("SELECT * FROM daily_pnl")
    src.close()
    counts = f"config={len(cfg)} positions={len(pos)} trades={len(trd)} decisions={len(dec)} daily_pnl={len(pnl)}"
    if dry:
        return "trading_state.db: would import " + counts
    with db.begin() as conn:
        for r in cfg:  # config/mode: old values win over the freshly seeded defaults
            conn.execute(risk_config.delete().where(risk_config.c.config_key == r["key"]))
            conn.execute(risk_config.insert().values(config_key=r["key"], config_value=json.loads(r["value"])))
        if mode:
            conn.execute(trading_mode.update().where(trading_mode.c.id == 1).values(mode=mode[0]["mode"]))
        if not conn.execute(select(func.count()).select_from(positions)).scalar_one():
            for r in pos:
                conn.execute(positions.insert().values(
                    symbol=r["symbol"], side=r["side"], entry_price=r["entry_price"], stop_loss=r["stop_loss"],
                    take_profit=r["take_profit"], size=r["size"], opened_at=r["opened_at"],
                    order_ids=json.loads(r["order_ids"]) if r.get("order_ids") else None))
        if not conn.execute(select(func.count()).select_from(trades)).scalar_one():
            for r in trd:
                conn.execute(trades.insert().values(
                    symbol=r["symbol"], side=r["side"], entry_price=r["entry_price"], stop_loss=r["stop_loss"],
                    take_profit=r["take_profit"], size=r["size"], exit_price=r["exit_price"],
                    exit_reason=r["exit_reason"], pnl=r["pnl"], opened_at=r["opened_at"],
                    closed_at=r["closed_at"], is_paper=bool(r["is_paper"])))
        if not conn.execute(select(func.count()).select_from(decisions)).scalar_one():
            for r in dec:
                conn.execute(decisions.insert().values(
                    ts=r["ts"], symbol=r["symbol"], action=r["action"], reason=r["reason"],
                    details=json.loads(r["details"]) if r.get("details") else None))
        if not conn.execute(select(func.count()).select_from(daily_pnl)).scalar_one():
            for r in pnl:
                conn.execute(daily_pnl.insert().values(
                    trade_date=date.fromisoformat(r["trade_date"]), start_equity=r["start_equity"],
                    realized_pnl=r["realized_pnl"], breaker_tripped=bool(r["breaker_tripped"])))
    return "trading_state.db: imported " + counts


def import_scheduler(dry):
    path = os.path.join(TD, "scheduler_status.json")
    if not os.path.exists(path):
        return "scheduler_status.json: not found"
    if not _empty(scheduler_state):
        return "scheduler_status.json: skipped (table not empty)"
    d = _load_json(path)
    if dry:
        return f"scheduler_status.json: would import (running={d.get('running')})"
    import trading_scheduler
    trading_scheduler._save_status_file(d)
    return f"scheduler_status.json: imported (running={d.get('running')})"


def import_logs(dry):
    path = os.path.join(TD, "app_logs.jsonl")
    if not os.path.exists(path):
        return "app_logs.jsonl: not found"
    if not _empty(app_logs):
        return "app_logs.jsonl: skipped (table not empty)"
    rows = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            try:
                e = json.loads(line)
            except json.JSONDecodeError:
                continue
            rows.append({"ts": e.get("ts"), "level": (e.get("level") or "INFO")[:10],
                         "source": str(e.get("source") or "")[:50], "message": str(e.get("message") or ""),
                         "details": e.get("details")})
    if dry:
        return f"app_logs.jsonl: would import {len(rows)} entries"
    with db.begin() as conn:
        for i in range(0, len(rows), 500):
            conn.execute(app_logs.insert(), rows[i:i + 500])
    return f"app_logs.jsonl: imported {len(rows)} entries"


def import_credentials(dry):
    path = os.path.join(TD, "credentials.enc")
    if not os.path.exists(path):
        return "credentials.enc: not found"
    if not _empty(broker_credentials):
        return "credentials.enc: skipped (table not empty)"
    with open(path, "rb") as f:
        token = f.read()
    import credential_store as cs
    try:
        env = json.loads(cs._fernet().decrypt(token))["environment"]
    except Exception:
        return "credentials.enc: NOT imported - cannot decrypt with the current key (set CREDENTIALS_KEY to the old .keyfile contents)"
    if dry:
        return f"credentials.enc: would import ({env})"
    with db.begin() as conn:
        conn.execute(broker_credentials.insert().values(id=1, environment=env, ciphertext=token))
    return f"credentials.enc: imported ({env})"


def import_analysis(dry):
    out = []
    steps = [
        ("tickers.json", market_tickers, analysis_store.save_tickers),
        ("plans.json", trade_plans, analysis_store.save_plans),
        ("options_plan.json", db.options_plans, analysis_store.save_options_plan),
        ("options_summary.json", db.options_summaries, analysis_store.save_options_summary),
        ("iron_condors.json", db.iron_condors, analysis_store.save_iron_condors),
        ("today_chain.json", db.option_chain_snapshots, analysis_store.save_today_chain),
    ]
    for name, table, save in steps:
        path = os.path.join(DATA, name)
        if not os.path.exists(path):
            out.append(f"data/{name}: not found")
        elif not _empty(table):
            out.append(f"data/{name}: skipped (table not empty)")
        elif dry:
            out.append(f"data/{name}: would import")
        else:
            save(_load_json(path))
            out.append(f"data/{name}: imported")

    if os.path.isdir(DATA_BT) and _empty(backtest_runs):
        n = 0
        for run_id in sorted(os.listdir(DATA_BT)):
            d = os.path.join(DATA_BT, run_id)
            files = [os.path.join(d, f) for f in ("summary.json", "trades.json", "equity_curve.json")]
            if not all(os.path.exists(f) for f in files):
                continue
            if not dry:
                summary, trades_, curve = (_load_json(f) for f in files)
                summary.setdefault("run_id", run_id)
                analysis_store.save_backtest(summary, trades_, curve)
            n += 1
        out.append(f"data_backtest: {'would import' if dry else 'imported'} {n} runs")
    return "\n".join(out)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    print(f"Target database: {db.backend_name()}")
    db.get_engine()
    import risk_manager
    risk_manager.init_db()
    for step in (import_sqlite, import_scheduler, import_logs, import_credentials, import_analysis):
        print(step(a.dry_run))


if __name__ == "__main__":
    main()
