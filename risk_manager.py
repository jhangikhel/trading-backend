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
  - All state persisted to the database (db.py: MySQL in production) so a restart
    does not forget open positions / today's realized P&L / the decision
    log.

This module does NOT place orders on Delta Exchange (see delta_broker.py) - it
only reads what a closing part paid in funding (delta_costs.py) - and does NOT
decide trading signals (see analyze.py / backtest.py's
confirmation logic, reused by trading_scheduler.py) - it is purely the
money-management and state layer sitting between the two.
"""
import threading
from datetime import datetime, timezone, date

from sqlalchemy import func, select

import app_logger
import contracts
import db
import delta_costs
from db import daily_pnl, decisions, option_fills, positions, risk_config, trades, trading_mode

DEFAULT_CONFIG = {
    "risk_per_trade_pct": 2.0,       # % of current equity risked per trade (deliberately
                                      # more conservative than the 5% used in backtests,
                                      # since live capital preservation matters more than
                                      # matching the backtest's headline return)
    "max_concurrent_positions": 6,   # hard cap on simultaneously open positions
    "max_daily_loss_pct": 8.0,       # % of start-of-day equity; breaker trips past this
    "paper_starting_equity": 1000.0, # used only in paper mode (no real balance to query)
    "max_option_contracts": 10,      # cap on the open contracts of any one option position
    "leverage": 10,                  # MAX futures leverage, crypto and metals (margin = position value /
                                      # leverage). liq_guard picks less when the stop is wide; live entries
                                      # set it on Delta first; size is still risk-based.
    # Liquidation guard (liq_guard.py):
    "leverage_stocks": 10,           # max leverage of the bStocks perps (they can jump at the US open)
    "liq_buffer_x": 2.0,             # liquidation price >= this x the stop distance from the entry
    "max_margin_pct": 60.0,          # all live positions' margin <= this % of the wallet (0 = off)
    "liq_paper_options": False,      # paper option trades: close at the estimated liquidation (Delta does
                                      # not publish its short-option margin); the option backtests apply it too.
                                      # Off by default: the estimate (margin = width - credit = the max loss)
                                      # acts as a stop at 75% of the max loss, which cut the backtests' returns
                                      # (Daily premium 158% -> 106% over 12 months on the saved settings)
    # Price Action entry time window (strategy_pa "session" option): no new
    # entries on signal bars whose 1H bar OPENS inside [start, end) India time.
    "pa_entry_window_enabled": True,
    "pa_entry_window_start_ist": "12:30",
    "pa_entry_window_end_ist": "18:30",
    # Volatility regime (header "Volatility" button): 1H ATR(14)/close as a
    # percentile of its last 200 hours. Price Action enters only when it is
    # <= pa_vol_max_pct (calm), SMC only when it is >= smc_vol_min_pct (lively).
    "vol_regime_enabled": False,
    "pa_vol_max_pct": 0.40,
    "smc_vol_min_pct": 0.55,
    # Marker for the one-time "switch the volatility check on" (init_db).
    "vol_regime_rollout_done": True,
    # Breakout strategy (strategy_bo.py, Breakouts page): off by default and
    # paper only - in live mode its signals are logged, never placed. Defaults
    # = the rule that tested best (200 MA, with the 4H trend, strong close).
    "breakout_enabled": False,
    "breakout_signals": ["ma200"],
    "breakout_trend": True,
    "breakout_break_min": 0.5,
    "breakout_t1_r": 0.75,       # first target, x the risk (65% closes there, stop -> breakeven)
    "breakout_stop_atr": 1.0,    # stop, x ATR back across the broken line
    "breakout_vol_mult": 1.5,    # breakout candle volume >= this x its average (0 = off)
    # Skip any entry whose stop is closer than this % of the price: fees are
    # charged on the position size, and a tight stop means a big position, so
    # the fees eat the trade. 0 = off. (User request 2026-12-16: 12-month
    # backtest about the same profit, fees -35%.)
    "min_stop_pct": 0.5,
    # Marker for the one-time "switch Breakout on, signals only" (init_db).
    "breakout_rollout_done": True,
    # Build-up break (strategy_bu.py, Build-up break page, user request 2026-12-24):
    # 4H entries with the daily trend, Volman / Brooks. Paper only and ON: it
    # trades paper whatever the site-wide mode (Off / Paper on the Strategies page).
    "buildup_enabled": True,
    # Each scheduler strategy's own Off / Paper / Live (Strategies page, user request 2026-12-23).
    # Manual trades (Zones, options, price triggers) keep the site-wide mode (trading_mode).
    # On an existing database they start once at the site-wide mode (init_db), so nothing changes
    # until they are set on the Strategies page.
    "price_action_mode": "paper",
    "smc_mode": "paper",
    # Trailing stop-loss per strategy (trail_rules.py; Settings -> Risk management, user request 2026-12-24):
    # {key: true}, a key left out = off. Futures: after T1 the stop follows 1 x ATR(14) at each candle close;
    # options: the profit lock (50% of the credit reached, closed 25% below its best). New trades only.
    "trailing_sl": {},
}

# Scheduler strategy name -> its Off / Paper / Live config key. Breakout and Build-up break are
# paper only: their On/Off is breakout_enabled / buildup_enabled (strategy_mode / set_strategy_mode).
STRATEGY_MODE_KEYS = {"price_action": "price_action_mode", "smc": "smc_mode"}
STRATEGY_MODES = ("off", "paper", "live")
# Paper-only strategies: name -> (On/Off config key, the refusal of live).
PAPER_ONLY = {"breakout": ("breakout_enabled", "Breakouts trade paper only: Off or Paper."),
              "buildup": ("buildup_enabled", "Build-up break trades paper only: Off or Paper.")}

MAX_LEVERAGE = 100


def get_leverage(cfg=None):
    """The configured futures leverage (1..MAX_LEVERAGE)."""
    cfg = cfg or get_config()
    try:
        lev = float(cfg.get("leverage", DEFAULT_CONFIG["leverage"]))
    except (TypeError, ValueError):
        lev = DEFAULT_CONFIG["leverage"]
    return min(max(lev, 1.0), MAX_LEVERAGE)

_defaults_done = False
_defaults_lock = threading.Lock()


def init_db():
    """Creates the schema (via db.get_engine) and inserts any missing
    default config keys. Safe to call repeatedly."""
    global _defaults_done
    if _defaults_done:
        return
    with _defaults_lock:
        if _defaults_done:
            return
        with db.begin() as conn:
            existing = set(conn.execute(select(risk_config.c.config_key)).scalars())
            site_mode = None
            for k, v in DEFAULT_CONFIG.items():
                if k not in existing:
                    if existing and k in STRATEGY_MODE_KEYS.values():
                        # One-time: a strategy's own mode starts at the site-wide mode it traded in so far.
                        site_mode = site_mode or conn.execute(
                            select(trading_mode.c.mode).where(trading_mode.c.id == 1)).scalar() or "paper"
                        v = site_mode
                    conn.execute(risk_config.insert().values(config_key=k, config_value=v))
            # One-time (user request 2026-12-15): with 14 symbols, raise the old
            # default of 3 concurrent positions to 6 - runs only on the first
            # start that adds the entry-window keys, so a later manual 3 sticks.
            if existing and "pa_entry_window_enabled" not in existing:
                cur = conn.execute(select(risk_config.c.config_value)
                                   .where(risk_config.c.config_key == "max_concurrent_positions")).scalar()
                if cur == 3:
                    conn.execute(risk_config.update().where(risk_config.c.config_key == "max_concurrent_positions")
                                 .values(config_value=6, updated_at=db.now_utc()))
            # One-time (user request 2026-12-15): switch the volatility check on -
            # only while trading in PAPER mode; in live mode it stays off for the
            # user to switch on from the header. Runs on the first start that adds
            # the marker key, so a later manual "off" sticks.
            # One-time (user request 2026-12-16): switch the Breakout strategy on.
            # It stays paper only - in live mode the scheduler logs its signals
            # and places no order. A later manual "off" sticks.
            if existing and "breakout_rollout_done" not in existing:
                conn.execute(risk_config.update().where(risk_config.c.config_key == "breakout_enabled")
                             .values(config_value=True, updated_at=db.now_utc()))
            if existing and "vol_regime_rollout_done" not in existing:
                mode = conn.execute(select(trading_mode.c.mode).where(trading_mode.c.id == 1)).scalar()
                if (mode or "paper") == "paper":
                    conn.execute(risk_config.update().where(risk_config.c.config_key == "vol_regime_enabled")
                                 .values(config_value=True, updated_at=db.now_utc()))
        _defaults_done = True


def _begin():
    init_db()
    return db.begin()


def _position_dict(row):
    d = dict(row._mapping)
    d["opened_at"] = db.iso(d["opened_at"])
    d["margin_at"] = db.iso(d.get("margin_at"))
    d["order_ids"] = db.dumps(d["order_ids"]) if d["order_ids"] is not None else None
    # Three-target view: all targets, which are done, the next one, and the
    # stop (stop_loss = current/trailing, initial_stop_loss = original).
    hit = d.get("targets_hit") or 0
    targets = [d.get("take_profit"), d.get("take_profit_2"), d.get("take_profit_3")]
    d["targets_hit"] = hit
    d["targets"] = [{"label": f"T{i + 1}", "price": p, "hit": i < hit} for i, p in enumerate(targets) if p is not None]
    d["next_target"] = targets[hit] if hit < 3 and targets[hit] is not None else None
    d["trailing_active"] = hit > 0
    if d.get("initial_stop_loss") is None:
        d["initial_stop_loss"] = d.get("stop_loss")
    return d


def _trade_dict(row):
    d = dict(row._mapping)
    d["opened_at"] = db.iso(d["opened_at"])
    d["closed_at"] = db.iso(d["closed_at"])
    d["is_paper"] = 1 if d["is_paper"] else 0
    return d


# ---------------- Config ----------------
def get_config():
    with _begin() as conn:
        rows = conn.execute(select(risk_config.c.config_key, risk_config.c.config_value)).all()
    return {k: v for k, v in rows}


def set_config(updates):
    for k in updates:
        if k not in DEFAULT_CONFIG:
            raise ValueError(f"Unknown config key: {k}")
    with _begin() as conn:
        for k, v in updates.items():
            done = conn.execute(risk_config.update().where(risk_config.c.config_key == k)
                                .values(config_value=v, updated_at=db.now_utc())).rowcount
            if not done:
                conn.execute(risk_config.insert().values(config_key=k, config_value=v))
    return get_config()


# ---------------- Mode (paper / live) ----------------
def get_mode():
    with _begin() as conn:
        return conn.execute(select(trading_mode.c.mode).where(trading_mode.c.id == 1)).scalar_one()


def set_mode(mode):
    if mode not in ("paper", "live"):
        raise ValueError("mode must be 'paper' or 'live'")
    with _begin() as conn:
        conn.execute(trading_mode.update().where(trading_mode.c.id == 1)
                     .values(mode=mode, updated_at=db.now_utc()))


def strategy_mode(name, cfg=None):
    """'off', 'paper' or 'live' for a scheduler strategy (price_action, smc, breakout, buildup). The
    site-wide mode above is for manual trades only. Breakout and Build-up break are paper only (On = paper)."""
    cfg = cfg or get_config()
    if name in PAPER_ONLY:
        return "paper" if cfg.get(PAPER_ONLY[name][0]) else "off"
    key = STRATEGY_MODE_KEYS.get(name)
    if key is None:
        raise ValueError(f"Unknown strategy: {name}")
    m = cfg.get(key)
    return m if m in STRATEGY_MODES else "paper"


def set_strategy_mode(name, mode):
    if name in PAPER_ONLY:
        key, refusal = PAPER_ONLY[name]
        if mode not in ("off", "paper"):
            raise ValueError(refusal)
        set_config({key: mode == "paper"})
        return
    if name not in STRATEGY_MODE_KEYS:
        raise ValueError(f"Unknown strategy: {name}")
    if mode not in STRATEGY_MODES:
        raise ValueError("mode must be off, paper or live")
    set_config({STRATEGY_MODE_KEYS[name]: mode})


def any_live():
    """True when real futures orders may be placed: the site-wide mode or a strategy is Live."""
    if get_mode() == "live":
        return True
    cfg = get_config()
    return any(strategy_mode(n, cfg) == "live" for n in STRATEGY_MODE_KEYS)


# ---------------- Daily P&L / circuit breaker ----------------
def _today():
    return datetime.now(timezone.utc).date()


def ensure_today_row(start_equity):
    today = _today()
    with _begin() as conn:
        exists = conn.execute(select(daily_pnl.c.trade_date).where(daily_pnl.c.trade_date == today)).first()
        if not exists:
            conn.execute(daily_pnl.insert().values(trade_date=today, start_equity=start_equity,
                                                   realized_pnl=0, breaker_tripped=False))


def record_realized_pnl(pnl):
    """Adds to today's combined realized P&L (daily_pnl.realized_pnl, kept as
    a record - the loss limit counts each mode from the trades themselves)."""
    with _begin() as conn:
        conn.execute(daily_pnl.update().where(daily_pnl.c.trade_date == _today())
                     .values(realized_pnl=daily_pnl.c.realized_pnl + pnl))


def _day_start():
    return datetime.combine(_today(), datetime.min.time(), tzinfo=timezone.utc)


def today_realized_pnl(mode):
    """Realized P&L booked today (UTC) in one mode ('paper' / 'live'):
    futures trades after fees and option fills less their fees - the same
    amounts that go into daily_pnl.realized_pnl, split by mode."""
    paper = mode == "paper"
    since = _day_start()
    with _begin() as conn:
        futures = conn.execute(select(func.coalesce(func.sum(trades.c.pnl), 0.0))
                               .where(trades.c.is_paper.is_(paper), trades.c.closed_at >= since)).scalar_one() or 0.0
        options = conn.execute(select(func.coalesce(func.sum(option_fills.c.realized_pnl - option_fills.c.fee), 0.0))
                               .where(option_fills.c.mode == mode, option_fills.c.ts >= since)).scalar_one() or 0.0
    return float(futures) + float(options)


def note_live_balance(balance):
    """Called whenever the live account balance is read: the first read of a
    day stores that day's live start equity (the balance less the live P&L
    already booked today, so a read after a loss doesn't lower it). Never
    raises - a failure here must not stop the caller."""
    try:
        balance = float(balance)
        if balance <= 0:
            return
        ensure_today_row(get_config()["paper_starting_equity"])
        start = balance - today_realized_pnl("live")
        with _begin() as conn:
            conn.execute(daily_pnl.update().where(daily_pnl.c.trade_date == _today(),
                                                  daily_pnl.c.live_start_equity.is_(None))
                         .values(live_start_equity=start))
    except Exception:
        pass


def day_start_equity(mode):
    """Equity at the start of today, per mode. Paper: the starting paper
    equity plus all paper P&L booked before today. Live: the account balance
    stored by note_live_balance, None until the first live balance read today."""
    if mode == "paper":
        return float(get_config()["paper_starting_equity"]) + total_paper_pnl() - today_realized_pnl("paper")
    with _begin() as conn:
        v = conn.execute(select(daily_pnl.c.live_start_equity).where(daily_pnl.c.trade_date == _today())).scalar()
    return float(v) if v is not None else None


def is_daily_breaker_tripped(mode=None):
    """(tripped, info) for one mode's daily loss limit: today's realized loss
    in that mode against that mode's equity at the start of the day, so paper
    losses never block live entries and live losses never block paper ones.
    mode None: the site-wide (manual trades) mode. Live with no balance read
    yet today: not tripped (every live entry path reads the balance first)."""
    mode = mode or get_mode()
    limit = get_config()["max_daily_loss_pct"]
    realized = today_realized_pnl(mode)
    start = day_start_equity(mode)
    loss_pct = -realized / start * 100 if start and start > 0 else None
    tripped = loss_pct is not None and loss_pct >= limit
    return tripped, {
        "mode": mode,
        "start_equity": round(start, 2) if start is not None else None,
        "realized_pnl": round(realized, 2),
        "loss_pct": round(loss_pct, 2) if loss_pct is not None else None,
        "limit_pct": limit,
    }


def breaker_text(info):
    """One line for a refused entry."""
    return (f"Daily loss limit reached for {info['mode']} trades: {info['loss_pct']:g}% lost today "
            f"(${-info['realized_pnl']:,.2f} of ${info['start_equity']:,.2f}, limit {info['limit_pct']:g}%) - "
            f"new {info['mode']} entries are blocked until 00:00 UTC")


# ---------------- Positions ----------------
def get_open_position(symbol):
    with _begin() as conn:
        row = conn.execute(select(positions).where(positions.c.symbol == symbol)).first()
    return _position_dict(row) if row else None


def get_all_open_positions():
    with _begin() as conn:
        rows = conn.execute(select(positions).order_by(positions.c.opened_at)).all()
    return [_position_dict(r) for r in rows]


def last_close_time(symbol):
    """When a position on the symbol was last closed (the newest closed_at of its
    trades, a part close included; aware UTC), None if it never had one."""
    with _begin() as conn:
        return conn.execute(select(func.max(trades.c.closed_at)).where(trades.c.symbol == symbol)).scalar()


def open_position(symbol, side, entry_price, stop_loss, take_profit, size, order_ids=None,
                  take_profit_2=None, take_profit_3=None, strategy=None, leverage=None, profit_lock=None,
                  entry_fee=None, fee_src=None, trail=None):
    """take_profit is T1; with T2/T3 the position exits in three parts
    (exit_manager.py / trade_rules.py). Without them it's a single target.
    entry_fee: the entry's exchange fee in USD - live the commission Delta charged
    (fee_src "delta"); left out, it is Delta's taker rate for the symbol x the entry
    value (fee_src "estimate").
    trail: (ATR multiple, timeframe) of the trailing stop-loss (trail_rules.futures_trail), None / (None, None) = off."""
    trail_atr, trail_tf = trail or (None, None)
    if entry_fee is None:
        paper = contracts.is_paper_position(order_ids, default=get_mode() == "paper")
        units = size if paper else size * contracts.contract_value(symbol)
        entry_fee, fee_src = delta_costs.futures_fee(symbol, units, entry_price), "estimate"
    with _begin() as conn:
        conn.execute(positions.insert().values(
            symbol=symbol, side=side, entry_price=entry_price, stop_loss=stop_loss,
            take_profit=take_profit, size=size, opened_at=db.now_utc(), order_ids=order_ids or {},
            take_profit_2=take_profit_2, take_profit_3=take_profit_3, initial_size=size,
            initial_stop_loss=stop_loss, targets_hit=0, strategy=strategy,
            leverage=leverage if leverage is not None else get_leverage(),
            lock_trigger_r=(profit_lock or {}).get("trigger_r"), lock_r=(profit_lock or {}).get("lock_r"),
            entry_fee=entry_fee, fee_src=fee_src or "estimate", trail_atr=trail_atr, trail_tf=trail_tf))


def _part_margin(pos, paper, contract_value, leverage_now):
    """Capital used, booked on each closing part: the position's margin before this part closed -
    a live one Delta's last read (delta_margin.py), otherwise entry value / leverage (Delta's
    isolated margin; the leverage stored at entry, older positions the current setting)."""
    if not paper and pos.margin_usd is not None:
        return {"margin_usd": pos.margin_usd, "margin_src": "delta"}
    lev = pos.leverage or leverage_now
    units = pos.size if paper else pos.size * contract_value
    if not lev or not pos.entry_price:
        return {}
    return {"margin_usd": round(abs(units) * pos.entry_price / lev, 4), "margin_src": "estimate"}


def _prepare_exit(symbol, is_paper):
    """What a close needs from the network, read BEFORE the position row is locked: the contract
    value, the leverage setting, Delta's fee rates and the funding since the last booking (None if
    Delta can't be read). Returns None if there is no position."""
    with _begin() as conn:
        pre = conn.execute(select(positions).where(positions.c.symbol == symbol)).first()
    if not pre:
        return None
    contract_value = contracts.contract_value(symbol)
    paper = contracts.is_paper_position(pre.order_ids, default=bool(is_paper))
    now = db.now_utc()
    return {"pre": pre, "now": now, "contract_value": contract_value, "leverage_now": get_leverage(),
            "rates": delta_costs.futures_rates(symbol),
            "funding": delta_costs.position_funding(pre, paper, pre.size if paper else pre.size * contract_value, now)}


def _book_exit(conn, pos, close_size, exit_price, exit_reason, is_paper, ctx, exit_fee, take_profit):
    """Books `close_size` of the locked position `pos` as a trade row and the day's P&L. Returns
    (pnl, position values to update: the entry fee left, the funding booked up to)."""
    symbol = pos.symbol
    paper = contracts.is_paper_position(pos.order_ids, default=bool(is_paper))
    units = close_size if paper else close_size * ctx["contract_value"]
    direction = 1 if pos.side == "buy" else -1
    taker, maker = ctx["rates"]
    share = close_size / pos.size if pos.size else 1.0
    if pos.entry_fee is not None:
        entry_part = pos.entry_fee * share
        entry_src = pos.fee_src or "estimate"
    else:                                   # opened before entry fees were stored: Delta's taker rate
        entry_part, entry_src = abs(units) * pos.entry_price * taker, "estimate"
    if exit_fee is None:
        exit_fee = abs(units) * exit_price * (maker if exit_reason in delta_costs.TARGET_REASONS else taker)
        exit_src = "estimate"
    else:
        exit_src = "delta"
    fees = entry_part + exit_fee
    # Funding since the last booking, for the whole position: only if nobody booked in between.
    pre, funding, update = ctx["pre"], ctx["funding"], {}
    if funding is not None and (pos.funding_since != pre.funding_since or pos.size != pre.size):
        funding = None
    if funding is not None:
        update["funding_since"] = ctx["now"]
    pnl = units * (exit_price - pos.entry_price) * direction - fees + (funding or 0.0)
    conn.execute(trades.insert().values(
        symbol=symbol, side=pos.side, entry_price=pos.entry_price, stop_loss=pos.stop_loss,
        take_profit=take_profit, size=close_size, exit_price=exit_price, exit_reason=exit_reason,
        pnl=pnl, fees=fees, funding_usd=funding, fee_src="delta" if entry_src == exit_src == "delta" else "estimate",
        opened_at=pos.opened_at, closed_at=db.now_utc(), is_paper=paper,
        strategy=pos.strategy, **_part_margin(pos, paper, ctx["contract_value"], ctx["leverage_now"])))
    conn.execute(daily_pnl.update().where(daily_pnl.c.trade_date == _today())
                 .values(realized_pnl=daily_pnl.c.realized_pnl + pnl))
    if pos.entry_fee is not None:
        update["entry_fee"] = pos.entry_fee - entry_part
    return pnl, update


def partial_close(symbol, close_size, exit_price, exit_reason, is_paper, expected_targets_hit,
                  new_stop_loss=None, order_ids=None, exit_fee=None, count_target=True):
    """Closes `close_size` of an open position at `exit_price` (one transaction):
    books its P&L as a trade row, shrinks the position, sets targets_hit to
    expected_targets_hit + 1 and the stop to `new_stop_loss` (trailing).
    count_target=False (a part closed by hand, exit_manager.close_part):
    targets_hit stays as it is.
    P&L after fees (its share of the entry fee + `exit_fee`, the commission Delta
    charged on the exit order; left out, Delta's rate for the symbol) and with the
    funding paid / received since the last part closed (delta_costs.py).

    Compare-and-set on targets_hit: returns None (and changes nothing) if the
    position is gone or another caller already booked this target - so the
    scheduler and the price monitor can never double-book an exit. Closing
    the whole remaining size deletes the position."""
    ctx = _prepare_exit(symbol, is_paper)
    if ctx is None:
        return None
    with _begin() as conn:
        pos = conn.execute(select(positions).where(positions.c.symbol == symbol).with_for_update()).first()
        if not pos or (pos.targets_hit or 0) != expected_targets_hit:
            return None
        close_size = min(close_size, pos.size)
        if close_size <= 0:
            return None
        pnl, values = _book_exit(conn, pos, close_size, exit_price, exit_reason, is_paper, ctx, exit_fee,
                                 take_profit=exit_price)
        remaining = pos.size - close_size
        closed = remaining <= max(1e-12, abs(pos.size) * 1e-9)
        if closed:
            conn.execute(positions.delete().where(positions.c.symbol == symbol))
        else:
            values.update(size=remaining, targets_hit=expected_targets_hit + (1 if count_target else 0))
            if new_stop_loss is not None:
                values["stop_loss"] = new_stop_loss
            if order_ids is not None:
                values["order_ids"] = order_ids
            conn.execute(positions.update().where(positions.c.symbol == symbol).values(**values))
    _note_unbooked_funding(symbol, ctx, closed)
    return pnl


def update_position(symbol, **values):
    """Small field updates (e.g. live order ids after replacing the stop order)."""
    with _begin() as conn:
        return conn.execute(positions.update().where(positions.c.symbol == symbol).values(**values)).rowcount


def close_position(symbol, exit_price, exit_reason, is_paper, exit_fee=None):
    """Moves the position to the trade history and books its P&L - all in
    one transaction, so a crash can't leave it half-closed. P&L after fees (the
    entry fee left + `exit_fee`, the commission Delta charged on the closing order;
    left out, Delta's rate for the symbol) and with the funding paid / received
    since the last part closed (delta_costs.py).

    Paper vs live is taken from the position itself (order_ids carries
    "paper": true for paper entries); `is_paper` (the caller's current mode)
    is only the fallback for a position with no order ids. Live positions
    are stored in contracts, so their P&L is converted to underlying units
    with the product's contract_value - otherwise e.g. BTCUSD (0.001 BTC per
    contract) would be booked 1000x too large."""
    # Contract size, fee rates and funding are read before the transaction: they may hit the
    # network and must not run while the position row is locked.
    ctx = _prepare_exit(symbol, is_paper)
    if ctx is None:
        return None
    with _begin() as conn:
        pos = conn.execute(select(positions).where(positions.c.symbol == symbol).with_for_update()).first()
        if not pos:
            return None
        pnl, _ = _book_exit(conn, pos, pos.size, exit_price, exit_reason, is_paper, ctx, exit_fee,
                            take_profit=pos.take_profit)
        conn.execute(positions.delete().where(positions.c.symbol == symbol))
    _note_unbooked_funding(symbol, ctx, True)
    return pnl


def _note_unbooked_funding(symbol, ctx, closed):
    if closed and ctx["funding"] is None:
        app_logger.log_warning("risk", f"{symbol}: the position closed without its funding since "
                                       f"{(ctx['pre'].funding_since or ctx['pre'].opened_at):%Y-%m-%d %H:%M} UTC - "
                                       f"Delta couldn't be read (the trade's funding is left empty)",
                               {"symbol": symbol})


def count_open_positions(mode=None):
    """Open futures positions; with mode ('paper' / 'live') only the positions of that mode."""
    if mode is None:
        with _begin() as conn:
            return conn.execute(select(func.count()).select_from(positions)).scalar_one()
    paper = mode == "paper"
    with _begin() as conn:
        ids = conn.execute(select(positions.c.order_ids)).scalars().all()
    site_paper = get_mode() == "paper"
    return sum(1 for o in ids if contracts.is_paper_position(o, default=site_paper) == paper)


def total_paper_pnl():
    """All-time realized P&L of paper trades, futures and options, after
    option fees (paper equity = start + this)."""
    with _begin() as conn:
        futures = conn.execute(select(func.coalesce(func.sum(trades.c.pnl), 0.0))
                               .where(trades.c.is_paper.is_(True))).scalar_one() or 0.0
        options = conn.execute(select(func.coalesce(func.sum(option_fills.c.realized_pnl - option_fills.c.fee), 0.0))
                               .where(option_fills.c.mode == "paper")).scalar_one() or 0.0
    return futures + options


def paper_strategy_results():
    """[{name, trades, pnl}] of the settled paper trades the strategies keep in their own tables (not in
    total_paper_pnl). The paper balance = starting equity + total_paper_pnl + these."""
    done = ("expired", "take_profit", "stop_loss", "closed")
    ic, gc, dp, ai, tw, la, pp = (db.ic_trades, db.gc_trades, db.dp_trades, db.ai_trades, db.ts_trades,
                                  db.ls_trades, db.pp_trades)
    out = []
    with _begin() as conn:
        for label, t, extra in (("Iron condor", ic, None), ("Gold condor", gc, None),
                                ("DP Overnight", dp, dp.c.strategy == "overnight"),
                                ("DP Trend 21:30", dp, dp.c.strategy == "trend2130"),
                                ("Twin spreads", tw, None), ("Ladder spreads", la, None),
                                ("Price Action patterns", pp, None),
                                ("Ask AI options", ai, None)):
            q = select(func.count(), func.coalesce(func.sum(t.c.pnl_usd), 0.0)).where(
                t.c.status.in_(done), t.c.mode == "paper")
            n, pnl = conn.execute(q if extra is None else q.where(extra)).one()
            if n:
                out.append({"name": label, "trades": n, "pnl": round(float(pnl or 0), 2)})
    return out


# ---------------- Decision log ----------------
def log_decision(symbol, action, reason, details=None, strategy=None, bar_time=None):
    """strategy: price_action / smc (defaults to details["strategy"]);
    bar_time: the closed 1H bar decided on (str(bar["datetime"]), UTC) - with
    symbol + strategy it matches a live decision to the backtest's."""
    details = details or None
    if strategy is None and isinstance(details, dict):
        strategy = details.get("strategy")
    if bar_time is None and isinstance(details, dict):
        bar_time = details.get("bar_time")
    with _begin() as conn:
        conn.execute(decisions.insert().values(ts=db.now_utc(), symbol=symbol, action=action,
                                               reason=reason, details=details,
                                               strategy=strategy, bar_time=None if bar_time is None else str(bar_time)[:40]))


def bar_decided(symbol, strategy, bar_time):
    """True if the decision log already holds this strategy's decision on this
    closed bar (log_decision's strategy + bar_time), e.g. from before a restart."""
    with _begin() as conn:
        return conn.execute(select(decisions.c.id).where(
            decisions.c.symbol == symbol, decisions.c.bar_time == str(bar_time)[:40],
            decisions.c.strategy == strategy).limit(1)).first() is not None


def get_recent_decisions(limit=50):
    with _begin() as conn:
        rows = conn.execute(select(decisions).order_by(decisions.c.id.desc()).limit(limit)).all()
    out = []
    for r in rows:
        d = dict(r._mapping)
        d["ts"] = db.iso(d["ts"])
        out.append(d)
    return out


def get_recent_trades(limit=50):
    with _begin() as conn:
        rows = conn.execute(select(trades).order_by(trades.c.id.desc()).limit(limit)).all()
    return [_trade_dict(r) for r in rows]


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


def can_open_new_position(symbol, mode=None):
    """Returns (allowed: bool, reason: str). Centralizes every hard safety
    gate that must pass before the scheduler is allowed to open a new
    position - called unconditionally before every single entry attempt.
    mode ('paper' / 'live': the strategy's own mode, or the site-wide mode
    for manual trades; None = the site-wide mode): the max concurrent
    positions and the daily loss limit count only that mode, so paper trades
    never take the live slots or trip the live limit. One position per symbol
    counts both."""
    if get_open_position(symbol):
        return False, f"Already have an open position on {symbol}."

    cfg = get_config()
    if count_open_positions(mode) >= cfg["max_concurrent_positions"]:
        return False, (f"Max concurrent {mode + ' ' if mode else ''}positions reached "
                        f"({cfg['max_concurrent_positions']}).")

    tripped, info = is_daily_breaker_tripped(mode)
    if tripped:
        return False, breaker_text(info) + "."

    return True, "OK"
