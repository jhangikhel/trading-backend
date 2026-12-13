"""
Risk Manager & Trade State Store
===================================
Centralizes every safety-critical decision for the live trading scheduler:
  - Position sizing (risk % of current equity / stop-loss distance)
  - Max concurrent open positions (hard cap across all 5 symbols)
  - Max daily loss circuit breaker (auto-disables new entries for the day
    once tripped; existing positions' stop-losses are untouched since they
    are already live on the exchange and protect the position independent
    of this process running)
  - Per-symbol "already in a position" tracking so the scheduler can never
    duplicate an entry on the same symbol
  - All state persisted to a local SQLite database so a process restart
    does not forget open positions / today's realized P&L / the decision
    log.

This module does NOT talk to Delta Exchange directly (see delta_broker.py)
and does NOT decide trading signals (see analyze.py / backtest.py's
confirmation logic, reused by trading_scheduler.py) - it is purely the
money-management and state layer sitting between the two.
"""
import os
import sqlite3
import json
from datetime import datetime, timezone, date

TRADING_DATA_DIR = os.path.join(os.path.dirname(__file__), "trading_data")
os.makedirs(TRADING_DATA_DIR, exist_ok=True)
DB_PATH = os.path.join(TRADING_DATA_DIR, "trading_state.db")

DEFAULT_CONFIG = {
    "risk_per_trade_pct": 2.0,       # % of current equity risked per trade (deliberately
                                      # more conservative than the 5% used in backtests,
                                      # since live capital preservation matters more than
                                      # matching the backtest's headline return)
    "max_concurrent_positions": 3,   # hard cap on simultaneously open positions
    "max_daily_loss_pct": 8.0,       # % of start-of-day equity; breaker trips past this
    "paper_starting_equity": 1000.0, # used only in paper mode (no real balance to query)
}


def _conn():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    conn = _conn()
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS config (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS mode (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        mode TEXT NOT NULL DEFAULT 'paper'
    );
    CREATE TABLE IF NOT EXISTS positions (
        symbol TEXT PRIMARY KEY,
        side TEXT NOT NULL,
        entry_price REAL NOT NULL,
        stop_loss REAL NOT NULL,
        take_profit REAL NOT NULL,
        size REAL NOT NULL,
        opened_at TEXT NOT NULL,
        order_ids TEXT
    );
    CREATE TABLE IF NOT EXISTS trades (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        symbol TEXT NOT NULL,
        side TEXT NOT NULL,
        entry_price REAL NOT NULL,
        stop_loss REAL NOT NULL,
        take_profit REAL NOT NULL,
        size REAL NOT NULL,
        exit_price REAL,
        exit_reason TEXT,
        pnl REAL,
        opened_at TEXT NOT NULL,
        closed_at TEXT,
        is_paper INTEGER NOT NULL
    );
    CREATE TABLE IF NOT EXISTS decisions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts TEXT NOT NULL,
        symbol TEXT NOT NULL,
        action TEXT NOT NULL,
        reason TEXT NOT NULL,
        details TEXT
    );
    CREATE TABLE IF NOT EXISTS daily_pnl (
        trade_date TEXT PRIMARY KEY,
        start_equity REAL NOT NULL,
        realized_pnl REAL NOT NULL DEFAULT 0,
        breaker_tripped INTEGER NOT NULL DEFAULT 0
    );
    """)
    conn.commit()
    row = conn.execute("SELECT 1 FROM mode WHERE id = 1").fetchone()
    if not row:
        conn.execute("INSERT INTO mode (id, mode) VALUES (1, 'paper')")
    for k, v in DEFAULT_CONFIG.items():
        row = conn.execute("SELECT 1 FROM config WHERE key = ?", (k,)).fetchone()
        if not row:
            conn.execute("INSERT INTO config (key, value) VALUES (?, ?)", (k, json.dumps(v)))
    conn.commit()
    conn.close()


init_db()


# ---------------- Config ----------------
def get_config():
    conn = _conn()
    rows = conn.execute("SELECT key, value FROM config").fetchall()
    conn.close()
    return {r["key"]: json.loads(r["value"]) for r in rows}


def set_config(updates):
    conn = _conn()
    for k, v in updates.items():
        if k not in DEFAULT_CONFIG:
            raise ValueError(f"Unknown config key: {k}")
        conn.execute("INSERT INTO config (key, value) VALUES (?, ?) "
                     "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                     (k, json.dumps(v)))
    conn.commit()
    conn.close()
    return get_config()


# ---------------- Mode (paper / live) ----------------
def get_mode():
    conn = _conn()
    row = conn.execute("SELECT mode FROM mode WHERE id = 1").fetchone()
    conn.close()
    return row["mode"]


def set_mode(mode):
    if mode not in ("paper", "live"):
        raise ValueError("mode must be 'paper' or 'live'")
    conn = _conn()
    conn.execute("UPDATE mode SET mode = ? WHERE id = 1", (mode,))
    conn.commit()
    conn.close()


# ---------------- Daily P&L / circuit breaker ----------------
def _today():
    return str(datetime.now(timezone.utc).date())


def ensure_today_row(start_equity):
    conn = _conn()
    today = _today()
    row = conn.execute("SELECT * FROM daily_pnl WHERE trade_date = ?", (today,)).fetchone()
    if not row:
        conn.execute("INSERT INTO daily_pnl (trade_date, start_equity, realized_pnl, breaker_tripped) "
                     "VALUES (?, ?, 0, 0)", (today, start_equity))
        conn.commit()
    conn.close()


def record_realized_pnl(pnl):
    conn = _conn()
    today = _today()
    conn.execute("UPDATE daily_pnl SET realized_pnl = realized_pnl + ? WHERE trade_date = ?", (pnl, today))
    conn.commit()
    conn.close()


def is_daily_breaker_tripped():
    cfg = get_config()
    conn = _conn()
    today = _today()
    row = conn.execute("SELECT * FROM daily_pnl WHERE trade_date = ?", (today,)).fetchone()
    conn.close()
    if not row:
        return False, None
    loss_pct = -row["realized_pnl"] / row["start_equity"] * 100 if row["start_equity"] else 0
    tripped = loss_pct >= cfg["max_daily_loss_pct"]
    return tripped, {
        "start_equity": row["start_equity"],
        "realized_pnl": row["realized_pnl"],
        "loss_pct": round(loss_pct, 2),
        "limit_pct": cfg["max_daily_loss_pct"],
    }


# ---------------- Positions ----------------
def get_open_position(symbol):
    conn = _conn()
    row = conn.execute("SELECT * FROM positions WHERE symbol = ?", (symbol,)).fetchone()
    conn.close()
    return dict(row) if row else None


def get_all_open_positions():
    conn = _conn()
    rows = conn.execute("SELECT * FROM positions").fetchall()
    conn.close()
    return [dict(r) for r in rows]


def open_position(symbol, side, entry_price, stop_loss, take_profit, size, order_ids=None):
    conn = _conn()
    conn.execute(
        "INSERT INTO positions (symbol, side, entry_price, stop_loss, take_profit, size, opened_at, order_ids) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (symbol, side, entry_price, stop_loss, take_profit, size,
         datetime.now(timezone.utc).isoformat(), json.dumps(order_ids or {}))
    )
    conn.commit()
    conn.close()


def close_position(symbol, exit_price, exit_reason, is_paper):
    pos = get_open_position(symbol)
    if not pos:
        return None
    direction = 1 if pos["side"] == "buy" else -1
    pnl = pos["size"] * (exit_price - pos["entry_price"]) * direction

    conn = _conn()
    conn.execute(
        "INSERT INTO trades (symbol, side, entry_price, stop_loss, take_profit, size, exit_price, "
        "exit_reason, pnl, opened_at, closed_at, is_paper) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (symbol, pos["side"], pos["entry_price"], pos["stop_loss"], pos["take_profit"], pos["size"],
         exit_price, exit_reason, pnl, pos["opened_at"], datetime.now(timezone.utc).isoformat(),
         1 if is_paper else 0)
    )
    conn.execute("DELETE FROM positions WHERE symbol = ?", (symbol,))
    conn.commit()
    conn.close()

    record_realized_pnl(pnl)
    return pnl


def count_open_positions():
    return len(get_all_open_positions())


# ---------------- Decision log ----------------
def log_decision(symbol, action, reason, details=None):
    conn = _conn()
    conn.execute(
        "INSERT INTO decisions (ts, symbol, action, reason, details) VALUES (?, ?, ?, ?, ?)",
        (datetime.now(timezone.utc).isoformat(), symbol, action, reason,
         json.dumps(details) if details else None)
    )
    conn.commit()
    conn.close()


def get_recent_decisions(limit=50):
    conn = _conn()
    rows = conn.execute("SELECT * FROM decisions ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    conn.close()
    out = []
    for r in rows:
        d = dict(r)
        d["details"] = json.loads(d["details"]) if d["details"] else None
        out.append(d)
    return out


def get_recent_trades(limit=50):
    conn = _conn()
    rows = conn.execute("SELECT * FROM trades ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


# ---------------- Position sizing ----------------
def compute_position_size(equity, risk_pct, entry_price, stop_loss_price):
    """Standard fixed-fractional position sizing: risk_amount = equity *
    risk_pct / 100; size (in underlying units) = risk_amount / stop_distance.
    Returns (size, risk_amount) - callers must still round `size` to the
    instrument's valid lot/contract-size increment before placing a real
    order (left to the caller since that varies per product)."""
    stop_distance = abs(entry_price - stop_loss_price)
    if stop_distance <= 0:
        raise ValueError("stop_loss_price must differ from entry_price")
    risk_amount = equity * (risk_pct / 100.0)
    size = risk_amount / stop_distance
    return size, risk_amount


def can_open_new_position(symbol):
    """Returns (allowed: bool, reason: str). Centralizes every hard safety
    gate that must pass before the scheduler is allowed to open a new
    position - called unconditionally before every single entry attempt."""
    if get_open_position(symbol):
        return False, f"Already have an open position on {symbol}."

    cfg = get_config()
    if count_open_positions() >= cfg["max_concurrent_positions"]:
        return False, (f"Max concurrent positions reached "
                        f"({cfg['max_concurrent_positions']}).")

    tripped, info = is_daily_breaker_tripped()
    if tripped:
        return False, f"Daily loss circuit breaker tripped: {info}"

    return True, "OK"
