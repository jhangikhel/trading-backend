"""
Database layer (MySQL in production, SQLite for local development)
===================================================================
Single source of truth for the schema of every persisted table:

  auth        users
  trading     risk_config, trading_mode, positions, trades, decisions,
              daily_pnl, scheduler_state, broker_credentials, price_triggers
  options     option_positions, option_fills, option_triggers, option_exit_plans, option_condors,
              option_condor_events, price_triggers
  logging     app_logs
  analysis    market_tickers, trade_plans, options_plans, options_summaries,
              iron_condors, option_chain_snapshots
  backtests   backtest_runs, backtest_trades, backtest_equity_points
  journal     journal_entries, journal_trade_notes, journal_reviews

Settings are read from the environment, with a local .env file as fallback
(template: .env.example). Connection: DATABASE_URL, e.g.
    mysql+pymysql://trading_app:<password>@<host>:3306/trading?charset=utf8mb4
If DATABASE_URL is unset, a local SQLite file (trading_data/local_dev.db) is
used so `uvicorn api:app --reload` and the CLI scripts work with zero setup.

Tables are created on first use (CREATE TABLE IF NOT EXISTS semantics via
metadata.create_all). The equivalent MySQL DDL is checked in as
db/schema.sql - regenerate it with:  python db.py schema > db/schema.sql

Column conventions:
  - Timestamps are stored as UTC (DATETIME(6) in MySQL) and returned as
    timezone-aware datetimes; API layers convert them to ISO-8601 strings.
  - Nested analysis structures are kept verbatim in *_json LONGTEXT columns
    (serialized exactly like the JSON files they replace, NaN included),
    next to typed columns for the fields worth querying/filtering on.
"""
import json
import math
import os
import sys
import threading
from datetime import datetime, timezone

from sqlalchemy import (
    BigInteger, Boolean, CheckConstraint, Column, Date, DateTime, Float, ForeignKey, Index, Integer,
    LargeBinary, MetaData, SmallInteger, String, Table, Text, create_engine, event, inspect,
)
from sqlalchemy.dialects import mysql
from sqlalchemy.schema import CreateColumn, CreateIndex, CreateTable
from sqlalchemy.types import TypeDecorator
from dotenv import load_dotenv

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
TRADING_DATA_DIR = os.path.join(BASE_DIR, "trading_data")

# Settings come from the environment; a .env file next to this one (see
# .env.example) fills in anything not already set. db is imported before any
# other module reads its settings, so this covers the whole app and the CLIs.
# Real environment / systemd (/etc/trading-api.env) values always win.
load_dotenv(os.path.join(BASE_DIR, ".env"), override=False)


# ---------------------------------------------------------------- types
class UtcDateTime(TypeDecorator):
    """Stores naive UTC, returns aware UTC datetimes."""
    impl = DateTime
    cache_ok = True

    def load_dialect_impl(self, dialect):
        if dialect.name == "mysql":
            return dialect.type_descriptor(mysql.DATETIME(fsp=6))
        return dialect.type_descriptor(DateTime())

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        if isinstance(value, str):
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if value.tzinfo is not None:
            value = value.astimezone(timezone.utc).replace(tzinfo=None)
        return value

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        return value.replace(tzinfo=timezone.utc)


def dumps(value):
    """Same serialization the old JSON files used (default=str keeps numpy /
    pandas / datetime values readable; NaN is allowed)."""
    return json.dumps(value, default=str)


class JSONText(TypeDecorator):
    """JSON document stored as text (LONGTEXT in MySQL).

    Deliberately not MySQL's native JSON type: the analysis payloads can
    contain NaN/Infinity, which MySQL JSON rejects but Python's json
    round-trips - this keeps the data byte-for-byte what the scripts used
    to write to disk."""
    impl = Text
    cache_ok = True

    def load_dialect_impl(self, dialect):
        if dialect.name == "mysql":
            return dialect.type_descriptor(mysql.LONGTEXT())
        return dialect.type_descriptor(Text())

    def process_bind_param(self, value, dialect):
        return None if value is None else dumps(value)

    def process_result_value(self, value, dialect):
        return None if value is None else json.loads(value)


# BIGINT ids in MySQL; SQLite only auto-increments INTEGER PRIMARY KEY.
Id = BigInteger().with_variant(Integer(), "sqlite")
Money = Float(precision=53)  # DOUBLE


def num(value):
    """Float for a typed numeric column, or None (MySQL DOUBLE has no NaN)."""
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def now_utc():
    return datetime.now(timezone.utc)


def iso(value):
    return value.isoformat() if value is not None else None


metadata = MetaData()

# ---------------------------------------------------------------- auth
users = Table(
    "users", metadata,
    Column("id", Id, primary_key=True, autoincrement=True),
    Column("username", String(64), nullable=False, unique=True),
    Column("password_hash", String(255), nullable=False),
    Column("role", String(20), nullable=False, server_default="viewer"),
    Column("is_active", Boolean, nullable=False, server_default="1"),
    # Bumped on password change / forced logout: every JWT carries the
    # version it was issued with, older tokens stop being accepted.
    Column("token_version", Integer, nullable=False, server_default="0"),
    Column("failed_login_count", Integer, nullable=False, server_default="0"),
    Column("locked_until", UtcDateTime, nullable=True),
    Column("last_login_at", UtcDateTime, nullable=True),
    Column("created_at", UtcDateTime, nullable=False, default=now_utc),
    Column("updated_at", UtcDateTime, nullable=False, default=now_utc, onupdate=now_utc),
    CheckConstraint("role IN ('admin', 'viewer')", name="ck_users_role"),
)

# ---------------------------------------------------------------- trading state
risk_config = Table(
    "risk_config", metadata,
    Column("config_key", String(64), primary_key=True),
    Column("config_value", JSONText, nullable=False),
    Column("updated_at", UtcDateTime, nullable=False, default=now_utc, onupdate=now_utc),
)

trading_mode = Table(
    "trading_mode", metadata,
    Column("id", SmallInteger, primary_key=True, autoincrement=False),
    Column("mode", String(10), nullable=False, server_default="paper"),
    Column("updated_at", UtcDateTime, nullable=False, default=now_utc, onupdate=now_utc),
    CheckConstraint("id = 1", name="ck_trading_mode_singleton"),
    CheckConstraint("mode IN ('paper', 'live')", name="ck_trading_mode_mode"),
)

positions = Table(
    "positions", metadata,
    Column("symbol", String(20), primary_key=True),
    Column("side", String(4), nullable=False),
    Column("entry_price", Money, nullable=False),
    Column("stop_loss", Money, nullable=False),
    Column("take_profit", Money, nullable=False),
    Column("size", Money, nullable=False),
    Column("opened_at", UtcDateTime, nullable=False),
    Column("order_ids", JSONText, nullable=True),
    # Three-target exits (trade_rules.py): take_profit is T1. size is what is
    # still open; stop_loss is the CURRENT (trailing) stop.
    Column("take_profit_2", Money, nullable=True),
    Column("take_profit_3", Money, nullable=True),
    Column("initial_size", Money, nullable=True),
    Column("initial_stop_loss", Money, nullable=True),
    Column("targets_hit", Integer, nullable=True),
    Column("strategy", String(20), nullable=True),   # price_action / smc / price_trigger
    # Leverage the position was opened with (risk config at entry; live entries
    # set it on Delta first). Capital invested = entry value / leverage.
    Column("leverage", Money, nullable=True),
    # Profit lock (strategy option, e.g. Price Action): stop to entry + lock_r x
    # initial risk once the trade has been lock_trigger_r in profit (before T1).
    Column("lock_trigger_r", Money, nullable=True),
    Column("lock_r", Money, nullable=True),
    # Live positions: the margin Delta Exchange blocks for it, read every minute (delta_margin.py).
    Column("margin_usd", Money, nullable=True),
    Column("margin_at", UtcDateTime, nullable=True),
    # Exchange fee of the entry for the size still open (USD; each closing part takes its share):
    # live = the commission Delta charged on the entry order (GST included), paper = Delta's taker
    # rate for the symbol plus 18% GST x the entry value (delta_costs.py). fee_src "delta" / "estimate". Null before 2026-12-24
    # (then estimated at the close from the symbol's rate).
    Column("entry_fee", Money, nullable=True),
    Column("fee_src", String(8), nullable=True),
    # Funding is booked up to here (null = opened_at): each closing part books what was paid or
    # received since, live from Delta's wallet, paper from Delta's funding rate (delta_costs.py).
    Column("funding_since", UtcDateTime, nullable=True),
    # Trailing stop-loss (trail_rules.py, optional per strategy, taken at entry): after T1 the stop also follows the
    # price at trail_atr x ATR(14) of the trail_tf candles, moved at each candle close. Null = off.
    # trail_at: the close time of the last candle applied (first set when T1 is hit); trail_stop: the last stop the
    # trail set (the stop hit is TRAIL_STOP while stop_loss still equals it).
    Column("trail_atr", Money, nullable=True),
    Column("trail_tf", String(4), nullable=True),
    Column("trail_at", UtcDateTime, nullable=True),
    Column("trail_stop", Money, nullable=True),
)

trades = Table(
    "trades", metadata,
    Column("id", Id, primary_key=True, autoincrement=True),
    Column("symbol", String(20), nullable=False, index=True),
    Column("side", String(4), nullable=False),
    Column("entry_price", Money, nullable=False),
    Column("stop_loss", Money, nullable=False),
    Column("take_profit", Money, nullable=False),
    Column("size", Money, nullable=False),
    Column("exit_price", Money, nullable=True),
    Column("exit_reason", String(32), nullable=True),
    Column("pnl", Money, nullable=True),
    Column("opened_at", UtcDateTime, nullable=False),
    Column("closed_at", UtcDateTime, nullable=True, index=True),
    Column("is_paper", Boolean, nullable=False),
    Column("strategy", String(20), nullable=True),
    # Exchange fees of this exit: its share of the entry fee + the exit fee (see fee_src);
    # pnl is AFTER these fees. Null on older rows.
    Column("fees", Money, nullable=True),
    # Capital used: the position's margin when this part closed (live: Delta's last read; paper: entry
    # value / leverage, Delta's isolated margin). Null on rows booked before 2026-12-23.
    Column("margin_usd", Money, nullable=True),
    Column("margin_src", String(8), nullable=True),
    # Funding paid (-) or received (+) by the position since the last part closed, USD; pnl
    # includes it. Live: Delta's funding wallet entries; paper: Delta's funding rate x the position
    # value at each funding time. Null on rows booked before 2026-12-24, or if it couldn't be read.
    Column("funding_usd", Money, nullable=True),
    # fees: "delta" = the commissions Delta charged (entry + exit orders), "estimate" = Delta's fee
    # rates for the symbol plus 18% GST x the value. Null on rows booked before 2026-12-24.
    Column("fee_src", String(8), nullable=True),
    # paper equity = start + SUM(pnl) WHERE is_paper (index-only scan)
    Index("ix_trades_paper_pnl", "is_paper", "pnl"),
)

decisions = Table(
    "decisions", metadata,
    Column("id", Id, primary_key=True, autoincrement=True),
    Column("ts", UtcDateTime, nullable=False, index=True),
    Column("symbol", String(20), nullable=False, index=True),
    Column("action", String(32), nullable=False),
    Column("reason", Text, nullable=False),
    Column("details", JSONText, nullable=True),
    # Which strategy decided (price_action / smc; NULL for system rows) and the
    # closed 1H bar it decided on (bar OPEN time, UTC, as str(bar["datetime"]))
    # - the key that matches a live decision to the backtest's (symbol,
    # strategy, bar_time).
    Column("strategy", String(32), nullable=True),
    Column("bar_time", String(40), nullable=True),
    Index("ix_decisions_symbol_bar", "symbol", "bar_time"),
)

daily_pnl = Table(
    "daily_pnl", metadata,
    Column("trade_date", Date, primary_key=True),
    Column("start_equity", Money, nullable=False),
    Column("realized_pnl", Money, nullable=False, server_default="0"),
    Column("breaker_tripped", Boolean, nullable=False, server_default="0"),
    # The live account balance at the start of the day (the first read of the
    # day, less the live P&L booked before it) - the live daily loss limit.
    Column("live_start_equity", Money, nullable=True),
)

scheduler_state = Table(
    "scheduler_state", metadata,
    Column("id", SmallInteger, primary_key=True, autoincrement=False),
    Column("running", Boolean, nullable=False, server_default="0"),
    Column("interval_minutes", Integer, nullable=True),
    Column("next_run", String(64), nullable=True),
    Column("last_run", JSONText, nullable=True),
    Column("symbols", JSONText, nullable=True),
    Column("updated_at", UtcDateTime, nullable=False, default=now_utc, onupdate=now_utc),
    CheckConstraint("id = 1", name="ck_scheduler_state_singleton"),
)

broker_credentials = Table(
    "broker_credentials", metadata,
    Column("id", SmallInteger, primary_key=True, autoincrement=False),
    Column("environment", String(16), nullable=False),
    # Fernet token of {"api_key","api_secret","environment"}; the key lives
    # outside the database (CREDENTIALS_KEY env var on the server).
    Column("ciphertext", LargeBinary, nullable=False),
    Column("updated_at", UtcDateTime, nullable=False, default=now_utc, onupdate=now_utc),
    CheckConstraint("id = 1", name="ck_broker_credentials_singleton"),
    CheckConstraint("environment IN ('testnet', 'production')", name="ck_broker_credentials_env"),
)

# "When SYMBOL goes above/below PRICE, buy/sell" rules (price_triggers.py).
price_triggers = Table(
    "price_triggers", metadata,
    Column("id", Id, primary_key=True, autoincrement=True),
    Column("symbol", String(20), nullable=False),
    Column("direction", String(5), nullable=False),  # API field "condition" (a MySQL reserved word)
    Column("trigger_price", Money, nullable=False),
    Column("side", String(4), nullable=False),
    Column("stop_loss", Money, nullable=False),
    Column("take_profit", Money, nullable=False),
    Column("take_profit_2", Money, nullable=True),
    Column("take_profit_3", Money, nullable=True),
    Column("mode", String(10), nullable=False),  # paper/live at creation; only fires in that mode
    Column("note", String(200), nullable=True),
    Column("status", String(12), nullable=False, server_default="active", index=True),
    Column("created_at", UtcDateTime, nullable=False, default=now_utc),
    Column("created_by", String(64), nullable=True),
    Column("price_at_creation", Money, nullable=True),
    Column("triggered_at", UtcDateTime, nullable=True),
    Column("fired_price", Money, nullable=True),
    Column("result", Text, nullable=True),
    # Who made it: NULL / "price_trigger" (Price Triggers page) or "zones"
    # (one-click trade from the Zones chart). Tags the position and its trades.
    Column("source", String(20), nullable=True),
    CheckConstraint("direction IN ('above', 'below')", name="ck_price_triggers_direction"),
    CheckConstraint("side IN ('buy', 'sell')", name="ck_price_triggers_side"),
    CheckConstraint("status IN ('active', 'executing', 'triggered', 'failed', 'cancelled')",
                    name="ck_price_triggers_status"),
)

# ---------------------------------------------------------------- options
# One row per held option contract (symbol) per mode; buying/selling the same
# option nets into it (options_trading.py). Prices are per 1 unit of the
# underlying coin, as Delta quotes them; one contract = contract_value coins.
option_positions = Table(
    "option_positions", metadata,
    Column("id", Id, primary_key=True, autoincrement=True),
    Column("mode", String(10), nullable=False),
    Column("status", String(10), nullable=False, server_default="open"),  # open / closed / expired
    Column("product_id", Integer, nullable=True),
    Column("product_symbol", String(40), nullable=False),
    Column("underlying", String(10), nullable=False),
    Column("option_type", String(4), nullable=False),   # call / put
    Column("strike", Money, nullable=False),
    Column("expiry", UtcDateTime, nullable=False),
    Column("side", String(5), nullable=False),          # long / short
    Column("contracts", Integer, nullable=False),       # currently open
    Column("contract_value", Money, nullable=False),
    Column("entry_price", Money, nullable=False),       # average, per coin
    Column("realized_pnl", Money, nullable=False, server_default="0"),
    Column("fees", Money, nullable=False, server_default="0"),
    Column("exit_price", Money, nullable=True),          # last closing/settlement price
    Column("opened_at", UtcDateTime, nullable=False),
    Column("closed_at", UtcDateTime, nullable=True),
    Column("source", String(20), nullable=False, server_default="manual"),  # manual / option_trigger
    Column("note", String(200), nullable=True),
    # Capital used (delta_margin.py): live = Delta's margin for the position, read every minute while open;
    # paper = estimated from Delta's rates at each fill. Kept after the position closes.
    Column("margin_usd", Money, nullable=True),
    Column("margin_src", String(8), nullable=True),           # delta / estimate
    Column("margin_at", UtcDateTime, nullable=True),
    CheckConstraint("option_type IN ('call', 'put')", name="ck_option_positions_type"),
    CheckConstraint("side IN ('long', 'short')", name="ck_option_positions_side"),
    CheckConstraint("status IN ('open', 'closed', 'expired')", name="ck_option_positions_status"),
    Index("ix_option_positions_status_mode", "status", "mode", "product_symbol"),
)

# Every fill (open, add, reduce, close, expiry settlement) - the audit trail.
option_fills = Table(
    "option_fills", metadata,
    Column("id", Id, primary_key=True, autoincrement=True),
    Column("position_id", Id, ForeignKey("option_positions.id", ondelete="CASCADE"), nullable=False),
    Column("ts", UtcDateTime, nullable=False),
    Column("action", String(8), nullable=False),        # buy / sell / settle
    Column("contracts", Integer, nullable=False),
    Column("price", Money, nullable=False),
    Column("realized_pnl", Money, nullable=False, server_default="0"),
    Column("fee", Money, nullable=False, server_default="0"),
    Column("mode", String(10), nullable=False),
    Column("order_json", JSONText, nullable=True),      # exchange order response (live)
    Index("ix_option_fills_position", "position_id", "id"),
)

# "When <underlying perp> goes above/below X, buy/sell <option>".
option_triggers = Table(
    "option_triggers", metadata,
    Column("id", Id, primary_key=True, autoincrement=True),
    Column("underlying", String(10), nullable=False),     # BTC / ETH / XAUT
    Column("watch_symbol", String(20), nullable=False),   # perp whose mark price is watched
    Column("direction", String(5), nullable=False),       # above / below
    Column("trigger_price", Money, nullable=False),
    Column("product_symbol", String(40), nullable=False),
    Column("option_type", String(4), nullable=False),
    Column("strike", Money, nullable=False),
    Column("expiry", UtcDateTime, nullable=False),
    Column("side", String(4), nullable=False),            # buy / sell
    Column("contracts", Integer, nullable=False),
    Column("max_slippage_pct", Money, nullable=False),    # limit price = ask*(1+x) / bid*(1-x)
    Column("mode", String(10), nullable=False),
    Column("note", String(200), nullable=True),
    Column("status", String(12), nullable=False, server_default="active"),
    Column("created_at", UtcDateTime, nullable=False, default=now_utc),
    Column("created_by", String(64), nullable=True),
    Column("price_at_creation", Money, nullable=True),
    Column("triggered_at", UtcDateTime, nullable=True),
    Column("fired_price", Money, nullable=True),
    Column("position_id", Id, nullable=True),
    Column("result", Text, nullable=True),
    CheckConstraint("direction IN ('above', 'below')", name="ck_option_triggers_direction"),
    CheckConstraint("side IN ('buy', 'sell')", name="ck_option_triggers_side"),
    CheckConstraint("status IN ('active', 'executing', 'triggered', 'failed', 'cancelled', 'expired')",
                    name="ck_option_triggers_status"),
    Index("ix_option_triggers_status", "status", "id"),
)

# Iron condors opened as one trade (condor_trade_api -> condor_manager.register):
# the 4 legs are ordinary option_positions rows, linked here so the condor can be
# managed as a whole. legs = {long_put|short_put|short_call|long_call:
# {symbol, strike, position_id}}; credit_per_coin = net credit of the open
# structure (updated by rolls); adjustments are suggested in option_condor_events.
option_condors = Table(
    "option_condors", metadata,
    Column("id", Id, primary_key=True, autoincrement=True),
    Column("mode", String(10), nullable=False),
    Column("underlying", String(10), nullable=False),        # BTC / ETH / XAUT
    Column("watch_symbol", String(20), nullable=False),      # perp watched for the price
    Column("expiry", UtcDateTime, nullable=False),
    Column("lots", Integer, nullable=False),
    Column("contract_value", Money, nullable=False),
    Column("legs", JSONText, nullable=False),
    Column("position_ids", JSONText, nullable=False),        # every leg position ever (incl. rolled ones)
    Column("credit_per_coin", Money, nullable=False),        # current structure's net credit
    Column("credit_usd_total", Money, nullable=False),       # all credit collected (opening + rolls), USD
    Column("spot_at_open", Money, nullable=False),
    Column("rolled", JSONText, nullable=True),               # {"put": n, "call": n}
    Column("status", String(10), nullable=False, server_default="open"),   # open / closed
    Column("note", Text, nullable=True),
    Column("created_at", UtcDateTime, nullable=False, default=now_utc),
    Column("closed_at", UtcDateTime, nullable=True),
    Index("ix_option_condors_status", "status", "id"),
)

option_condor_events = Table(
    "option_condor_events", metadata,
    Column("id", Id, primary_key=True, autoincrement=True),
    Column("condor_id", Id, nullable=False),
    Column("ts", UtcDateTime, nullable=False, default=now_utc),
    Column("action", String(20), nullable=False),            # take_profit / stop_loss / time_exit / close_tested / roll_untested
    Column("side", String(4), nullable=True),                # put / call (tested or rolled side)
    Column("status", String(10), nullable=False, server_default="pending"),  # pending / applied / dismissed / expired / failed
    Column("reason", Text, nullable=False),
    Column("plan", JSONText, nullable=True),                 # legs to close / open, P&L effect
    Column("result", Text, nullable=True),
    Column("decided_at", UtcDateTime, nullable=True),
    Column("decided_by", String(64), nullable=True),
    Index("ix_option_condor_events_condor", "condor_id", "status"),
)

# Automatic exits for a LONG option bought by an option trigger, managed on the
# UNDERLYING's price like the futures rules: 65% of the contracts at T1, 25% at
# T2, the rest at T3; the stop moves to the entry after T1 and to T1 after T2.
# Created with the trigger (status pending), linked to the position when it
# fires (active), done when the position is closed / expired.
option_exit_plans = Table(
    "option_exit_plans", metadata,
    Column("id", Id, primary_key=True, autoincrement=True),
    Column("trigger_id", Id, nullable=True, unique=True),
    Column("position_id", Id, nullable=True),
    Column("mode", String(10), nullable=False),
    Column("underlying", String(10), nullable=False),
    Column("watch_symbol", String(20), nullable=False),
    Column("direction", String(4), nullable=False),         # buy (call: up) / sell (put: down)
    Column("entry_level", Money, nullable=False),           # underlying price at fill (trigger level until then)
    Column("stop_loss", Money, nullable=False),
    Column("t1", Money, nullable=False),
    Column("t2", Money, nullable=False),
    Column("t3", Money, nullable=False),
    Column("current_stop", Money, nullable=False),
    Column("targets_hit", Integer, nullable=False, server_default="0"),
    Column("initial_contracts", Integer, nullable=True),
    Column("status", String(10), nullable=False, server_default="pending"),
    Column("note", Text, nullable=True),                    # last exit / error, for the UI
    Column("created_at", UtcDateTime, nullable=False, default=now_utc),
    Column("updated_at", UtcDateTime, nullable=False, default=now_utc, onupdate=now_utc),
    CheckConstraint("direction IN ('buy', 'sell')", name="ck_option_exit_plans_direction"),
    CheckConstraint("status IN ('pending', 'active', 'done', 'cancelled')", name="ck_option_exit_plans_status"),
    Index("ix_option_exit_plans_status", "status", "id"),
    Index("ix_option_exit_plans_position", "position_id"),
)

# ---------------------------------------------------------------- logging
app_logs = Table(
    "app_logs", metadata,
    Column("id", Id, primary_key=True, autoincrement=True),
    Column("ts", UtcDateTime, nullable=False),
    Column("level", String(10), nullable=False),
    Column("source", String(50), nullable=False),
    Column("message", Text, nullable=False),
    Column("details", JSONText, nullable=True),
    # Logs page: WHERE level=? / source=? ORDER BY id DESC LIMIT n
    Index("ix_app_logs_level_id", "level", "id"),
    Index("ix_app_logs_source_id", "source", "id"),
    Index("ix_app_logs_ts", "ts"),
)

# ---------------------------------------------------------------- analysis
# Each pipeline step saves one "batch" (all symbols at once, same batch_id);
# the next step reads the newest batch. Old batches are pruned on save.
def _batch_columns(table_name):
    return [
        Column("id", Id, primary_key=True, autoincrement=True),
        Column("batch_id", String(32), nullable=False),
        Column("created_at", UtcDateTime, nullable=False, default=now_utc),
        # newest batch: WHERE batch_id=? ORDER BY id; pruning: GROUP BY batch_id
        Index(f"ix_{table_name}_batch_id_id", "batch_id", "id"),
    ]


market_tickers = Table(
    "market_tickers", metadata, *_batch_columns("market_tickers"),
    Column("symbol", String(20), nullable=False),
    Column("mark_price", Money, nullable=True),
    Column("ticker_json", JSONText, nullable=True),
)

trade_plans = Table(
    "trade_plans", metadata, *_batch_columns("trade_plans"),
    Column("symbol", String(20), nullable=False, index=True),
    Column("bias", String(32), nullable=True),
    Column("confluence", String(64), nullable=True),
    Column("current_price", Money, nullable=True),
    Column("buy_entry", Money, nullable=True), Column("buy_sl", Money, nullable=True),
    Column("buy_t1", Money, nullable=True), Column("buy_t2", Money, nullable=True),
    Column("sell_entry", Money, nullable=True), Column("sell_sl", Money, nullable=True),
    Column("sell_t1", Money, nullable=True), Column("sell_t2", Money, nullable=True),
    Column("h4_json", JSONText, nullable=True),
    Column("h1_json", JSONText, nullable=True),
    Column("m15_json", JSONText, nullable=True),
    Column("plan_json", JSONText, nullable=True),
)

options_plans = Table(
    "options_plans", metadata, *_batch_columns("options_plans"),
    Column("symbol", String(20), nullable=False),
    Column("spot", Money, nullable=True),
    Column("bias", String(32), nullable=True),
    Column("chain_json", JSONText, nullable=True),
)

options_summaries = Table(
    "options_summaries", metadata, *_batch_columns("options_summaries"),
    Column("seq", Integer, nullable=False),
    Column("symbol", String(20), nullable=False),
    Column("horizon", String(10), nullable=True),
    Column("expiry", String(40), nullable=True),
    Column("spot", Money, nullable=True),
    Column("call_strike", Money, nullable=True),
    Column("put_strike", Money, nullable=True),
    Column("row_json", JSONText, nullable=False),
)

iron_condors = Table(
    "iron_condors", metadata, *_batch_columns("iron_condors"),
    Column("symbol", String(20), nullable=False),
    Column("underlying", String(20), nullable=True),
    Column("expiry", String(40), nullable=True),
    Column("net_credit", Money, nullable=True),
    Column("max_profit", Money, nullable=True),
    Column("max_loss", Money, nullable=True),
    Column("condor_json", JSONText, nullable=True),
)

option_chain_snapshots = Table(
    "option_chain_snapshots", metadata, *_batch_columns("option_chain_snapshots"),
    Column("symbol", String(20), nullable=False),
    Column("snapshot_json", JSONText, nullable=True),
)

# ---------------------------------------------------------------- backtests
backtest_runs = Table(
    "backtest_runs", metadata,
    Column("run_id", String(80), primary_key=True),
    Column("from_date", String(10), nullable=False),
    Column("to_date", String(10), nullable=False),
    Column("total_trades", Integer, nullable=True),
    Column("win_rate_pct", Money, nullable=True),
    Column("total_return_pct", Money, nullable=True),
    Column("final_equity", Money, nullable=True),
    Column("max_drawdown_pct", Money, nullable=True),
    Column("summary_json", JSONText, nullable=False),
    Column("created_at", UtcDateTime, nullable=False, default=now_utc, index=True),
)

backtest_trades = Table(
    "backtest_trades", metadata,
    Column("id", Id, primary_key=True, autoincrement=True),
    Column("run_id", String(80), ForeignKey("backtest_runs.run_id", ondelete="CASCADE"), nullable=False),
    Column("seq", Integer, nullable=False),
    Column("symbol", String(20), nullable=True),
    Column("side", String(8), nullable=True),
    Column("entry_time", String(40), nullable=True),
    Column("exit_time", String(40), nullable=True),
    Column("exit_reason", String(16), nullable=True),
    Column("pnl", Money, nullable=True),
    Column("trade_json", JSONText, nullable=False),
    Index("ix_backtest_trades_run_seq", "run_id", "seq"),
)

# Per-bar decisions of one backtest run (same wording as the live decision
# log, built by strategy_core.decide), for the Backtest page's decision log
# and the live-vs-backtest comparison.
backtest_decisions = Table(
    "backtest_decisions", metadata,
    Column("id", Id, primary_key=True, autoincrement=True),
    Column("run_id", String(80), ForeignKey("backtest_runs.run_id", ondelete="CASCADE"), nullable=False),
    Column("seq", Integer, nullable=False),
    Column("ts", UtcDateTime, nullable=False),          # the bar's open time
    Column("bar_time", String(40), nullable=False),     # same, as the live key string
    Column("symbol", String(20), nullable=False),
    Column("strategy", String(32), nullable=False),
    Column("action", String(32), nullable=False),
    Column("side", String(8), nullable=True),
    Column("price", Money, nullable=True),
    Column("reason", Text, nullable=False),
    Index("ix_backtest_decisions_run_ts", "run_id", "ts"),
    Index("ix_backtest_decisions_run_key", "run_id", "symbol", "bar_time"),
)


backtest_equity_points = Table(
    "backtest_equity_points", metadata,
    Column("id", Id, primary_key=True, autoincrement=True),
    Column("run_id", String(80), ForeignKey("backtest_runs.run_id", ondelete="CASCADE"), nullable=False),
    Column("seq", Integer, nullable=False),
    Column("point_time", String(40), nullable=True),
    Column("equity", Money, nullable=True),
    Index("ix_backtest_equity_run_seq", "run_id", "seq"),
)


# Trade controls (trade_controls.py): per-trade levels on the coin price (SL / target / trailing stop),
# the last AI suggestion and the loss e-mail, for Daily Premium and Iron Condor trades.
trade_controls = Table(
    "trade_controls", metadata,
    Column("id", Id, primary_key=True, autoincrement=True),
    Column("kind", String(4), nullable=False),               # dp / ic
    Column("trade_id", BigInteger, nullable=False),          # dp_trades.id / ic_trades.id
    Column("rules", JSONText, nullable=True),                # {sl_above, sl_below, tp_above, tp_below, trail_usd, trail_dir, trail_level, trail_best}
    Column("ai", JSONText, nullable=True),                   # last AI suggestion {provider, model, timeframe, levels, reason, at}
    Column("loss_alert_at", UtcDateTime, nullable=True),     # when the loss e-mail went out (once per trade)
    Column("triggered", String(200), nullable=True),         # what closed the trade, once a level was hit
    Column("updated_at", UtcDateTime, nullable=False, default=now_utc),
    Column("leg_levels", JSONText, nullable=True),           # {leg name: {sl, tp, action, symbol, sl_order, tp_order, ...}} option-premium SL / target per leg
    Index("ux_trade_controls_trade", "kind", "trade_id", unique=True),
)

# Small app-wide settings (AI providers, e-mail alerts). Secrets are Fernet-encrypted (credential_store key).
app_settings = Table(
    "app_settings", metadata,
    Column("name", String(40), primary_key=True),            # ai / email
    Column("value", JSONText, nullable=True),                # non-secret part
    Column("secret", Text, nullable=True),                   # encrypted JSON {field: secret}
    Column("updated_at", UtcDateTime, nullable=False, default=now_utc),
)


# Daily Premium (daily_premium.py): same-day option iron condors on BTC/ETH.
dp_settings = Table(
    "dp_settings", metadata,
    Column("id", Integer, primary_key=True),                 # 1 = same-day strategy, 2 = overnight trade, 3 = 21:30 trend spread, 4 = the option strategies' live starting balance (option_capital)
    Column("settings", JSONText, nullable=False),
    Column("updated_at", UtcDateTime, nullable=False, default=now_utc),
)

dp_trades = Table(
    "dp_trades", metadata,
    Column("id", Id, primary_key=True, autoincrement=True),
    Column("underlying", String(8), nullable=False),          # BTC / ETH
    Column("trade_day", String(10), nullable=False),          # UTC date (expiry day)
    Column("entry_hour", Integer, nullable=True),             # UTC entry hour (0-10)
    Column("mode", String(10), nullable=False),               # paper / live
    Column("status", String(12), nullable=False),             # open / take_profit / stop_loss / expired / closed / failed / skipped / tracking / tracked (0-lot calm market)
    Column("expiry", UtcDateTime, nullable=True),
    Column("lots", Integer, nullable=True),
    Column("spot", Money, nullable=True),
    Column("expected_move", Money, nullable=True),
    Column("legs", JSONText, nullable=True),                  # [{leg, symbol, strike, action, price, position_id}]
    Column("credit", Money, nullable=True),                   # per 1 coin, after the spread (fill prices)
    Column("max_loss_usd", Money, nullable=True),
    Column("max_profit_usd", Money, nullable=True),
    Column("fees_usd", Money, nullable=True),
    Column("pnl_usd", Money, nullable=True),
    Column("note", Text, nullable=True),
    Column("opened_at", UtcDateTime, nullable=False, default=now_utc),
    Column("closed_at", UtcDateTime, nullable=True),
    Column("strategy", String(16), nullable=True),            # null = same-day strategy, "overnight" / "trend2130" = daily_premium_overnight.py / _trend21.py
    Column("entry_minute", Integer, nullable=True),           # minute of the entry time (null = 0)
    Column("capital_usd", Money, nullable=True),              # strategy capital the trade was sized from, at entry (null: opened before 2026-12-23)
    # Capital used (delta_margin.py): the margin Delta Exchange blocks for the trade's legs. Live: read from
    # Delta every minute while open, the last read kept; paper: estimated from Delta's margin rates.
    Column("margin_usd", Money, nullable=True),
    Column("margin_src", String(8), nullable=True),           # delta (read from Delta) / estimate (Delta's rates)
    Column("margin_at", UtcDateTime, nullable=True),          # when it was read / worked out
    # Profit lock (trail_rules.py, optional per strategy, taken at entry): once the profit reached 50% of the
    # credit, closed when it falls 25% of the credit below its best (plock_best: the best as a share of the credit).
    Column("plock", Boolean, nullable=True),
    Column("plock_best", Float, nullable=True),
    # 2x after 3 losses (loss_double.py, optional per strategy): the trade was sized 2x at its entry
    Column("loss_double", Boolean, nullable=True),
    Index("ix_dp_trades_day", "underlying", "trade_day", "mode"),
    Index("ix_dp_trades_status", "status"),
)

# Ask AI page "Take trade" (ask_ai_trade.py): the option trade the AI suggested on a coin's nearest expiry,
# opened by hand from the page and then managed by the app (closed at the coin-price stop or target, or settled at expiry).
# Paper trades keep their own fills here (not option_positions, so they never net with Daily premium's legs)
# and are not in the paper equity, like the condor sections; live legs are Delta orders (option_positions).
ai_trades = Table(
    "ai_trades", metadata,
    Column("id", Id, primary_key=True, autoincrement=True),
    Column("underlying", String(8), nullable=False),          # BTC / ETH / XAUT
    Column("mode", String(10), nullable=False),               # paper / live
    Column("status", String(12), nullable=False),             # opening / open / stop_loss / take_profit / closed / expired / failed
    Column("structure", String(16), nullable=False),          # call_spread / put_spread / iron_condor / iron_butterfly
    Column("expiry", UtcDateTime, nullable=False),
    Column("lots", Integer, nullable=False),
    Column("legs", JSONText, nullable=False),                 # [{leg, symbol, strike, type, action, price, fee, contracts, exit_price, exit_fee, settled}]
    Column("credit", Money, nullable=True),                   # per 1 coin, at the fill prices
    Column("width", Money, nullable=True),
    Column("max_profit_usd", Money, nullable=True),
    Column("max_loss_usd", Money, nullable=True),
    Column("sl_above", Money, nullable=True),                 # close every leg when the coin price is at / above this
    Column("sl_below", Money, nullable=True),                 # ... at / below this
    Column("tp_above", Money, nullable=True),                 # target: close every leg when the coin price is at / above this
    Column("tp_below", Money, nullable=True),                 # ... at / below this (default: the AI's T1 on its side)
    Column("spot", Money, nullable=True),                     # coin price at entry
    Column("fees_usd", Money, nullable=True),                 # entry fees, then entry + exit fees
    Column("pnl_usd", Money, nullable=True),                  # after fees, when closed
    Column("note", Text, nullable=True),
    Column("asked_at", String(40), nullable=True),            # the Ask AI run the trade came from (its finished time)
    Column("created_by", String(64), nullable=True),
    Column("opened_at", UtcDateTime, nullable=False, default=now_utc),
    Column("closed_at", UtcDateTime, nullable=True),
    Column("capital_usd", Money, nullable=True),              # the equity the risk per trade was worked out from, at entry
    # Capital used (delta_margin.py): the margin Delta Exchange blocks for the trade's legs. Live: read from
    # Delta every minute while open, the last read kept; paper: estimated from Delta's margin rates.
    Column("margin_usd", Money, nullable=True),
    Column("margin_src", String(8), nullable=True),           # delta (read from Delta) / estimate (Delta's rates)
    Column("margin_at", UtcDateTime, nullable=True),          # when it was read / worked out
    # Profit lock (trail_rules.py, optional per strategy, taken at entry): once the profit reached 50% of the
    # credit, closed when it falls 25% of the credit below its best (plock_best: the best as a share of the credit).
    Column("plock", Boolean, nullable=True),
    Column("plock_best", Float, nullable=True),
    Index("ix_ai_trades_status", "status"),
)


# Iron Condor section (iron_condor_paper.py): evening iron condors / butterflies on BTC/ETH, paper or live.
ic_settings = Table(
    "ic_settings", metadata,
    Column("id", Integer, primary_key=True),                 # 1 = the paper strategy
    Column("settings", JSONText, nullable=False),
    Column("updated_at", UtcDateTime, nullable=False, default=now_utc),
)

ic_trades = Table(
    "ic_trades", metadata,
    Column("id", Id, primary_key=True, autoincrement=True),
    Column("underlying", String(8), nullable=False),          # BTC / ETH
    Column("trade_day", String(10), nullable=False),          # UTC date of the expiry
    Column("entry_hour", Integer, nullable=True),             # UTC entry hour
    Column("structure", String(8), nullable=True),            # ic (iron condor) / fly (iron butterfly)
    Column("mode", String(10), nullable=False),               # paper / live
    Column("status", String(12), nullable=False),             # open / take_profit / stop_loss / expired / closed / skipped
    Column("expiry", UtcDateTime, nullable=True),
    Column("lots", Integer, nullable=True),
    Column("spot", Money, nullable=True),
    Column("expected_move", Money, nullable=True),
    Column("legs", JSONText, nullable=True),                  # [{leg, symbol, strike, action, price, exit_price, exit_spot}]
    Column("credit", Money, nullable=True),                   # per 1 coin, both sides, at the fill prices
    Column("max_loss_usd", Money, nullable=True),
    Column("max_profit_usd", Money, nullable=True),
    Column("fees_usd", Money, nullable=True),
    Column("pnl_usd", Money, nullable=True),
    Column("adjustments", Integer, nullable=True),            # sides closed early (tested side)
    Column("note", Text, nullable=True),
    Column("opened_at", UtcDateTime, nullable=False, default=now_utc),
    Column("closed_at", UtcDateTime, nullable=True),
    Column("capital_usd", Money, nullable=True),              # strategy capital the trade was sized from, at entry (null: opened before 2026-12-23)
    # Capital used (delta_margin.py): the margin Delta Exchange blocks for the trade's legs. Live: read from
    # Delta every minute while open, the last read kept; paper: estimated from Delta's margin rates.
    Column("margin_usd", Money, nullable=True),
    Column("margin_src", String(8), nullable=True),           # delta (read from Delta) / estimate (Delta's rates)
    Column("margin_at", UtcDateTime, nullable=True),          # when it was read / worked out
    # Profit lock (trail_rules.py, optional per strategy, taken at entry): once the profit reached 50% of the
    # credit, closed when it falls 25% of the credit below its best (plock_best: the best as a share of the credit).
    Column("plock", Boolean, nullable=True),
    Column("plock_best", Float, nullable=True),
    # 2x after 3 losses (loss_double.py, optional per strategy): the trade was sized 2x at its entry
    Column("loss_double", Boolean, nullable=True),
    Index("ix_ic_trades_day", "underlying", "trade_day"),
    Index("ix_ic_trades_status", "status"),
)


# Gold Condor section (gold_condor_paper.py): the same engine on Gold (XAUT) only, paper or live.
# Same columns as ic_settings / ic_trades.
gc_settings = Table(
    "gc_settings", metadata,
    Column("id", Integer, primary_key=True),                 # 1 = the paper strategy
    Column("settings", JSONText, nullable=False),
    Column("updated_at", UtcDateTime, nullable=False, default=now_utc),
)

gc_trades = Table(
    "gc_trades", metadata,
    Column("id", Id, primary_key=True, autoincrement=True),
    Column("underlying", String(8), nullable=False),          # XAUT
    Column("trade_day", String(10), nullable=False),          # UTC date of the expiry
    Column("entry_hour", Integer, nullable=True),             # UTC entry hour
    Column("structure", String(8), nullable=True),            # ic (iron condor) / fly (iron butterfly)
    Column("mode", String(10), nullable=False),               # paper / live
    Column("status", String(12), nullable=False),             # open / take_profit / stop_loss / expired / closed / skipped
    Column("expiry", UtcDateTime, nullable=True),
    Column("lots", Integer, nullable=True),
    Column("spot", Money, nullable=True),
    Column("expected_move", Money, nullable=True),
    Column("legs", JSONText, nullable=True),                  # [{leg, symbol, strike, action, price, exit_price, exit_spot}]
    Column("credit", Money, nullable=True),                   # per 1 coin, both sides, at the fill prices
    Column("max_loss_usd", Money, nullable=True),
    Column("max_profit_usd", Money, nullable=True),
    Column("fees_usd", Money, nullable=True),
    Column("pnl_usd", Money, nullable=True),
    Column("adjustments", Integer, nullable=True),            # sides closed early (tested side)
    Column("note", Text, nullable=True),
    Column("opened_at", UtcDateTime, nullable=False, default=now_utc),
    Column("closed_at", UtcDateTime, nullable=True),
    Column("capital_usd", Money, nullable=True),              # strategy capital the trade was sized from, at entry (null: opened before 2026-12-23)
    # Capital used (delta_margin.py): the margin Delta Exchange blocks for the trade's legs. Live: read from
    # Delta every minute while open, the last read kept; paper: estimated from Delta's margin rates.
    Column("margin_usd", Money, nullable=True),
    Column("margin_src", String(8), nullable=True),           # delta (read from Delta) / estimate (Delta's rates)
    Column("margin_at", UtcDateTime, nullable=True),          # when it was read / worked out
    # Profit lock (trail_rules.py, optional per strategy, taken at entry): once the profit reached 50% of the
    # credit, closed when it falls 25% of the credit below its best (plock_best: the best as a share of the credit).
    Column("plock", Boolean, nullable=True),
    Column("plock_best", Float, nullable=True),
    # 2x after 3 losses (loss_double.py, optional per strategy): the trade was sized 2x at its entry
    Column("loss_double", Boolean, nullable=True),
    Index("ix_gc_trades_day", "underlying", "trade_day"),
    Index("ix_gc_trades_status", "status"),
)


# Twin spreads section (twin_spreads.py): two same-day credit spreads on BTC and ETH at 10:00 UTC, held to the
# 12:00 UTC expiry, paper or live (mode). Trend spread: sells the side the price is not going (puts above the 24 h
# average); Counter spread: sells the other side. Skipped when IV/RV is under the setting. Own tables, so the
# trades never net with other strategies' legs and stay out of the paper balance (live: real Delta positions).
ts_settings = Table(
    "ts_settings", metadata,
    Column("id", Integer, primary_key=True),                 # 1 = the paper strategy
    Column("settings", JSONText, nullable=False),
    Column("updated_at", UtcDateTime, nullable=False, default=now_utc),
)

ts_trades = Table(
    "ts_trades", metadata,
    Column("id", Id, primary_key=True, autoincrement=True),
    Column("underlying", String(8), nullable=False),          # BTC / ETH
    Column("trade_day", String(10), nullable=False),          # UTC date of the expiry
    Column("rule", String(8), nullable=False),                # trend / counter
    Column("side", String(4), nullable=True),                 # call / put (the side sold)
    Column("mode", String(10), nullable=False),               # paper / live
    Column("status", String(12), nullable=False),             # open / expired / closed / skipped
    Column("entry_hour", Integer, nullable=True),             # UTC entry hour (10)
    Column("expiry", UtcDateTime, nullable=True),
    Column("lots", Integer, nullable=True),
    Column("spot", Money, nullable=True),
    Column("expected_move", Money, nullable=True),
    Column("iv_rv", Float, nullable=True),                    # expected move / realized move at entry
    Column("legs", JSONText, nullable=True),                  # [{leg, symbol, strike, action, price, mark, delta}]
    Column("credit", Money, nullable=True),                   # per 1 coin, at the fill prices
    Column("max_loss_usd", Money, nullable=True),
    Column("max_profit_usd", Money, nullable=True),
    Column("fees_usd", Money, nullable=True),
    Column("pnl_usd", Money, nullable=True),
    Column("capital_usd", Money, nullable=True),              # display capital at entry
    Column("risk_usd", Money, nullable=True),                 # risk per trade setting at entry
    Column("margin_usd", Money, nullable=True),               # capital used (delta_margin): Delta's rates at entry
    Column("margin_src", String(8), nullable=True),           # delta / estimate
    Column("margin_at", UtcDateTime, nullable=True),
    Column("settle_price", Money, nullable=True),
    Column("note", Text, nullable=True),
    Column("details", JSONText, nullable=True),               # the entry checks (24 h average, sigma, ...)
    Column("opened_at", UtcDateTime, nullable=False, default=now_utc),
    Column("closed_at", UtcDateTime, nullable=True),
    Index("ix_ts_trades_day", "underlying", "trade_day"),
    Index("ix_ts_trades_status", "status"),
)


# Ladder spreads section (ladder_spreads.py), paper or live (mode): Twin spreads' two 15:30 spreads at half its
# size plus a small BTC call and put spread at 15:30, 15:45, 16:00, 16:15 and 16:30 IST, held to the 12:00 UTC expiry. Own tables, so
# the trades never net with other strategies' legs.
ls_settings = Table(
    "ls_settings", metadata,
    Column("id", Integer, primary_key=True),                 # 1 = the paper strategy
    Column("settings", JSONText, nullable=False),
    Column("updated_at", UtcDateTime, nullable=False, default=now_utc),
)

ls_trades = Table(
    "ls_trades", metadata,
    Column("id", Id, primary_key=True, autoincrement=True),
    Column("underlying", String(8), nullable=False),          # BTC / ETH
    Column("trade_day", String(10), nullable=False),          # UTC date of the expiry
    Column("rule", String(8), nullable=False),                # trend / counter / late
    Column("side", String(4), nullable=True),                 # call / put (the side sold)
    Column("slot", String(5), nullable=True),                 # a late spread's entry time in India, "15:45"; null: the 15:30 spreads
    Column("mode", String(10), nullable=False),               # paper / live
    Column("status", String(12), nullable=False),             # open / expired / closed / skipped
    Column("entry_hour", Integer, nullable=True),             # UTC entry hour (10 / 11)
    Column("expiry", UtcDateTime, nullable=True),
    Column("lots", Integer, nullable=True),
    Column("spot", Money, nullable=True),
    Column("expected_move", Money, nullable=True),
    Column("iv_rv", Float, nullable=True),                    # expected move / realized move at entry
    Column("legs", JSONText, nullable=True),                  # [{leg, symbol, strike, action, price, mark, delta}]
    Column("credit", Money, nullable=True),                   # per 1 coin, at the fill prices
    Column("max_loss_usd", Money, nullable=True),
    Column("max_profit_usd", Money, nullable=True),
    Column("fees_usd", Money, nullable=True),
    Column("pnl_usd", Money, nullable=True),
    Column("capital_usd", Money, nullable=True),              # display capital at entry
    Column("risk_usd", Money, nullable=True),                 # risk per trade setting at entry
    Column("margin_usd", Money, nullable=True),               # capital used (delta_margin): Delta's rates at entry
    Column("margin_src", String(8), nullable=True),           # delta / estimate
    Column("margin_at", UtcDateTime, nullable=True),
    Column("settle_price", Money, nullable=True),
    Column("note", Text, nullable=True),
    Column("details", JSONText, nullable=True),               # the entry checks (24 h average, sigma, ...)
    Column("opened_at", UtcDateTime, nullable=False, default=now_utc),
    Column("closed_at", UtcDateTime, nullable=True),
    Index("ix_ls_trades_day", "underlying", "trade_day"),
    Index("ix_ls_trades_status", "status"),
)

# Price Action patterns (pattern_trades.py): paper only, separate from the Price Action strategy.
pp_settings = Table(
    "pp_settings", metadata,
    Column("id", Integer, primary_key=True),                 # 1 = the paper strategy
    Column("settings", JSONText, nullable=False),
    Column("updated_at", UtcDateTime, nullable=False, default=now_utc),
)

pp_trades = Table(
    "pp_trades", metadata,
    Column("id", Id, primary_key=True, autoincrement=True),
    Column("symbol", String(20), nullable=False),             # BTCUSD, NVDABUSD, ...
    Column("underlying", String(16), nullable=False),         # the same without USD
    Column("trade_day", String(10), nullable=False),          # UTC date of the exit (of the signal while open / skipped)
    Column("mode", String(10), nullable=False),               # always paper
    Column("status", String(12), nullable=False),             # open / take_profit / stop_loss / closed / skipped
    Column("side", String(4), nullable=False),                # BUY / SELL
    Column("pattern", String(12), nullable=False),            # dbl_break / box_break
    Column("signal_t", BigInteger, nullable=False),           # the signal candle's close, unix
    Column("signal_price", Float, nullable=True),
    Column("entry_hour", Integer, nullable=True),             # UTC hour of the signal
    Column("entry_price", Float, nullable=True),
    Column("sl", Float, nullable=True),
    Column("t1", Float, nullable=True),
    Column("t2", Float, nullable=True),
    Column("t3", Float, nullable=True),
    Column("lots", Integer, nullable=True),
    Column("units", Float, nullable=True),
    Column("risk_usd", Money, nullable=True),                 # lost at the first stop, before fees
    Column("capital_usd", Money, nullable=True),              # the strategy's balance at entry
    Column("skew", Float, nullable=True),                     # the option chain's reading (BTC / ETH)
    Column("exit_price", Float, nullable=True),               # average of the parts
    Column("exit_t", BigInteger, nullable=True),
    Column("exit_reason", String(12), nullable=True),
    Column("targets_hit", Integer, nullable=True),
    Column("r", Float, nullable=True),                        # after fees, per unit risked
    Column("fees_usd", Money, nullable=True),
    Column("pnl_usd", Money, nullable=True),
    Column("note", Text, nullable=True),
    Column("details", JSONText, nullable=True),               # state: the exits so far and the time checked to
    Column("opened_at", UtcDateTime, nullable=False, default=now_utc),
    Column("closed_at", UtcDateTime, nullable=True),
    Index("ix_pp_trades_symbol", "symbol", "signal_t"),
    Index("ix_pp_trades_status", "status"),
)


# Next trades -> Trade now (entry_now.py): an admin asked a strategy to take its next scheduled entry on one coin
# early. The strategy's own loop takes it on its next pass (the entry's checks at the prices of then) and records
# the trade as that entry, so the entry is not taken again at its time.
entry_now_requests = Table(
    "entry_now_requests", metadata,
    Column("id", Id, primary_key=True, autoincrement=True),
    Column("strategy", String(12), nullable=False),           # dp / ic / fly / gc / overnight / trend2130 / ts
    Column("underlying", String(8), nullable=False),          # BTC / ETH / XAUT
    Column("entry", UtcDateTime, nullable=False),             # the scheduled entry it takes early (Next trades' entry)
    Column("mode", String(10), nullable=False),               # paper / live, as confirmed when it was pressed
    Column("status", String(12), nullable=False),             # pending / done / skipped / failed / expired
    Column("message", Text, nullable=True),                   # what happened (or why nothing was opened)
    Column("trade_ids", JSONText, nullable=True),             # the trades it opened, in the strategy's own table
    Column("requested_by", String(64), nullable=True),
    Column("requested_at", UtcDateTime, nullable=False, default=now_utc),
    Column("done_at", UtcDateTime, nullable=True),
    Index("ix_entry_now_status", "status"),
    Index("ix_entry_now_entry", "strategy", "underlying", "entry"),
)


# Trading journal (journal.py): each user's own notes, private to that user. One entry per user, section and
# IST day; notes and mistake tags per trade (shared by the section's journal and the combined one); AI reviews.
journal_entries = Table(
    "journal_entries", metadata,
    Column("id", Id, primary_key=True, autoincrement=True),
    Column("user_id", BigInteger, nullable=False),            # users.id
    Column("section", String(8), nullable=False),             # dp / ic / gc / zones / all
    Column("day", String(10), nullable=False),                # IST calendar day YYYY-MM-DD
    Column("followed_plan", String(8), nullable=True),        # yes / partly / no
    Column("discipline", SmallInteger, nullable=True),        # 1-5
    Column("emotions", JSONText, nullable=True),              # ["calm", "fearful", ...]
    Column("mistakes", JSONText, nullable=True),              # mistake tags (journal.MISTAKES ids or own words)
    Column("went_well", Text, nullable=True),
    Column("went_wrong", Text, nullable=True),
    Column("lessons", Text, nullable=True),
    Column("notes", Text, nullable=True),
    Column("ai", JSONText, nullable=True),                    # last AI analysis of the day {provider, model, at, ...}
    Column("created_at", UtcDateTime, nullable=False, default=now_utc),
    Column("updated_at", UtcDateTime, nullable=False, default=now_utc),
    Index("ux_journal_entries_day", "user_id", "section", "day", unique=True),
)

journal_trade_notes = Table(
    "journal_trade_notes", metadata,
    Column("id", Id, primary_key=True, autoincrement=True),
    Column("user_id", BigInteger, nullable=False),
    Column("trade_key", String(80), nullable=False),          # dp:12 / ic:5 / gc:3 / fut:<symbol>:<opened_at>
    Column("section", String(8), nullable=False),             # the trade's section: dp / ic / gc / zones / futures
    Column("day", String(10), nullable=False),                # IST day the trade is journaled on
    Column("note", Text, nullable=True),
    Column("mistakes", JSONText, nullable=True),
    Column("updated_at", UtcDateTime, nullable=False, default=now_utc),
    Index("ux_journal_trade_notes_key", "user_id", "trade_key", unique=True),
    Index("ix_journal_trade_notes_day", "user_id", "day"),
)

journal_reviews = Table(
    "journal_reviews", metadata,
    Column("id", Id, primary_key=True, autoincrement=True),
    Column("user_id", BigInteger, nullable=False),
    Column("section", String(8), nullable=False),
    Column("start_day", String(10), nullable=False),
    Column("end_day", String(10), nullable=False),
    Column("ai", JSONText, nullable=False),                   # {provider, model, summary, recurring_mistakes, ...}
    Column("stats", JSONText, nullable=True),                 # the numbers the AI was given
    Column("created_at", UtcDateTime, nullable=False, default=now_utc),
    Index("ix_journal_reviews_user", "user_id", "section", "created_at"),
)


# ---------------------------------------------------------------- engine
DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
_engine = None
_lock = threading.Lock()


# Path to the CA bundle that signed the database server's certificate (RDS:
# https://truststore.pki.rds.amazonaws.com/global/global-bundle.pem). When
# set, the connection is TLS-encrypted and the server certificate + hostname
# are verified; the RDS parameter group additionally refuses non-TLS clients.
DB_SSL_CA = os.environ.get("DB_SSL_CA", "").strip()


def _make_engine():
    if DATABASE_URL:
        connect_args = {}
        if DB_SSL_CA and DATABASE_URL.startswith("mysql"):
            connect_args["ssl"] = {"ca": DB_SSL_CA, "check_hostname": True}
        return create_engine(DATABASE_URL, pool_pre_ping=True, pool_recycle=1800,
                             pool_size=5, max_overflow=5, connect_args=connect_args)
    os.makedirs(TRADING_DATA_DIR, exist_ok=True)
    eng = create_engine(f"sqlite:///{os.path.join(TRADING_DATA_DIR, 'local_dev.db')}",
                        connect_args={"check_same_thread": False})

    @event.listens_for(eng, "connect")
    def _sqlite_fk(dbapi_conn, _):
        dbapi_conn.execute("PRAGMA foreign_keys=ON")
    return eng


def _seed(conn):
    """Rows the app expects to exist (defaults only - never overwrites)."""
    if conn.execute(trading_mode.select().where(trading_mode.c.id == 1)).first() is None:
        conn.execute(trading_mode.insert().values(id=1, mode="paper"))


# Indexes replaced by better ones; dropped on startup if still present.
OBSOLETE_INDEXES = {
    "app_logs": ["ix_app_logs_level", "ix_app_logs_source"],
    **{t: [f"ix_{t}_batch_id"] for t in ("market_tickers", "trade_plans", "options_plans",
                                         "options_summaries", "iron_condors", "option_chain_snapshots")},
}


def _migrate_columns(eng):
    """Adds columns defined after a table was created (nullable ones only -
    create_all() never alters existing tables)."""
    insp = inspect(eng)
    existing_tables = set(insp.get_table_names())
    for table in metadata.sorted_tables:
        if table.name not in existing_tables:
            continue
        have = {c["name"] for c in insp.get_columns(table.name)}
        for col in table.columns:
            if col.name in have:
                continue
            if not col.nullable:
                raise RuntimeError(f"Can't auto-add NOT NULL column {table.name}.{col.name}")
            ddl = str(CreateColumn(col).compile(dialect=eng.dialect))
            with eng.begin() as conn:
                conn.exec_driver_sql(f"ALTER TABLE {table.name} ADD COLUMN {ddl}")


def _migrate_indexes(eng):
    """create_all() only creates missing TABLES - add indexes defined later to
    tables that already exist, and drop the ones they replace."""
    insp = inspect(eng)
    for table in metadata.sorted_tables:
        existing = {ix["name"] for ix in insp.get_indexes(table.name)}
        for ix in table.indexes:
            if ix.name not in existing:
                ix.create(eng)
        for name in OBSOLETE_INDEXES.get(table.name, []):
            if name in existing:
                with eng.begin() as conn:
                    conn.exec_driver_sql(f"DROP INDEX {name} ON {table.name}" if eng.dialect.name == "mysql"
                                         else f"DROP INDEX {name}")


def get_engine():
    """Engine, creating the schema on first use (idempotent)."""
    global _engine
    if _engine is None:
        with _lock:
            if _engine is None:
                eng = _make_engine()
                metadata.create_all(eng)
                _migrate_columns(eng)
                _migrate_indexes(eng)
                with eng.begin() as conn:
                    _seed(conn)
                _engine = eng
    return _engine


def connection_security():
    """(dialect, TLS cipher or None) of a live connection - for health checks."""
    eng = get_engine()
    if eng.dialect.name != "mysql":
        return eng.dialect.name, None
    with eng.connect() as conn:
        row = conn.exec_driver_sql("SHOW SESSION STATUS LIKE 'Ssl_cipher'").first()
    return "mysql", (row[1] or None) if row else None


def begin():
    """Transaction context: `with db.begin() as conn: ...` commits on success."""
    return get_engine().begin()


def connect():
    return get_engine().connect()


def backend_name():
    if not DATABASE_URL:
        return "sqlite (local dev)"
    return get_engine().dialect.name


def mysql_schema_sql():
    dialect = mysql.dialect()
    parts = [
        "-- Generated from db.py (python db.py schema). MySQL 8.x, utf8mb4.",
        "-- The app also creates these tables itself on first start.",
        "CREATE DATABASE IF NOT EXISTS trading CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci;",
        "USE trading;",
        "",
    ]
    for table in metadata.sorted_tables:
        ddl = str(CreateTable(table, if_not_exists=True).compile(dialect=dialect)).strip()
        parts.append(ddl + " ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;\n")
        for ix in sorted(table.indexes, key=lambda i: i.name):
            parts.append(str(CreateIndex(ix).compile(dialect=dialect)).strip() + ";")
        if table.indexes:
            parts.append("")
    return "\n".join(parts)


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "schema":
        print(mysql_schema_sql())
    elif len(sys.argv) > 1 and sys.argv[1] == "init":
        get_engine()
        print(f"Schema ready ({backend_name()}).")
    else:
        print("usage: python db.py schema | init")
