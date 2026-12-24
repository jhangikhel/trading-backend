"""
Trailing stop-loss: the rules shared by the backtests and live trading
======================================================================
Optional, per strategy, OFF by default (Settings -> Risk management -> Trailing stop-loss; risk config
"trailing_sl": {key: true}). A trade takes the setting of its strategy when it OPENS and keeps it (as the
profit lock and the strategy modes do): switching it on or off changes new trades only.

Futures (Price Action, SMC, Breakouts, Build-up break, Zones, price triggers, Ask AI futures):
  the steps stay (the stop to the entry after T1, to T1 after T2); after T1 the stop also follows the price at
  ATR_X x ATR(14) of the strategy's candles (1H; Build-up break 4H): at each candle's CLOSE the stop moves to
  close - ATR_X x ATR (a long; close + for a short) when that is tighter, never looser, and is in force from the
  next candle. ATR(14) = the mean true range of the last 14 closed candles (each range includes the gap from the
  close before it). Live: exit_manager reads the newest closed candle from Delta just after it closes; the
  backtests (strategy_core.step_exits, portfolio_backtest) apply it at the same candle close.

Options (Daily premium same-day, Iron condor / butterfly and Gold condor when their take-profit and stop are
set, Ask AI option trades): profit lock. Not the 21:30 trend trade: it takes profit at 50% of the credit,
where the lock would only arm. Once the open profit has reached LOCK_AT of the trade's
credit (max profit), the trade closes when the profit falls LOCK_GIVEBACK of the credit below its best so far.
Checked at every 5-minute candle close, as the backtests check the take-profit; the best is kept on the trade.

No exchange or database access here except enabled() / settings(), which read the risk config.
"""

ATR_X = 1.0             # futures: the stop trails 1 x ATR behind the candle close after T1
ATR_N = 14              # candles in the ATR
LOCK_AT = 0.50          # options: the lock arms once the profit is 50% of the credit
LOCK_GIVEBACK = 0.25    # ... and closes the trade once it falls 25% of the credit below its best
BAR_SEC = 300           # options: checked once per 5-minute candle

TF_SECONDS = {"15m": 900, "1h": 3600, "4h": 14400}

# Setting key -> label (Settings page). Futures keys are the position's strategy / source tag.
FUTURES_KEYS = {"price_action": "Price Action", "smc": "SMC", "breakout": "Breakouts",
                "buildup": "Build-up break", "zones": "Zones", "price_trigger": "Price triggers",
                "ask_ai": "Ask AI futures"}
OPTION_KEYS = {"daily_premium": "Daily premium (same-day)",
               "iron_condor": "Iron condor / butterfly (when take-profit and stop are set)",
               "gold_condor": "Gold condor (when take-profit and stop are set)",
               "ask_ai_options": "Ask AI option trades"}
KEYS = {**FUTURES_KEYS, **OPTION_KEYS}

# A futures strategy's candles (the ATR and the candle closes the stop moves at); everything else 1H.
STRATEGY_TF = {"buildup": "4h"}


def clean(value):
    """{key: bool} of the known keys only (the saved setting)."""
    return {k: bool(v) for k, v in (value or {}).items() if k in KEYS}


def settings(cfg=None):
    """{key: on} for every key (False when not saved)."""
    if cfg is None:
        try:
            import risk_manager as rm
            cfg = rm.get_config()
        except Exception:
            cfg = {}
    saved = clean((cfg or {}).get("trailing_sl"))
    return {k: saved.get(k, False) for k in KEYS}


def enabled(key, cfg=None):
    """Is the trailing stop on for this strategy key (False if the config can't be read)."""
    try:
        return bool(settings(cfg).get(key))
    except Exception:
        return False


def futures_trail(strategy, cfg=None):
    """(ATR multiple, timeframe) stored on a new futures position of this strategy / source, or (None, None)."""
    key = strategy or "price_trigger"
    if not enabled(key, cfg):
        return None, None
    return ATR_X, STRATEGY_TF.get(key, "1h")


# ---------------------------------------------------------------- futures
def true_ranges(highs, lows, closes):
    """True range of each candle (the first one: high - low)."""
    out = []
    for i, (h, l) in enumerate(zip(highs, lows)):
        if i == 0:
            out.append(h - l)
        else:
            c = closes[i - 1]
            out.append(max(h - l, abs(h - c), abs(l - c)))
    return out


def atr_series(highs, lows, closes, n=ATR_N):
    """ATR(n) at each candle (including that candle), None until n + 1 candles (every range needs the close
    before it)."""
    trs = true_ranges(list(highs), list(lows), list(closes))
    out, run = [], 0.0
    for i, tr in enumerate(trs):
        if i >= 1:
            run += tr
        if i > n:
            run -= trs[i - n]
        out.append(run / n if i >= n else None)
    return out


def atr_of(df, n=ATR_N):
    """ATR(n) list of a candle DataFrame (high / low / close columns), aligned with its rows."""
    return atr_series(df["high"].astype(float).tolist(), df["low"].astype(float).tolist(),
                      df["close"].astype(float).tolist(), n)


def atr_stop(side_buy, close, atr, current_stop, x=ATR_X):
    """The stop after a candle closed at `close` with this ATR: close -/+ x ATR when tighter, else unchanged."""
    if atr is None or not atr > 0 or close is None:
        return current_stop
    new = close - x * atr if side_buy else close + x * atr
    if current_stop is None:
        return new
    return max(current_stop, new) if side_buy else min(current_stop, new)


# ---------------------------------------------------------------- options
def lock_check(profit, base, best, at=LOCK_AT, giveback=LOCK_GIVEBACK):
    """One 5-minute check of the option profit lock. profit = the open profit now and base = the credit (max
    profit), in the same unit; best = the best profit as a share of base so far (None at first).
    Returns (new best share, True when the trade must close now)."""
    if not base or base <= 0 or profit is None:
        return best, False
    share = profit / base
    new_best = share if best is None else max(best, share)
    return new_best, bool(new_best >= at and share <= new_best - giveback)


def lock_text(best, share, giveback=LOCK_GIVEBACK):
    return (f"Profit lock: the profit was {best:.0%} of the credit at best and fell to {share:.0%} "
            f"({giveback:.0%} of the credit below its best)")
