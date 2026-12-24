"""
Shared strategy engine - ONE code path for backtests and live trading
=====================================================================
A strategy (strategy_pa.PriceAction, smc.SMC) only defines two things:

    plan(symbol, w1h, w4h)   -> trade plan as of the last bar of w1h (or None)
    signal(plan, bar)        -> (setup dict | None, rejected_by_filter: bool)

Everything else lives here and is used identically by the backtest and by
the live/paper scheduler, so the two can't drift apart:

  - Windows: the plan used to test 1H bar i is built from the 300 CLOSED 1H
    bars ending at bar i-1 and the 4H bars that had closed by then
    (prepare_window computes swings/EMAs/RSI/volume MA on that window only,
    so nothing from later bars can leak in - the fractal swing detector
    needs 2 bars after a swing, and those simply aren't there yet).
  - Entry: bar i touches the plan's entry level and passes the strategy's
    confirmation (backtest: fills at the level; live: checked once per
    newly closed 1H bar, filled at market - see live_signal).
  - Exits (trade_rules.py): 65% at T1 (stop -> entry), 25% at T2 (stop ->
    T1), rest at T3; the current stop is checked first within a bar; after
    MAX_HOLD_BARS (72 x 1H) the rest closes at the bar's close (TIME).
  - Accounting: one chronological equity curve across symbols, each trade
    risking RISK_PER_TRADE of current equity, sized by the stop distance.
"""
import os
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd

import analysis_store
import plan_cache
import trail_rules
from analyze import compute_rsi, compute_volume_ma, ema, find_swings
from fetch_data_range import DATA_BACKTEST_ROOT, fetch_range_for_backtest, to_unix
from trade_rules import (EXIT_REASONS, GST, TARGET_SPLITS, enforce_min_reward, stop_reason, trade_fees,
                         trailing_stop)

SYMBOLS = ["BTCUSD", "ETHUSD", "SOLUSD", "XAUTUSD", "SLVONUSD", "QQQBUSD", "NVDABUSD", "ANTBUSD", "GOOGLBUSD", "TSLABUSD", "MSFTBUSD", "AAPLBUSD", "AMZNBUSD", "METABUSD"]
TRAIL_WINDOW_1H = 300     # closed 1H bars in every analysis window
TRAIL_WINDOW_4H = 300     # closed 4H bars in every analysis window
MAX_HOLD_BARS = 72        # 1H bars (~3 days) before the rest of a trade closes (TIME)
START_CAPITAL = 1000.0
RISK_PER_TRADE = 0.05     # backtest: 5% of current equity per trade (live uses the Risk config)
VOLUME_MA_PERIOD = 20
H1 = pd.Timedelta(hours=1)
H4 = pd.Timedelta(hours=4)
D1 = pd.Timedelta(days=1)

# Backtest timeframes: the entry ("ltf") candles every strategy is replayed
# on, and the higher ("htf") candles that stand in for its 4H trend. "1h" is
# what live trading uses; the others are for comparison. A trade still open
# after MAX_HOLD_BARS candles of the entry timeframe closes (TIME).
TIMEFRAMES = {
    "15m": {"ltf": "15m", "htf": "1h", "htf_len": H1, "label": "15 minutes (trend: 1 hour)"},
    "1h": {"ltf": "1h", "htf": "4h", "htf_len": H4, "label": "1 hour (trend: 4 hours)"},
    "4h": {"ltf": "4h", "htf": "1d", "htf_len": D1, "label": "4 hours (trend: 1 day)"},
}
LIMIT_BARS = 3            # limit entries: the order waits this many candles for the price to come back
# 15m runs are ~4x slower (4x the candles): the app caps their date range.
MAX_DAYS = {"15m": 60, "1h": 800, "4h": 800}


def check_timeframe(timeframe, from_date, to_date):
    """None if the backtest may run, else why not (shown to the user)."""
    if timeframe not in TIMEFRAMES:
        return f"timeframe must be one of {', '.join(TIMEFRAMES)}"
    days = (pd.Timestamp(str(to_date)) - pd.Timestamp(str(from_date))).days
    if days > MAX_DAYS[timeframe]:
        return f"{timeframe} backtests cover at most {MAX_DAYS[timeframe]} days - pick a shorter range"
    return None


def per_hour(summary, timeframe):
    """summarize() counts candles; turn 'hours to win' into real hours."""
    hours = TIMEFRAMES[timeframe]["htf_len"] / pd.Timedelta(hours=1) / {"15m": 4, "1h": 4, "4h": 6}[timeframe]
    if hours == 1:
        return summary
    if summary.get("avg_hours_to_win") is not None:
        summary["avg_hours_to_win"] = round(summary["avg_hours_to_win"] * hours, 1)
    for st in (summary.get("by_symbol") or {}).values():
        if st.get("avg_bars_to_win") is not None:
            st["avg_bars_to_win"] = round(st["avg_bars_to_win"] * hours, 1)
    return summary


# ---------------------------------------------------------------- windows
def _rsi(close, period=14):
    """NumPy twin of analyze.compute_rsi (Wilder EWM, adjust=False,
    min_periods=period, NaN -> 50) - same numbers, much less overhead."""
    n = len(close)
    out = np.full(n, 50.0)
    if n < 2:
        return out
    delta = np.diff(close)
    gain, loss = np.clip(delta, 0, None), np.clip(-delta, 0, None)
    a = 1.0 / period
    ag, al = gain[0], loss[0]
    for k in range(len(delta)):
        if k:
            ag = (1 - a) * ag + a * gain[k]
            al = (1 - a) * al + a * loss[k]
        if k + 1 >= period and al != 0:
            out[k + 1] = 100 - 100 / (1 + ag / al)
    return out


def prepare_window(df):
    """Swing points, EMA20/50, RSI14 and the volume MA computed on THIS window
    only (so a window ending at bar i knows nothing about bar i+1)."""
    df = find_swings(df.reset_index(drop=True))
    close = df["close"]
    df["ema20"] = ema(close, 20)
    df["ema50"] = ema(close, 50)
    df["rsi14"] = _rsi(close.to_numpy(dtype=float), 14)
    df["vol_ma"] = compute_volume_ma(df["volume"], period=VOLUME_MA_PERIOD)
    return df


def prepare_15m(df_15m):
    """15-minute candles with the indicators an entry confirmation reads (RSI14,
    EMA20/50, volume MA), computed on the whole available 15m history - Wilder
    RSI and the EMAs converge within a few hundred bars, so live (which keeps
    a few days of 15m history) gets the same values. Returns {hour (UTC
    Timestamp): [15m bar dicts in time order]}."""
    df = df_15m.sort_values("datetime").reset_index(drop=True).copy()
    close = df["close"]
    df["ema20"] = ema(close, 20)
    df["ema50"] = ema(close, 50)
    df["rsi14"] = _rsi(close.to_numpy(dtype=float), 14)
    df["vol_ma"] = compute_volume_ma(df["volume"], period=VOLUME_MA_PERIOD)
    hours = pd.to_datetime(df["datetime"], utc=True).dt.floor("h")
    out = {}
    for h, row in zip(hours, df.to_dict("records")):
        out.setdefault(h, []).append(row)
    return out


def confirmed_4h(df_4h, as_of, htf_len=H4):
    """4H bars that had fully closed by `as_of` (a 1H bar's open time - the
    same convention the backtest has always used). The 4H history is sorted,
    so this is the prefix of bars whose close <= as_of (binary search)."""
    closes = df_4h["datetime"] + htf_len
    return df_4h.iloc[:int(closes.searchsorted(as_of, side="right"))]


def closed_only(df, bar, now=None):
    """Drops the still-forming last candle (exchange history includes it)."""
    now = pd.Timestamp(now or datetime.now(timezone.utc))
    if now.tzinfo is None:
        now = now.tz_localize("UTC")
    dt = df["datetime"]
    if dt.dt.tz is None:
        dt = dt.dt.tz_localize("UTC")
    return df[(dt + bar) <= now].reset_index(drop=True)


class _Windows:
    """Prepared windows ending at each 1H bar, with the 4H window cached."""

    def __init__(self, df_1h, df_4h, htf_len=H4):
        self.df_1h = df_1h.reset_index(drop=True)
        self.df_4h = df_4h.reset_index(drop=True)
        self.htf_len = htf_len          # length of one higher-timeframe candle (4H unless testing other timeframes)
        self._k4, self._w4 = None, None

    def h1(self, i):
        return prepare_window(self.df_1h.iloc[max(0, i - TRAIL_WINDOW_1H + 1):i + 1])

    def h4(self, as_of):
        conf = confirmed_4h(self.df_4h, as_of, self.htf_len)
        key = len(conf)
        if key != self._k4:
            self._k4 = key
            self._w4 = prepare_window(conf.tail(TRAIL_WINDOW_4H)) if key else None
        return self._w4


def plan_at(strategy, symbol, windows, i, prepared_h1=None):
    """Plan for testing bar i+1: built from the window ending at bar i."""
    w1 = prepared_h1 if prepared_h1 is not None else windows.h1(i)
    w4 = windows.h4(windows.df_1h.iloc[i]["datetime"])
    if w4 is None or len(w1) < 10 or len(w4) < 10:
        return None
    try:
        return strategy.plan(symbol, w1, w4)
    except Exception:
        return None


def bars_and_plans(strategy, symbol, df_1h, df_4h, start=None, stop=None, timeframe="1h"):
    """{i: (prepared bar i, plan for testing bar i+1)} for 1H bars [start, stop)
    - the slow part of every backtest. Served from plan_cache when the exact
    same windows were analysed before by the same strategy code/settings;
    computed (and cached) otherwise. Identical results either way."""
    htf_len = TIMEFRAMES[timeframe]["htf_len"]
    win = _Windows(df_1h, df_4h, htf_len)
    n = len(win.df_1h)
    start = min(TRAIL_WINDOW_1H, n - 1) if start is None else start
    stop = n if stop is None else stop
    store = keys = None
    if plan_cache.enabled():
        store = plan_cache.Store(strategy, symbol, timeframe)
        keys = plan_cache.WindowKeys(win.df_1h, win.df_4h, TRAIL_WINDOW_1H, TRAIL_WINDOW_4H, htf_len=htf_len)
    out = {}
    for i in range(start, stop):
        if store is not None:
            month, key = keys.month(i), keys.key(i)
            hit = store.get(month, key)
            if hit is not None:
                out[i] = hit
                continue
        prepared = win.h1(i)
        value = (prepared.iloc[-1], plan_at(strategy, symbol, win, i, prepared_h1=prepared))
        out[i] = value
        if store is not None:
            store.put(month, key, value)
    if store is not None:
        store.save()
    return out


def _load_pair(data_dir, symbol, timeframe="1h"):
    """(entry-timeframe candles, higher-timeframe candles) saved for a run."""
    tf = TIMEFRAMES[timeframe]
    return (pd.read_csv(os.path.join(data_dir, f"{symbol}_{tf['ltf']}.csv"), parse_dates=["datetime"]),
            pd.read_csv(os.path.join(data_dir, f"{symbol}_{tf['htf']}.csv"), parse_dates=["datetime"]))


def _warm_job(job):
    strategy, symbol, data_dir, start, stop, timeframe = job
    df_1h, df_4h = _load_pair(data_dir, symbol, timeframe)
    bars_and_plans(strategy, symbol, df_1h, df_4h, start, stop, timeframe=timeframe)
    return symbol


def low_priority():
    """Backtest worker processes give way to the live server (Linux)."""
    if hasattr(os, "nice"):
        os.nice(10)


def warm_cache(strategies, symbols, data_dir, workers=None, timeframe="1h"):
    """First-time speed-up: analyses every symbol's months in parallel (whole
    months per job, so jobs never share a cache file), filling plan_cache, so
    the per-symbol simulations that follow only replay trades. Skipped when the
    cache is off or there are no spare cores."""
    workers = workers or os.cpu_count() or 1
    if not plan_cache.enabled() or workers <= 1:
        return
    jobs = []
    for symbol in symbols:
        p = os.path.join(data_dir, f"{symbol}_{TIMEFRAMES[timeframe]['ltf']}.csv")
        if not os.path.exists(p):
            continue
        t = pd.to_datetime(pd.read_csv(p, usecols=["datetime"])["datetime"], utc=True)
        n = len(t)
        first = min(TRAIL_WINDOW_1H, n - 1)
        if n <= first:
            continue
        months = t.dt.strftime("%Y-%m").to_numpy()
        bounds = [first] + [i for i in range(first + 1, n) if months[i] != months[i - 1]] + [n]
        for strategy in strategies:
            for a, b in zip(bounds[:-1], bounds[1:]):
                jobs.append((strategy, symbol, data_dir, a, b, timeframe))
    if len(jobs) <= len(symbols) * len(strategies):
        return                                   # one job per symbol anyway: nothing to gain
    try:
        with ProcessPoolExecutor(max_workers=min(workers, len(jobs)), initializer=low_priority) as pool:
            list(pool.map(_warm_job, jobs))
    except Exception:
        pass                                     # the simulations will compute what's missing


# ---------------------------------------------------------------- entry fill
# Minimum stop distance (% of the price): fees are charged on the position
# size, and a tight stop means a big position, so below this the fees eat the
# trade - it is skipped. Live and the backtests pass the risk config's
# min_stop_pct; MIN_STOP_PCT is the fallback when a caller passes none.
MIN_STOP_PCT = 0.0


def market_entry(setup, price, min_stop_pct=None):
    """THE entry fill, shared by the backtest and live trading so both enter
    at the same price by construction: a signal is only known when its 1H bar
    CLOSES (confirmation), so the trade is opened at market right then - live
    at the mark price, the backtest at that bar's close. No entry if the price
    is already past the stop or T1; otherwise T1 >= 1.5x the stop distance is
    re-applied at the fill price. Returns (setup at the fill price, None) or
    (None, why not)."""
    buy = setup["side"] == "BUY"
    sl, t1 = setup["sl"], setup["t1"]
    if not ((sl < price < t1) if buy else (t1 < price < sl)):
        return None, f"price {price:g} is already past the stop {sl:g} / T1 {t1:g} - no entry."
    floor = MIN_STOP_PCT if min_stop_pct is None else min_stop_pct
    if floor and abs(price - sl) / price * 100 < floor:
        return None, (f"stop only {abs(price - sl) / price * 100:.2f}% away (minimum {floor:g}%) - "
                      "too tight, fees would eat the trade.")
    # A strategy may set its own minimum T1 (setup["min_t1_r"], e.g. the
    # Breakout strategy's quick first target); everything else keeps 1.5R.
    t1, t2, t3, moved = enforce_min_reward("buy" if buy else "sell", price, sl, t1, setup["t2"], setup["t3"],
                                           **({"min_r": setup["min_t1_r"]} if setup.get("min_t1_r") else {}))
    return {**setup, "signal_level": setup["entry_price"], "entry_price": float(price),
            "t1": t1, "t2": t2, "t3": t3, "targets_moved": moved}, None


# ---------------------------------------------------------------- exits
def _exit_part(trade, reason, price, fraction, when):
    if fraction <= 1e-12:
        return
    trade["exits"].append({"reason": reason, "price": price, "fraction": round(fraction, 6), "time": str(when)})
    trade["remaining"] = max(0.0, trade["remaining"] - fraction)


def _finish(trade, when, bars_held, still_open=False):
    """exit_price = size-weighted average of the parts; exit_reason = furthest
    target reached (T1/T2/T3), else how it ended (SL / TIME / OPEN)."""
    total = sum(e["fraction"] for e in trade["exits"]) or 1.0
    trade["exit_price"] = sum(e["price"] * e["fraction"] for e in trade["exits"]) / total
    trade["exit_time"] = str(when)
    trade["bars_held"] = bars_held
    hit = trade["targets_hit"]
    trade["exit_reason"] = "OPEN" if still_open else (EXIT_REASONS[hit - 1] if hit else trade["exits"][-1]["reason"])
    trade["final_exit"] = trade["exits"][-1]["reason"]
    trade["final_sl"] = trade.pop("current_sl")
    trade.pop("remaining", None)


def lock_stop(side_buy, entry, initial_sl, lock, current_stop, best_price):
    """Profit lock (strategy option): once the best price since entry is
    lock["trigger_r"] x the initial risk in profit, the stop moves to entry +
    lock["lock_r"] x risk (never loosens). Shared by the backtest and the exit
    manager. Returns the (possibly unchanged) stop."""
    if not lock:
        return current_stop
    risk = abs(entry - initial_sl)
    gained = (best_price - entry) / risk if side_buy else (entry - best_price) / risk
    if risk <= 0 or gained < lock["trigger_r"]:
        return current_stop
    new = entry + lock["lock_r"] * risk if side_buy else entry - lock["lock_r"] * risk
    return max(current_stop, new) if side_buy else min(current_stop, new)


GAP_FILLS = True   # a stop gapped past fills at the bar's open (False: at the stop, the old model; for comparisons)


def step_exits(trade, bar, i, now, hold_bars=MAX_HOLD_BARS, trail=None):
    """Applies one 1H bar to an open backtest trade. True when it's done.
    trail: (close, ATR(14)) of the strategy candle that closes with this bar, for a trade with the optional
    trailing stop-loss (trade["trail_atr"], trail_rules.py): after T1 the stop moves to close -/+ trail_atr x ATR
    at that close when tighter, in force from the next bar (live: exit_manager._atr_trail at the same close).
    The stop is checked first (conservative); a profit lock reached in this bar
    takes effect from the next bar. A bar that OPENS past the stop fills it at
    the open (a stop-market order fills at the market after a gap); if that
    fill is past the trade's liquidation price (trade["liq_price"], set when
    the backtest knows the leverage) the trade is LIQUIDATED at the bankruptcy
    price instead (trade["bankruptcy_price"]: the whole margin lost)."""
    up = trade["side"] == "BUY"
    bars_held = i - trade["entry_bar"]
    stop = trade["current_sl"]
    if (bar["low"] <= stop) if up else (bar["high"] >= stop):
        locked = trade["targets_hit"] == 0 and trade.get("profit_lock") and stop != trade["sl"]
        opened = float(bar["open"])
        fill = opened if GAP_FILLS and ((opened < stop) if up else (opened > stop)) else stop
        liq = trade.get("liq_price")
        if liq is not None and ((fill <= liq) if up else (fill >= liq)):
            _exit_part(trade, "LIQUIDATED", trade["bankruptcy_price"], trade["remaining"], now)
        else:
            if fill != stop:
                trade["gap_fill"] = True
            trailed = trade.get("trail_stop") is not None and stop == trade["trail_stop"]
            _exit_part(trade, "LOCK_STOP" if locked else stop_reason(trade["targets_hit"], trailed), fill,
                       trade["remaining"], now)
    else:
        levels = (trade["t1"], trade["t2"], trade["t3"])
        while trade["remaining"] > 1e-12 and trade["targets_hit"] < 3:
            k = trade["targets_hit"]
            if not ((bar["high"] >= levels[k]) if up else (bar["low"] <= levels[k])):
                break
            part = TARGET_SPLITS[k] if k < 2 else trade["remaining"]
            _exit_part(trade, EXIT_REASONS[k], levels[k], min(part, trade["remaining"]), now)
            trade["targets_hit"] = k + 1
            trade["current_sl"] = trailing_stop("buy" if up else "sell", k + 1, trade["entry_price"], levels[0],
                                                trade["current_sl"])
        if trade.get("profit_lock") and trade["targets_hit"] == 0 and trade["remaining"] > 1e-12:
            trade["current_sl"] = lock_stop(up, trade["entry_price"], trade["sl"], trade["profit_lock"],
                                            trade["current_sl"], bar["high"] if up else bar["low"])
        if trail is not None and trade.get("trail_atr") and 1 <= trade["targets_hit"] < 3 \
                and trade["remaining"] > 1e-12:
            new = trail_rules.atr_stop(up, trail[0], trail[1], trade["current_sl"], trade["trail_atr"])
            if new != trade["current_sl"]:
                trade["current_sl"] = trade["trail_stop"] = new
                trade["trail_moves"] = trade.get("trail_moves", 0) + 1
    if trade["remaining"] > 1e-12 and bars_held >= hold_bars:
        _exit_part(trade, "TIME", bar["close"], trade["remaining"], now)
    if trade["remaining"] <= 1e-12:
        _finish(trade, now, bars_held)
        return True
    return False


# ---------------------------------------------------------------- simulation
def decide(strategy, plan, bar):
    """THE per-bar decision, shared by the backtest (simulate_symbol) and live
    trading (trading_scheduler via live_signal), so both decide - and word the
    decision - identically by construction.

    Returns {"action": "ENTRY" | "NO_SIGNAL" | "NO_PLAN", "kind": "entry" |
    "filtered" | "no_touch" | "no_plan", "bar_time", "bias", "setup",
    "rejected", "reason"}. bar_time is the closed bar's OPEN time in UTC as
    str(bar["datetime"]) - the live/backtest match key with symbol + strategy.
    """
    bar_time = str(bar["datetime"])
    if plan is None:
        return {"action": "NO_PLAN", "kind": "no_plan", "bar_time": bar_time, "bias": None, "setup": None,
                "rejected": False, "reason": f"[{strategy.label}] {bar_time}: not enough history for a plan yet."}
    setup, rejected = strategy.signal(plan, bar)
    bias = plan.get("bias")
    if setup:
        return {"action": "ENTRY", "kind": "entry", "bar_time": bar_time, "bias": bias, "setup": setup,
                "rejected": False,
                "reason": (f"[{strategy.label}] {bar_time}: {setup['side']} signal @ {setup['entry_price']:g} "
                           f"(SL {setup['sl']:g}, T1 {setup['t1']:g}) ({bias}).")}
    why = ("touched the level but failed the confirmation filters" if rejected
           else "no level touch on the closed bar")
    return {"action": "NO_SIGNAL", "kind": "filtered" if rejected else "no_touch", "bar_time": bar_time,
            "bias": bias, "setup": None, "rejected": bool(rejected),
            "reason": f"[{strategy.label}] {bar_time}: {why} ({bias})."}


M15 = pd.Timedelta(minutes=15)


def cooldown_reason(strategy, bar_time, until):
    return (f"[{strategy.label}] {bar_time}: paused after {strategy.cooldown[0]} losses in a row - "
            f"no new entries until {until}.")


def cooldown_until(strategy, closed):
    """closed: this strategy's finished trades on one symbol, oldest first,
    as (exit_reason, exit_time). Returns the time the pause ends, or None.
    A pause starts when the last `n` trades were all stop-outs ("SL")."""
    rule = getattr(strategy, "cooldown", None)
    if not rule:
        return None
    n, hours = rule
    streak = 0
    until = None
    for reason, when in closed:
        streak = streak + 1 if reason == "SL" else 0
        if streak >= n:
            until = pd.Timestamp(when) + pd.Timedelta(hours=hours)
            streak = 0
    return until


def simulate_symbol(strategy, symbol, df_1h, df_4h, df_15m=None, timeframe="1h", entry="market", min_stop_pct=None,
                    trail_atr=None):
    """Walk-forward replay of one symbol. Returns (trades, rejected_by_filters,
    decisions): decisions has one row per evaluated bar (decide()) plus one per
    partial/final exit, worded like the live decision log.

    timeframe: "1h" (live: 1H entries, 4H trend), "15m" (15m + 1H) or "4h"
    (4H + 1D) - df_1h / df_4h then hold that pair. entry: "market" (live: at
    the confirming candle's close) or "limit" (research: a limit order at the
    signal level - setup["limit_price"], else its entry level - that fills if
    the price comes back to it within LIMIT_BARS candles; maker fee).
    trail_atr: the optional trailing stop-loss (trail_rules.py), the ATR multiple, None = off: after T1 the stop
    follows trail_atr x ATR(14) of the bars (1H; 4H for "4h") at each bar close."""
    if hasattr(strategy, "set_ltf"):
        strategy.set_ltf(df_15m)
    win = _Windows(df_1h, df_4h, TIMEFRAMES[timeframe]["htf_len"])
    n = len(win.df_1h)
    trades, rejected, decisions = [], 0, []
    open_trade, plan = None, None
    pending = None                      # limit entries: {"setup", "limit", "until"}
    pause_until = None
    analysed = bars_and_plans(strategy, symbol, df_1h, df_4h, timeframe=timeframe)
    # 15-minute entries (strategy.entry_tf == "15m"): the same plan is tested on
    # each 15m candle of the hour; entry at the first confirmed candle's close.
    by_hour = (prepare_15m(df_15m) if timeframe == "1h" and getattr(strategy, "entry_tf", "1h") == "15m"
               and df_15m is not None else None)
    atrs = trail_rules.atr_of(win.df_1h) if trail_atr else None

    def trail_at(i):
        """(close, ATR) of bar i for the trailing stop (None when off)."""
        return (float(win.df_1h["close"].iloc[i]), atrs[i]) if atrs is not None else None

    def opened(setup, when, i, order="market"):
        t = {"symbol": symbol, "strategy": strategy.name, "entry_time": str(when), "entry_bar": i, **setup,
             "current_sl": setup["sl"], "remaining": 1.0, "targets_hit": 0, "exits": [], "entry_order": order}
        if trail_atr:
            t["trail_atr"] = float(trail_atr)
        return t

    def closed_now():
        nonlocal open_trade, pause_until
        trades.append(open_trade)
        open_trade = None
        pause_until = cooldown_until(strategy, [(t["exit_reason"], t["exit_time"]) for t in trades])

    for i in range(min(TRAIL_WINDOW_1H, n - 1), n):
        bar, next_plan = analysed[i]
        now = bar["datetime"]
        if open_trade is not None:
            before = len(open_trade["exits"])
            closed = step_exits(open_trade, bar, i, now, trail=trail_at(i))
            for ex in open_trade["exits"][before:]:
                decisions.append({"bar_time": str(now), "symbol": symbol, "strategy": strategy.name,
                                  "action": f"CLOSE_{ex['reason']}", "side": open_trade["side"], "price": ex["price"],
                                  "reason": (f"[{strategy.label}] {now}: {ex['reason']} - closed "
                                             f"{ex['fraction'] * 100:.0f}% @ {ex['price']:g}.")})
            if closed:
                closed_now()
        elif pending is not None:
            st, lim = pending["setup"], pending["limit"]
            buy = st["side"] == "BUY"
            if (bar["low"] <= st["sl"]) if buy else (bar["high"] >= st["sl"]):
                if (bar["low"] <= lim) if buy else (bar["high"] >= lim):
                    # filled and stopped in the same candle (conservative)
                    filled, _ = market_entry(st, lim, min_stop_pct)
                    if filled:
                        open_trade = opened(filled, now, i, "limit")
                        _exit_part(open_trade, "SL", filled["sl"], 1.0, now)
                        _finish(open_trade, now, 0)
                        closed_now()
                pending = None
            elif (bar["low"] <= lim) if buy else (bar["high"] >= lim):
                filled, why_not = market_entry(st, lim, min_stop_pct)
                pending = None
                if filled:
                    open_trade = opened(filled, now, i, "limit")
                    decisions.append({"bar_time": str(now), "symbol": symbol, "strategy": strategy.name,
                                      "action": "ENTRY", "side": filled["side"], "price": lim,
                                      "reason": f"[{strategy.label}] {now}: limit order filled @ {lim:g}."})
            elif i >= pending["until"]:
                pending = None          # the price never came back: cancelled
        elif plan is not None and pause_until is not None and pd.Timestamp(now) < pause_until:
            decisions.append({"bar_time": str(now), "symbol": symbol, "strategy": strategy.name,
                              "action": "NO_SIGNAL", "side": None, "price": float(bar["close"]),
                              "reason": cooldown_reason(strategy, str(now), pause_until)})
        elif plan is not None:
            subs = None
            if by_hour is not None:
                t_h = pd.Timestamp(now)
                t_h = t_h.tz_localize("UTC") if t_h.tzinfo is None else t_h.tz_convert("UTC")
                subs = by_hour.get(t_h)
            for sub in (subs or [bar]):          # 15m candles of this hour, or the bar itself
                d = decide(strategy, plan, sub)
                rejected += int(d["rejected"])
                setup = d["setup"]
                action, reason = d["action"], d["reason"]
                if setup and entry == "limit" and subs is None:
                    lim = float(setup.get("limit_price", setup["entry_price"]))
                    pending = {"setup": setup, "limit": lim, "until": i + LIMIT_BARS}
                    decisions.append({"bar_time": d["bar_time"], "symbol": symbol, "strategy": strategy.name,
                                      "action": "LIMIT", "side": setup["side"], "price": lim,
                                      "reason": f"{reason} Limit order @ {lim:g} for {LIMIT_BARS} candles."})
                    break
                if setup:   # filled like live: at market when the confirming candle closes
                    setup, why_not = market_entry(setup, float(sub["close"]), min_stop_pct)
                    if setup is None:
                        action = "SKIP"
                        reason = f"[{strategy.label}] {d['bar_time']}: signal on the closed bar, but {why_not}"
                if subs is None or setup or sub is subs[-1]:
                    decisions.append({"bar_time": d["bar_time"], "symbol": symbol, "strategy": strategy.name,
                                      "action": action, "side": setup["side"] if setup else None,
                                      "price": setup["entry_price"] if setup else float(sub["close"]),
                                      "reason": reason})
                if setup:
                    open_trade = opened(setup, sub["datetime"], i)
                    if subs is not None:            # rest of the entry hour on its 15m candles
                        for later in subs[subs.index(sub) + 1:]:
                            if step_exits(open_trade, later, i, later["datetime"],
                                          trail=trail_at(i) if later is subs[-1] else None):
                                closed_now()
                                break
                    break
        plan = next_plan
    if open_trade is not None and n:
        last = win.df_1h.iloc[n - 1]
        _exit_part(open_trade, "OPEN", float(last["close"]), open_trade["remaining"], last["datetime"])
        _finish(open_trade, last["datetime"], n - 1 - open_trade["entry_bar"], still_open=True)
        trades.append(open_trade)
    return trades, rejected, decisions


def load_ltf(data_dir, symbol):
    p = os.path.join(data_dir, f"{symbol}_15m.csv")
    return pd.read_csv(p, parse_dates=["datetime"]) if os.path.exists(p) else None


def _simulate_job(job):
    strategy, symbol, data_dir, timeframe, entry, min_stop_pct, trail_atr = job
    try:
        df_1h, df_4h = _load_pair(data_dir, symbol, timeframe)
    except FileNotFoundError:
        return [], 0, []
    if len(df_1h) < 50 or len(df_4h) < 20:
        return [], 0, []
    df_15m = (load_ltf(data_dir, symbol) if timeframe == "1h" and getattr(strategy, "needs_ltf", False) else None)
    return simulate_symbol(strategy, symbol, df_1h, df_4h, df_15m, timeframe=timeframe, entry=entry,
                           min_stop_pct=min_stop_pct, trail_atr=trail_atr)


def _pct(rate):
    return f"{rate * 100:.3f}".rstrip("0").rstrip(".") + "%"


def fees_note(limit, symbols):
    """The fee line of a backtest report: each symbol's Delta taker / maker rates, plus GST."""
    import delta_costs
    groups = {}
    for s in symbols:
        groups.setdefault(delta_costs.listed_futures_rates(s), []).append(s)
    rates = "; ".join(f"{', '.join(syms)}: {_pct(t)} taker, {_pct(m)} maker"
                      for (t, m), syms in sorted(groups.items(), reverse=True)) or "none"
    how = ("maker on limit entries and target exits, taker on stops and time exits" if limit else
           "taker on entries, stops and time exits, maker on target exits")
    return (f"P&L after fees at Delta Exchange's rates for each symbol plus {GST:.0%} GST ({how}; no funding)"
            f" - {rates}.")


def run_backtest(strategy, from_date, to_date, run_id=None, timeframe="1h", entry="market", trail="saved"):
    """Fetches history, simulates every symbol, applies compounding sizing and
    stores the run (analysis_store). Returns (summary, trades, equity_curve, dir).
    timeframe: "1h" (live) / "15m" / "4h" - see TIMEFRAMES. entry: "market"
    (live) or "limit" (research). trail: the optional trailing stop-loss - "saved" = the strategy's setting
    (Settings -> Risk management, as live), True / False = on (1 x ATR) / off, or an ATR multiple."""
    if timeframe not in TIMEFRAMES:
        raise ValueError(f"timeframe must be one of {list(TIMEFRAMES)}")
    if run_id is None:
        tag = "" if timeframe == "1h" else f"{timeframe}_"
        run_id = f"{strategy.run_prefix}{tag}{from_date}_{to_date}_{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}"
    data_dir = fetch_range_for_backtest(from_date, to_date, run_id,
                                        with_15m=timeframe == "1h" and getattr(strategy, "needs_ltf", False),
                                        timeframe=timeframe)
    from_unix = to_unix(from_date)
    plan_cache.prune()
    warm_cache([strategy], SYMBOLS, data_dir, timeframe=timeframe)

    all_trades, rejected = [], 0
    try:                                  # the live minimum stop distance (risk config), so backtests match live
        import risk_manager as rm
        min_stop = float(rm.get_config().get("min_stop_pct") or 0)
    except Exception:
        min_stop = 0.0
    if trail == "saved":
        trail_atr = trail_rules.futures_trail(strategy.name)[0]
    elif trail is True:
        trail_atr = trail_rules.ATR_X
    else:
        trail_atr = float(trail) if trail else None
    jobs = [(strategy, symbol, data_dir, timeframe, entry, min_stop, trail_atr) for symbol in SYMBOLS]
    workers = max(1, min(len(jobs), os.cpu_count() or 1))
    results = None
    if workers > 1:
        try:  # symbols are independent -> one process each (CPU-bound pandas work)
            with ProcessPoolExecutor(max_workers=workers, initializer=low_priority) as pool:
                results = list(pool.map(_simulate_job, jobs))
        except Exception:
            results = None  # e.g. no process support in this environment -> run serially
    if results is None:
        results = [_simulate_job(j) for j in jobs]
    all_decisions = []
    to_unix_end = to_unix(to_date, end_of_day=True)
    for trades, r, decisions in results:
        rejected += r
        # Only trades that ENTERED inside [from_date, to_date] (the rest is warm-up).
        all_trades += [t for t in trades if pd.Timestamp(t["entry_time"]).timestamp() >= from_unix]
        all_decisions += [d for d in decisions
                          if from_unix <= pd.Timestamp(d["bar_time"]).timestamp() <= to_unix_end]
    all_decisions.sort(key=lambda d: (d["bar_time"], d["symbol"]))
    all_trades.sort(key=lambda t: t["entry_time"])

    equity, peak, max_dd = START_CAPITAL, START_CAPITAL, 0.0
    curve = [{"time": from_date, "equity": equity}]
    for t in all_trades:
        risk_amount = equity * RISK_PER_TRADE
        stop_distance = abs(t["entry_price"] - t["sl"])
        if stop_distance <= 0:
            continue
        size = risk_amount / stop_distance
        direction = 1 if t["side"] == "BUY" else -1
        fees = trade_fees(size, t["entry_price"], t["exits"], symbol=t.get("symbol"),
                          limit_entry=t.get("entry_order") == "limit")
        pnl = size * (t["exit_price"] - t["entry_price"]) * direction - fees      # after fees
        before = equity
        equity += pnl
        peak = max(peak, equity)
        max_dd = max(max_dd, (peak - equity) / peak * 100 if peak > 0 else 0)
        t.update({"risk_amount": round(risk_amount, 2), "position_size": size, "pnl": round(pnl, 2),
                  "fees": round(fees, 2),
                  "equity_before": round(before, 2), "equity_after": round(equity, 2),
                  "r_multiple": round(pnl / risk_amount, 2) if risk_amount else 0})
        curve.append({"time": t["exit_time"], "equity": round(equity, 2)})

    summary = per_hour(summarize(strategy, all_trades, equity, max_dd), timeframe)
    summary.update({"run_id": run_id, "from_date": from_date, "to_date": to_date,
                    "timeframe": timeframe, "timeframe_label": TIMEFRAMES[timeframe]["label"], "entry_type": entry,
                    "min_stop_pct": min_stop,
                    "trailing_sl": ({"atr_x": trail_atr, "atr_n": trail_rules.ATR_N,
                                     "trail_stops": sum(1 for t in all_trades if t.get("final_exit") == "TRAIL_STOP"),
                                     "moves": sum(t.get("trail_moves", 0) for t in all_trades)}
                                    if trail_atr else None),
                    "signals_rejected_by_filters": rejected,
                    "total_fees": round(sum(t.get("fees", 0) for t in all_trades), 2),
                    "fees_note": fees_note(entry == "limit", sorted({t.get("symbol") for t in all_trades if t.get("symbol")}))})
    summary["decisions_logged"] = len(all_decisions)
    analysis_store.save_backtest(summary, all_trades, curve, decisions=all_decisions)
    return summary, all_trades, curve, os.path.join(DATA_BACKTEST_ROOT, run_id)


def _stats(trades):
    # reached at least T1, or stopped out in profit by a profit lock
    wins = [t for t in trades if t["exit_reason"] in EXIT_REASONS or t["exit_reason"] == "LOCK_STOP"]
    losses = [t for t in trades if t["exit_reason"] == "SL"]
    decisive = len(wins) + len(losses)
    return wins, losses, (len(wins) / decisive * 100) if decisive else 0.0


def summarize(strategy, trades, equity, max_dd):
    wins, losses, win_rate = _stats(trades)
    by_symbol = {}
    for symbol in SYMBOLS:
        st = [t for t in trades if t["symbol"] == symbol]
        sw, sl, swr = _stats(st)
        by_symbol[symbol] = {
            "trades": len(st), "wins": len(sw), "losses": len(sl), "time_exits": len(st) - len(sw) - len(sl),
            "win_rate": round(swr, 1), "total_pnl": round(sum(t.get("pnl", 0) for t in st), 2),
            "avg_bars_to_win": round(float(np.mean([t["bars_held"] for t in sw])), 1) if sw else None,
        }
    by_tier = {}
    for tier in strategy.tiers:
        tt = [t for t in trades if t.get("confluence_tier") == tier]
        tw, tl, twr = _stats(tt)
        by_tier[tier] = {"trades": len(tt), "wins": len(tw), "losses": len(tl), "win_rate": round(twr, 1)}
    avg_win_bars = round(float(np.mean([t["bars_held"] for t in wins])), 1) if wins else None
    gross_win = sum(t["pnl"] for t in trades if t.get("pnl", 0) > 0)
    gross_loss = sum(-t["pnl"] for t in trades if t.get("pnl", 0) < 0)
    return {
        "strategy": strategy.name, "strategy_label": strategy.label,
        "start_capital": START_CAPITAL, "risk_per_trade_pct": RISK_PER_TRADE * 100,
        "final_equity": round(equity, 2),
        "total_return_pct": round((equity - START_CAPITAL) / START_CAPITAL * 100, 2),
        "total_trades": len(trades), "wins": len(wins), "losses": len(losses),
        "time_exits": len([t for t in trades if t["exit_reason"] == "TIME"]),
        "open_trades": len([t for t in trades if t["exit_reason"] == "OPEN"]),
        "win_rate_pct": round(win_rate, 1), "max_drawdown_pct": round(max_dd, 2),
        "avg_bars_to_win_1h": avg_win_bars, "avg_hours_to_win": avg_win_bars,
        "profit_factor": round(gross_win / gross_loss, 2) if gross_loss else None,
        "expectancy_r_per_trade": round(sum(t.get("r_multiple", 0) for t in trades) / len(trades), 3) if trades else 0.0,
        "by_symbol": by_symbol, "by_confluence_tier": by_tier, "max_hold_bars": MAX_HOLD_BARS,
        **strategy.summary_flags(),
    }


# ---------------------------------------------------------------- live
LTF_LEN = {"15m": M15, "1h": H1, "4h": H4}


def live_signal(strategy, symbol, df_1h, df_4h, now=None, df_15m=None, timeframe="1h"):
    """The backtest's decision for the newest CLOSED 1H bar (4H for timeframe "4h"): plan
    from the window ending at the bar before it, signal tested on it. Returns
    {"bar_time", "plan", "setup", "rejected", "next_plan"}; next_plan is the
    plan that will apply to the next bar (shown on the Charts / report).
    timeframe (TIMEFRAMES): "4h" = df_1h holds 4H candles and df_4h daily ones
    (the build-up strategy), exactly the pair its 4h backtest replays."""
    tf = TIMEFRAMES[timeframe]
    df_1h = closed_only(df_1h, LTF_LEN[tf["ltf"]], now)
    df_4h = closed_only(df_4h, tf["htf_len"], now)
    if hasattr(strategy, "set_ltf"):
        strategy.set_ltf(closed_only(df_15m, M15, now) if df_15m is not None else None)
    win = _Windows(df_1h, df_4h, tf["htf_len"])
    i = len(win.df_1h) - 1
    if i < 1:
        return {"bar_time": None, "plan": None, "setup": None, "rejected": False, "next_plan": None}
    plan = plan_at(strategy, symbol, win, i - 1)
    prepared = win.h1(i)
    bar = prepared.iloc[-1]
    d = decide(strategy, plan, bar)  # same function, same wording as the backtest loop
    return {"bar_time": d["bar_time"], "bar": bar, "plan": plan, "setup": d["setup"], "rejected": d["rejected"],
            "decision": d, "next_plan": plan_at(strategy, symbol, win, i, prepared_h1=prepared)}
