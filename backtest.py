"""
Backtest Engine for the MTF-TASR Price-Action Strategy
========================================================
Walk-forward, no-lookahead simulation of the same rules used by the live
report (analyze.py: analyze_df / build_trade_plan), replayed bar-by-bar on
historical 1-Hour and 4-Hour candles from Delta Exchange.

Methodology (documented explicitly so results are interpretable, not a
black box):
  - At each 1H bar, a TRAILING window (not the full future-including series)
    of 1H bars and confirmed 4H bars is fed into the exact same analyze_df()
    / build_trade_plan() functions the live report uses - guaranteeing the
    backtest tests the identical rules a user would see live.
  - Because this is a historical simulation (not live), the 15-Minute entry
    trigger is NOT separately modeled - the 1-Hour nearest support/resistance
    doubles as both the structure AND the entry trigger (i.e. m15 == h1 for
    backtest purposes). This is a deliberate simplification given the data
    volume involved in a multi-month, multi-symbol 15M replay; it is called
    out explicitly in the generated PDF.
  - Only the BUY/SELL "pullback" setups are simulated (not Breakout/Breakdown
    or the Iron Condor), matching the "primary" trade recommended by the
    live report's bias: BUY-ON-DIPS -> BUY only, SELL-ON-RISE -> SELL only,
    RANGE/NEUTRAL -> both sides as range-fade trades.
  - Entry fills when price trades through the stated entry level (assumes a
    resting limit order gets filled at that exact price - a standard,
    simplifying backtest assumption).
  - Exit is on Target 1 (take-profit) or Stop-Loss, whichever is touched
    first; if neither is touched within MAX_HOLD_BARS, the trade is closed
    at the prevailing close price as a "TIME" exit. If both SL and T1 are
    touched within the same bar, the Stop-Loss is assumed to have been hit
    first (the conservative, standard backtesting convention).
  - Capital: starts at $1000. Each new trade risks RISK_PER_TRADE (5%) of
    the CURRENT equity (compounding), sized by the stop-loss distance.
    Trades across all 5 symbols are merged into one chronological timeline
    and share a single compounding equity curve, as if one account were
    acting on every signal in time order.
"""
import os
import json
import math
from datetime import datetime, timezone

import pandas as pd
import numpy as np

from analyze import (
    find_swings, ema, compute_rsi, analyze_df, build_trade_plan, order_targets,
    is_bullish_confirmation, is_bearish_confirmation,
    compute_volume_ma, is_volume_confirmed,
)
from fetch_data_range import fetch_range_for_backtest, to_unix, DATA_BACKTEST_ROOT
from trade_rules import EXIT_REASONS, TARGET_SPLITS, stop_reason, trailing_stop
import analysis_store

SYMBOLS = ["BTCUSD", "ETHUSD", "SOLUSD", "XAUTUSD", "SLVONUSD"]
DECIMALS = {"BTCUSD": 2, "ETHUSD": 2, "SOLUSD": 3, "XAUTUSD": 2, "SLVONUSD": 3}

TRAIL_WINDOW_1H = 300     # bars of 1H history fed into analyze_df at each step
TRAIL_WINDOW_4H = 300     # bars of 4H history fed into analyze_df at each step
MAX_HOLD_BARS = 72        # 1H bars (~3 days) before a trade is force-closed as a TIME exit
START_CAPITAL = 1000.0
RISK_PER_TRADE = 0.05     # 5% of current equity risked per trade
USE_PRICE_ACTION_FILTERS = True  # candle-close confirmation + RSI confluence (see simulate_symbol)
USE_VOLUME_FILTER = True  # additional "volume precedes price" confirmation (see simulate_symbol)
RSI_NEUTRAL = 50.0
VOLUME_MA_PERIOD = 20
VOLUME_MULT = 1.0  # trigger candle's volume must be >= this x its 20-bar average


def confluence_tier(confluence_str):
    if "HIGH" in confluence_str:
        return "HIGH"
    if "MEDIUM" in confluence_str:
        return "MEDIUM"
    if "LOW" in confluence_str:
        return "LOW/RANGE"
    return "OTHER"


def prepare_df(df):
    """Attach swing + EMA + RSI columns once (these are cheap, O(n), and
    safe to precompute on the full series - find_swings never looks more
    than 2 bars ahead per point, and EMA/RSI only ever look backward, so
    slicing a trailing window up to index i already excludes any bar that
    would require unseen future data to confirm)."""
    df = df.copy()
    df = find_swings(df)
    df["ema20"] = ema(df["close"], 20)
    df["ema50"] = ema(df["close"], 50)
    df["rsi14"] = compute_rsi(df["close"], 14)
    df["vol_ma"] = compute_volume_ma(df["volume"], period=VOLUME_MA_PERIOD)
    return df


def _exit_part(trade, reason, price, fraction, when):
    """Books `fraction` (of the original size) of a backtest trade at `price`."""
    if fraction <= 1e-12:
        return
    trade["exits"].append({"reason": reason, "price": price, "fraction": round(fraction, 6), "time": str(when)})
    trade["remaining"] = max(0.0, trade["remaining"] - fraction)


def _finish_trade(trade, when, bars_held, still_open=False):
    """One record per position: exit_price = size-weighted average of the
    partial exits (so P&L = size x (exit_price - entry)); exit_reason = the
    furthest target reached (T1/T2/T3 - a winner), else how it ended (SL /
    TIME / OPEN)."""
    total = sum(e["fraction"] for e in trade["exits"]) or 1.0
    trade["exit_price"] = sum(e["price"] * e["fraction"] for e in trade["exits"]) / total
    trade["exit_time"] = str(when)
    trade["bars_held"] = bars_held
    hit = trade["targets_hit"]
    trade["exit_reason"] = "OPEN" if still_open else (EXIT_REASONS[hit - 1] if hit else trade["exits"][-1]["reason"])
    trade["final_exit"] = trade["exits"][-1]["reason"]
    trade["final_sl"] = trade.pop("current_sl")
    trade.pop("remaining", None)


def simulate_symbol(symbol, df_1h, df_4h, use_filters=USE_PRICE_ACTION_FILTERS,
                     use_volume_filter=USE_VOLUME_FILTER):
    """Walk-forward simulate one symbol, returning a list of completed trade
    dicts (no capital sizing yet - that's applied later across the merged,
    chronologically-sorted multi-symbol trade list).

    No-lookahead design: the trade plan (entry/SL/targets) used to test
    bar i is always computed from data up to and including bar i-1 ONLY
    (i.e. "as of the close of the previous bar"). Bar i's own OHLC is never
    part of the data used to derive the level we then test bar i against -
    that would be self-referential lookahead (e.g. a support level derived
    from a bar's own low, then "detecting" that the same bar touched it).
    After bar i is processed, a fresh plan is computed using data through
    bar i (inclusive) for use when testing bar i+1."""
    df_1h = prepare_df(df_1h)
    df_4h = prepare_df(df_4h)

    trades = []
    filtered_out = 0  # count of signals that triggered the price level but failed the new filters
    state = "flat"
    open_trade = None
    current_plan = None  # plan computed as of the close of the previous bar

    # Pointer into df_4h advanced as we scan forward through df_1h - avoids
    # an O(n*m) search while still only ever using CONFIRMED (closed) 4H bars.
    h4_ptr = 0
    n4 = len(df_4h)

    start_i = min(TRAIL_WINDOW_1H, len(df_1h) - 1)
    for i in range(start_i, len(df_1h)):
        now = df_1h.iloc[i]["datetime"]
        bar_open = float(df_1h.iloc[i]["open"])
        bar_low = float(df_1h.iloc[i]["low"])
        bar_high = float(df_1h.iloc[i]["high"])
        bar_close = float(df_1h.iloc[i]["close"])
        bar_rsi = float(df_1h.iloc[i]["rsi14"])
        bar_volume = float(df_1h.iloc[i]["volume"])
        bar_vol_ma = df_1h.iloc[i]["vol_ma"]

        # ---- 1. Act on THIS bar using the plan computed as of the PREVIOUS bar's close ----
        if state == "open":
            # Three targets + step-up trailing stop (trade_rules.py), same as
            # live: 65% at T1 (stop -> entry), 25% at T2 (stop -> T1), rest at
            # T3. Within a bar the CURRENT stop is checked first (conservative),
            # then the targets in order; a trailed stop applies from the next bar.
            side = open_trade["side"]
            up = side == "BUY"
            bars_held = i - open_trade["entry_bar"]
            stop = open_trade["current_sl"]
            if (bar_low <= stop) if up else (bar_high >= stop):
                _exit_part(open_trade, stop_reason(open_trade["targets_hit"]), stop, open_trade["remaining"], now)
            else:
                levels = (open_trade["t1"], open_trade["t2"], open_trade["t3"])
                while open_trade["remaining"] > 1e-12 and open_trade["targets_hit"] < 3:
                    k = open_trade["targets_hit"]
                    if not ((bar_high >= levels[k]) if up else (bar_low <= levels[k])):
                        break
                    part = TARGET_SPLITS[k] if k < 2 else open_trade["remaining"]
                    _exit_part(open_trade, EXIT_REASONS[k], levels[k], min(part, open_trade["remaining"]), now)
                    open_trade["targets_hit"] = k + 1
                    open_trade["current_sl"] = trailing_stop("buy" if up else "sell", k + 1,
                                                             open_trade["entry_price"], levels[0],
                                                             open_trade["current_sl"])
            if open_trade["remaining"] > 1e-12 and bars_held >= MAX_HOLD_BARS:
                _exit_part(open_trade, "TIME", bar_close, open_trade["remaining"], now)
            if open_trade["remaining"] <= 1e-12:
                _finish_trade(open_trade, now, bars_held)
                trades.append(open_trade)
                state, open_trade = "flat", None
        elif state == "flat" and current_plan is not None:
            plan = current_plan
            bias = plan["bias"]
            take_buy = "BUY-ON-DIPS" in bias or "RANGE" in bias
            take_sell = "SELL-ON-RISE" in bias or "RANGE" in bias

            triggered = None
            if take_buy and bar_low <= plan["buy_entry"] <= bar_high:
                triggered = ("BUY", plan["buy_entry"], plan["buy_sl"], plan["buy_t1"], plan["buy_t2"],
                             plan["buy_t3"])
            elif take_sell and bar_low <= plan["sell_entry"] <= bar_high:
                triggered = ("SELL", plan["sell_entry"], plan["sell_sl"], plan["sell_t1"], plan["sell_t2"],
                             plan["sell_t3"])

            if triggered and use_filters:
                side = triggered[0]
                if side == "BUY":
                    passes = (is_bullish_confirmation(bar_open, bar_high, bar_low, bar_close)
                              and bar_rsi <= RSI_NEUTRAL)
                else:
                    passes = (is_bearish_confirmation(bar_open, bar_high, bar_low, bar_close)
                              and bar_rsi >= RSI_NEUTRAL)
                if passes and use_volume_filter:
                    passes = is_volume_confirmed(bar_volume, bar_vol_ma, VOLUME_MULT)
                if not passes:
                    filtered_out += 1
                    triggered = None

            if triggered:
                side, entry, sl, t1, t2, t3 = triggered
                open_trade = {
                    "symbol": symbol, "side": side,
                    "entry_time": str(now), "entry_bar": i,
                    "entry_price": entry, "sl": sl, "t1": t1, "t2": t2, "t3": t3,
                    "current_sl": sl, "remaining": 1.0, "targets_hit": 0, "exits": [],
                    "bias": bias, "confluence": plan["confluence"],
                    "confluence_tier": confluence_tier(plan["confluence"]),
                }
                state = "open"

        # ---- 2. Recompute the plan AS OF the close of THIS bar, for use at bar i+1 ----
        while h4_ptr + 1 < n4 and (df_4h.iloc[h4_ptr + 1]["datetime"] + pd.Timedelta(hours=4)) <= now:
            h4_ptr += 1
        if (df_4h.iloc[h4_ptr]["datetime"] + pd.Timedelta(hours=4)) > now:
            continue  # not even one confirmed 4H bar yet - leave current_plan as None

        w1_start = max(0, i - TRAIL_WINDOW_1H + 1)
        window_1h = df_1h.iloc[w1_start:i + 1]
        w4_start = max(0, h4_ptr - TRAIL_WINDOW_4H + 1)
        window_4h = df_4h.iloc[w4_start:h4_ptr + 1]

        if len(window_1h) < 10 or len(window_4h) < 10:
            continue

        try:
            h1 = analyze_df(window_1h, symbol=symbol, res="1h", compute_trendlines=False)
            h4 = analyze_df(window_4h, symbol=symbol, res="4h", compute_trendlines=False)
            current_plan = build_trade_plan(h4, h1, h1)
        except Exception:
            current_plan = None

    # A trade still running when the data ends (typically one entered today)
    # used to be dropped, so the most recent day never appeared in reports.
    # Report it as OPEN, marked to the last completed bar's close.
    if open_trade is not None and len(df_1h):
        last_i = len(df_1h) - 1
        last_time = df_1h.iloc[last_i]["datetime"]
        _exit_part(open_trade, "OPEN", float(df_1h.iloc[last_i]["close"]), open_trade["remaining"], last_time)
        _finish_trade(open_trade, last_time, last_i - open_trade["entry_bar"], still_open=True)
        trades.append(open_trade)

    return trades, filtered_out


def run_backtest(from_date, to_date, run_id=None, use_filters=USE_PRICE_ACTION_FILTERS,
                  use_volume_filter=USE_VOLUME_FILTER):
    if run_id is None:
        run_id = f"{from_date}_{to_date}_{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}"

    data_dir = fetch_range_for_backtest(from_date, to_date, run_id)
    from_unix = to_unix(from_date)

    all_trades = []
    total_filtered_out = 0
    for symbol in SYMBOLS:
        df_1h = pd.read_csv(os.path.join(data_dir, f"{symbol}_1h.csv"), parse_dates=["datetime"])
        df_4h = pd.read_csv(os.path.join(data_dir, f"{symbol}_4h.csv"), parse_dates=["datetime"])
        if len(df_1h) < 50 or len(df_4h) < 20:
            continue
        trades, filtered_out = simulate_symbol(symbol, df_1h, df_4h, use_filters=use_filters,
                                                use_volume_filter=use_volume_filter)
        total_filtered_out += filtered_out
        # Only keep trades that ENTERED within the requested [from_date, to_date]
        # window (the warm-up period before from_date is for indicator context
        # only and should not itself generate reportable trades).
        trades = [t for t in trades if pd.Timestamp(t["entry_time"]).timestamp() >= from_unix]
        all_trades.extend(trades)

    all_trades.sort(key=lambda t: t["entry_time"])

    # ---- Apply capital / position sizing sequentially across the merged timeline ----
    equity = START_CAPITAL
    equity_curve = [{"time": from_date, "equity": equity}]
    peak = equity
    max_dd_pct = 0.0

    for t in all_trades:
        risk_amount = equity * RISK_PER_TRADE
        stop_distance = abs(t["entry_price"] - t["sl"])
        if stop_distance <= 0:
            continue
        position_size = risk_amount / stop_distance
        direction = 1 if t["side"] == "BUY" else -1
        pnl = position_size * (t["exit_price"] - t["entry_price"]) * direction
        equity_before = equity
        equity += pnl
        peak = max(peak, equity)
        dd_pct = (peak - equity) / peak * 100 if peak > 0 else 0
        max_dd_pct = max(max_dd_pct, dd_pct)

        t.update({
            "risk_amount": round(risk_amount, 2),
            "position_size": position_size,
            "pnl": round(pnl, 2),
            "equity_before": round(equity_before, 2),
            "equity_after": round(equity, 2),
            "r_multiple": round(pnl / risk_amount, 2) if risk_amount else 0,
        })
        equity_curve.append({"time": t["exit_time"], "equity": round(equity, 2)})

    # ---- Summary statistics ----
    wins = [t for t in all_trades if t["exit_reason"] in EXIT_REASONS]  # reached at least T1
    losses = [t for t in all_trades if t["exit_reason"] == "SL"]
    time_exits = [t for t in all_trades if t["exit_reason"] == "TIME"]
    decisive = wins + losses
    win_rate = (len(wins) / len(decisive) * 100) if decisive else 0.0

    by_symbol = {}
    for symbol in SYMBOLS:
        sym_trades = [t for t in all_trades if t["symbol"] == symbol]
        sym_wins = [t for t in sym_trades if t["exit_reason"] in EXIT_REASONS]
        sym_losses = [t for t in sym_trades if t["exit_reason"] == "SL"]
        sym_decisive = sym_wins + sym_losses
        by_symbol[symbol] = {
            "trades": len(sym_trades),
            "wins": len(sym_wins), "losses": len(sym_losses),
            "time_exits": len(sym_trades) - len(sym_wins) - len(sym_losses),
            "win_rate": round(len(sym_wins) / len(sym_decisive) * 100, 1) if sym_decisive else 0.0,
            "total_pnl": round(sum(t["pnl"] for t in sym_trades), 2),
            "avg_bars_to_win": round(np.mean([t["bars_held"] for t in sym_wins]), 1) if sym_wins else None,
        }

    by_tier = {}
    for tier in ["HIGH", "MEDIUM", "LOW/RANGE"]:
        tier_trades = [t for t in all_trades if t["confluence_tier"] == tier]
        tier_wins = [t for t in tier_trades if t["exit_reason"] in EXIT_REASONS]
        tier_losses = [t for t in tier_trades if t["exit_reason"] == "SL"]
        tier_decisive = tier_wins + tier_losses
        by_tier[tier] = {
            "trades": len(tier_trades),
            "wins": len(tier_wins), "losses": len(tier_losses),
            "win_rate": round(len(tier_wins) / len(tier_decisive) * 100, 1) if tier_decisive else 0.0,
        }

    avg_bars_to_win_overall = round(np.mean([t["bars_held"] for t in wins]), 1) if wins else None

    # Per-trade quality metrics (more reliable than total compounded return
    # for comparing configurations with different trade counts/frequencies -
    # total return naturally shrinks when a filter takes fewer, higher-
    # quality trades over the same fixed period).
    gross_win = sum(t["pnl"] for t in all_trades if t.get("pnl", 0) > 0)
    gross_loss = sum(-t["pnl"] for t in all_trades if t.get("pnl", 0) < 0)
    profit_factor = round(gross_win / gross_loss, 2) if gross_loss else None
    expectancy_r = round(sum(t.get("r_multiple", 0) for t in all_trades) / len(all_trades), 3) if all_trades else 0.0

    summary = {
        "run_id": run_id, "from_date": from_date, "to_date": to_date,
        "start_capital": START_CAPITAL, "risk_per_trade_pct": RISK_PER_TRADE * 100,
        "final_equity": round(equity, 2),
        "total_return_pct": round((equity - START_CAPITAL) / START_CAPITAL * 100, 2),
        "total_trades": len(all_trades),
        "wins": len(wins), "losses": len(losses), "time_exits": len(time_exits), "open_trades": len([t for t in all_trades if t["exit_reason"] == "OPEN"]),
        "win_rate_pct": round(win_rate, 1),
        "max_drawdown_pct": round(max_dd_pct, 2),
        "avg_bars_to_win_1h": avg_bars_to_win_overall,
        "avg_hours_to_win": avg_bars_to_win_overall,  # 1H bars == hours
        "profit_factor": profit_factor,
        "expectancy_r_per_trade": expectancy_r,
        "by_symbol": by_symbol,
        "by_confluence_tier": by_tier,
        "max_hold_bars": MAX_HOLD_BARS,
        "price_action_filters_applied": use_filters,
        "volume_filter_applied": use_volume_filter,
        "signals_rejected_by_filters": total_filtered_out,
    }

    out_dir = os.path.join(DATA_BACKTEST_ROOT, run_id)
    analysis_store.save_backtest(summary, all_trades, equity_curve)

    print(json.dumps(summary, indent=2, default=str))
    return summary, all_trades, equity_curve, out_dir


if __name__ == "__main__":
    import sys
    if len(sys.argv) >= 3:
        f, t = sys.argv[1], sys.argv[2]
    else:
        end = datetime.now(timezone.utc).date()
        start = end - pd.Timedelta(days=60)
        f, t = str(start), str(end)
    use_f = True
    if len(sys.argv) >= 4:
        use_f = sys.argv[3].lower() not in ("0", "false", "no")
    use_v = True
    if len(sys.argv) >= 5:
        use_v = sys.argv[4].lower() not in ("0", "false", "no")
    run_backtest(f, t, use_filters=use_f, use_volume_filter=use_v)

