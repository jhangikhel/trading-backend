"""Price Action levels on every timeframe, for the dashboard's top bar.

    GET /trading/pa-levels[?symbols=BTCUSD,ETHUSD]

For each symbol (BTC and ETH unless asked otherwise) and each timeframe, the
Buy and Sell levels of the Price Action strategy (strategy_pa.PriceAction with
the saved settings, the same object the scheduler trades) for the next candle,
built from closed candles only, as the backtest builds them (next_plan):

  4h   entries on 4H candles, trend from 1-day candles   (the 4h backtest)
  1h   entries on 1H candles, trend from 4H candles      (what the scheduler trades)
  15m  entries on 15m candles, trend from 1H candles     (the 15m backtest)

Only 1h is traded live; 4h and 15m are the same rules on those timeframes, as
their backtests replay them. Each timeframe gives the bias (which side the
strategy takes), the Buy entry / stop-loss / T1-T3, the Sell ones, and what
would stop an entry on that candle even when the price reaches a level: the
trend-strength check (ADX of the trend timeframe; trend setups are skipped
when it is 20 or less), the entry window (no entries on candles opening in it,
when it is on) and the volatility check (when it is on).

Candles: 1H and 4H from data/ (refreshed by the scheduler every 10 minutes,
fetched here when older than 15 minutes) - the same frames the scheduler and
the Next signal check read, so the 1h levels are the ones it tests the next
1H candle against. 15m (4 days, 300+ closed bars as in the 15m backtest) and
1-day candles (330 days) are read from Delta Exchange's public API when a new
candle has closed since the last read. A plan is computed once per closed
candle and reused until the next one closes.
"""
import threading
import time
from datetime import datetime, timezone

import pandas as pd
from fastapi import APIRouter, HTTPException, Query

import fetch_data
import price_triggers as pt
import smc_api
import strategy_core
from strategy_pa import ADX_MIN, PriceAction, in_window

router = APIRouter(prefix="/trading", tags=["trading automation"])

DEFAULT_SYMBOLS = ("BTCUSD", "ETHUSD")
MAX_SYMBOLS = 4
# timeframe -> (entry candles, trend candles, label, trend label)
TIMEFRAMES = (
    ("4h", "4h", "1d", "4H", "1D"),
    ("1h", "1h", "4h", "1H", "4H"),
    ("15m", "15m", "1h", "15m", "1H"),
)
TRADED = "1h"                              # the one timeframe the scheduler trades
BAR = {"15m": pd.Timedelta(minutes=15), "1h": pd.Timedelta(hours=1), "4h": pd.Timedelta(hours=4),
       "1d": pd.Timedelta(days=1)}
# Candles read from Delta here (the others come from data/): enough for 300 closed bars, as the backtests use.
FETCH_LOOKBACK = {"15m": 4 * 86400, "1d": 330 * 86400}
MIN_REFETCH_SECONDS = 30                  # Delta not showing the newest candle yet: ask again after this

_candle_cache = {}                         # (symbol, res) -> (fetched monotonic, DataFrame)
_candle_locks = {}
_plan_cache = {}                           # (symbol, tf) -> (key, entry dict)
_lock = threading.Lock()


def _res_lock(key):
    with _lock:
        return _candle_locks.setdefault(key, threading.Lock())


def _last_closed_open(df, res, now):
    """Open time of the newest closed candle in df, or None."""
    closed = strategy_core.closed_only(df, BAR[res], now)
    return None if closed.empty else pd.Timestamp(closed["datetime"].iloc[-1])


def _fetched(symbol, res, now):
    """15m / 1-day candles from Delta, read again once a newer candle should have closed."""
    key = (symbol, res)
    with _res_lock(key):
        cached = _candle_cache.get(key)
        if cached is not None:
            at, df = cached
            last = _last_closed_open(df, res, now)
            due = pd.Timestamp(now).floor(BAR[res]) - BAR[res]          # open of the newest candle closed by now
            if (last is not None and last >= due) or time.monotonic() - at < MIN_REFETCH_SECONDS:
                return df
        df = fetch_data.fetch_candles(symbol, res, FETCH_LOOKBACK[res])
        _candle_cache[key] = (time.monotonic(), df)
        return df


def _candles(symbol, now):
    """{res: DataFrame, or the Exception that reading it raised} for every resolution
    the three timeframes use: a failed read only fails the timeframes that need it."""
    frames = {}
    try:
        frames["1h"], frames["4h"] = smc_api._candles(symbol)
    except Exception as e:
        frames["1h"] = frames["4h"] = e
    for res in ("15m", "1d"):
        try:
            frames[res] = _fetched(symbol, res, now)
        except Exception as e:
            frames[res] = e
    return frames


def _num(v):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f == f else None           # NaN -> None


def _ist(hour_utc):
    """A UTC hour as India time, HH:MM."""
    m = (int(hour_utc) * 60 + 330) % 1440
    return f"{m // 60:02d}:{m % 60:02d}"


def _side(plan, key):
    return {"entry": _num(plan.get(f"{key}_entry")), "stop_loss": _num(plan.get(f"{key}_sl")),
            "t1": _num(plan.get(f"{key}_t1")), "t2": _num(plan.get(f"{key}_t2")), "t3": _num(plan.get(f"{key}_t3"))}


def next_plan(strategy, symbol, tf, df_ltf, df_htf, now):
    """(newest closed entry candle's open, plan for the candle after it): the window
    ending at the newest closed candle, exactly as the backtest builds the plan it
    tests the next candle against (strategy_core.bars_and_plans / plan_at) - for 1h
    the same next_plan as strategy_core.live_signal, which the scheduler trades."""
    spec = strategy_core.TIMEFRAMES[tf]
    df_ltf = strategy_core.closed_only(df_ltf, BAR[spec["ltf"]], now)
    df_htf = strategy_core.closed_only(df_htf, spec["htf_len"], now)
    win = strategy_core._Windows(df_ltf, df_htf, spec["htf_len"])
    i = len(win.df_1h) - 1
    if i < 1:
        return None, None
    return win.df_1h.iloc[i]["datetime"], strategy_core.plan_at(strategy, symbol, win, i)


def _plan_entry(strategy, symbol, tf, ltf, htf, frames, now):
    """One timeframe's next plan as the response shows it (cached per closed entry candle)."""
    df_ltf, df_htf = frames[ltf], frames[htf]
    for res, df in ((ltf, df_ltf), (htf, df_htf)):
        if isinstance(df, Exception):
            return {"error": f"Couldn't read the {res.upper()} candles: {df}"}
    last_ltf = _last_closed_open(df_ltf, ltf, now)
    last_htf = _last_closed_open(df_htf, htf, now)
    key = (str(last_ltf), str(last_htf), strategy.label, strategy.session_utc, strategy.vol_max)
    cached = _plan_cache.get((symbol, tf))
    if cached and cached[0] == key:
        return cached[1]
    bar_time, plan = next_plan(strategy, symbol, tf, df_ltf, df_htf, now)
    entry = {"last_closed_bar": None if bar_time is None else pd.Timestamp(bar_time).isoformat()}
    opens = None
    if bar_time is not None:
        opens = pd.Timestamp(bar_time) + BAR[ltf]                       # the candle the levels apply to
        entry.update(applies_from=opens.isoformat(), applies_to=(opens + BAR[ltf]).isoformat())
    if not plan:
        entry["error"] = "Not enough closed candles to build a plan yet."
    else:
        bias = str(plan.get("bias") or "")
        trend_setup = "BUY-ON-DIPS" in bias or "SELL-ON-RISE" in bias
        adx = _num(plan.get("adx_4h"))
        entry.update({
            "bias": bias or None, "confluence": plan.get("confluence"),
            "take_buy": "BUY-ON-DIPS" in bias or "RANGE" in bias,
            "take_sell": "SELL-ON-RISE" in bias or "RANGE" in bias,
            "adx": adx, "adx_min": ADX_MIN,
            # trend setups wait for a trend: False = the strategy would skip this candle's trend entry
            "adx_ok": None if "adx_ok" not in plan or not trend_setup else bool(plan["adx_ok"]),
            "buy": _side(plan, "buy"), "sell": _side(plan, "sell"),
            # the entry window (strategy_pa "session"): no entries on a candle that opens in it; None = it is off
            "entry_window": None if "session" not in strategy.options else {
                "from_ist": _ist(strategy.session_utc[0]), "to_ist": _ist(strategy.session_utc[1]),
                "skip": opens is not None and in_window(opens.hour, strategy.session_utc)},
            # the volatility check (strategy_pa "vol_regime"): the entry candles' ATR percentile <= max; None = off
            "vol": None if "vol_regime" not in strategy.options else {
                "pct": _num(plan.get("vol_pct")), "max": strategy.vol_max,
                "ok": _num(plan.get("vol_pct")) is not None and _num(plan.get("vol_pct")) <= strategy.vol_max},
        })
    _plan_cache[(symbol, tf)] = (key, entry)
    return entry


def symbol_levels(symbol, now=None, prices=None):
    now = pd.Timestamp(now or datetime.now(timezone.utc))
    out = {"symbol": symbol, "coin": symbol.replace("USD", ""), "price": (prices or {}).get(symbol),
           "timeframes": []}
    frames = _candles(symbol, now)
    strategy = PriceAction()              # the saved settings, as the scheduler builds it
    for tf, ltf, htf, label, trend_label in TIMEFRAMES:
        item = {"tf": tf, "label": label, "trend_tf": trend_label, "traded": tf == TRADED}
        try:
            item.update(_plan_entry(strategy, symbol, tf, ltf, htf, frames, now))
        except Exception as e:
            item["error"] = f"Couldn't compute: {e}"
        out["timeframes"].append(item)
    return out


@router.get("/pa-levels", summary="Price Action Buy / Sell levels on 4H, 1H and 15m (top bar)")
def pa_levels(symbols: str = Query(",".join(DEFAULT_SYMBOLS),
                                   description="Comma-separated symbols, e.g. BTCUSD,ETHUSD")):
    wanted = [s.strip().upper() for s in symbols.split(",") if s.strip()]
    if not wanted or len(wanted) > MAX_SYMBOLS:
        raise HTTPException(400, f"Give 1 to {MAX_SYMBOLS} symbols.")
    unknown = [s for s in wanted if s not in strategy_core.SYMBOLS]
    if unknown:
        raise HTTPException(400, f"Unknown symbol: {', '.join(unknown)}")
    try:
        smc_api._ensure_fresh()            # data/ 1H and 4H: fetched here when the scheduler hasn't for 15 minutes
    except Exception:
        pass                               # use what is on disk; each timeframe reports its own error
    try:
        prices = pt.cached_mark_prices()
    except Exception:
        prices = {}
    now = datetime.now(timezone.utc)
    return {"generated_at": now.isoformat(), "traded_tf": TRADED,
            "symbols": [symbol_levels(s, now, prices) for s in dict.fromkeys(wanted)]}
