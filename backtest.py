"""
Backtest Engine for the MTF-TASR Price-Action Strategy
========================================================
Walk-forward, no-lookahead replay of the price-action rules on historical
1-Hour and 4-Hour candles from Delta Exchange. The rules and the engine are
the SAME code live/paper trading runs (strategy_pa.py + strategy_core.py),
so a backtest shows exactly what the scheduler would have done:

  - Each 1H bar is tested against the plan built from the 300 closed 1H bars
    before it and the 4H bars closed by then; indicators/swings are computed
    on that window only (no future bar can leak in).
  - Entry: the bar trades through the setup's entry level and passes the
    candle/RSI/volume confirmation (strategy_pa.PriceAction.signal). The
    backtest fills at the entry level (a resting limit order); live trading
    confirms on the closed bar and fills at market.
  - Exits: 65% at T1 (stop -> entry), 25% at T2 (stop -> T1), rest at T3;
    the current stop is checked first within a bar (conservative); after
    MAX_HOLD_BARS (72 x 1H) the rest closes at the bar's close (TIME).
  - Capital: $1000, 5% of current equity risked per trade (compounding),
    all symbols on one chronological equity curve.
"""
import json
from datetime import datetime, timezone

import pandas as pd

import strategy_core
from strategy_core import MAX_HOLD_BARS, RISK_PER_TRADE, START_CAPITAL, SYMBOLS, TRAIL_WINDOW_1H, TRAIL_WINDOW_4H  # noqa: F401
from strategy_pa import USE_PRICE_ACTION_FILTERS, USE_VOLUME_FILTER, PriceAction, confluence_tier  # noqa: F401

DECIMALS = {"BTCUSD": 2, "ETHUSD": 2, "SOLUSD": 3, "XAUTUSD": 2, "SLVONUSD": 3, "QQQBUSD": 2, "NVDABUSD": 2, "ANTBUSD": 2, "GOOGLBUSD": 2, "TSLABUSD": 2, "MSFTBUSD": 2, "AAPLBUSD": 2, "AMZNBUSD": 2, "METABUSD": 2}


def run_backtest(from_date, to_date, run_id=None, use_filters=USE_PRICE_ACTION_FILTERS,
                 use_volume_filter=USE_VOLUME_FILTER, timeframe="1h"):
    """Returns (summary, trades, equity_curve, data_dir) - see strategy_core.run_backtest."""
    summary, trades, curve, out_dir = strategy_core.run_backtest(
        PriceAction(use_filters, use_volume_filter), from_date, to_date, run_id=run_id, timeframe=timeframe)
    print(json.dumps(summary, indent=2, default=str))
    return summary, trades, curve, out_dir


if __name__ == "__main__":
    import sys
    if len(sys.argv) >= 3:
        f, t = sys.argv[1], sys.argv[2]
    else:
        end = datetime.now(timezone.utc).date()
        start = end - pd.Timedelta(days=60)
        f, t = str(start), str(end)
    use_f = len(sys.argv) < 4 or sys.argv[3].lower() not in ("0", "false", "no")
    use_v = len(sys.argv) < 5 or sys.argv[4].lower() not in ("0", "false", "no")
    run_backtest(f, t, use_filters=use_f, use_volume_filter=use_v)
