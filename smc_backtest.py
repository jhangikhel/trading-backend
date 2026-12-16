"""SMC (order blocks + FVG) backtest - same engine as live trading (strategy_core.py)."""
import strategy_core
from smc import SMC


def run_backtest(from_date, to_date, run_id=None, timeframe="1h"):
    """Returns (summary, trades, equity_curve, data_dir); stored with run_id prefix 'smc_'."""
    return strategy_core.run_backtest(SMC(), from_date, to_date, run_id=run_id, timeframe=timeframe)
