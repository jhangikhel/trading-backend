"""
Backtest fill vs live fill.

The backtest fills a signal at the setup's entry level inside the touching
1H bar; live trading (trading_scheduler._open_from_setup) waits for that bar
to CLOSE and enters at the market price then, re-applying the 1.5R rule and
skipping the trade if the price is already past the stop or T1. With a
close-confirmation filter (SMC rejection, price-action candle close) the live
fill is always at or beyond the level, so the backtest is optimistic.

This runs strategies through the real engine twice - level fill (current
backtest) and close fill (what live does) - on the research periods.
Run from the repo root:
  python research/fill_check.py tune_dir verify_dir tune_from verify_from
"""
import os
import sys
from concurrent.futures import ProcessPoolExecutor

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pandas as pd  # noqa: E402

import strategy_core  # noqa: E402
from smc import SMC  # noqa: E402
from strategy_pa import PriceAction  # noqa: E402
from trade_rules import enforce_min_reward  # noqa: E402
from research.smc_filters import metrics  # noqa: E402
from fetch_data_range import to_unix  # noqa: E402


class CloseFill:
    """Wraps a strategy: a signal fills at the signal bar's CLOSE, like live."""

    def __init__(self, inner):
        self._inner = inner
        self.label = f"{inner.label} - LIVE-STYLE FILL (entry at the signal candle's close)"
        self.run_prefix = f"{inner.run_prefix}close_"

    def __getattr__(self, name):
        if name.startswith("__") or name == "_inner":   # pickling (parallel runs) must not recurse
            raise AttributeError(name)
        return getattr(self._inner, name)

    def signal(self, plan, bar):
        setup, rejected = self._inner.signal(plan, bar)
        if not setup:
            return setup, rejected
        price = float(bar["close"])
        buy = setup["side"] == "BUY"
        sl, t1 = setup["sl"], setup["t1"]
        if not ((sl < price < t1) if buy else (t1 < price < sl)):
            return None, True            # live: "already past the stop / T1 - no entry"
        t1, t2, t3, _ = enforce_min_reward("buy" if buy else "sell", price, sl, t1, setup["t2"], setup["t3"])
        return {**setup, "entry_price": price, "t1": t1, "t2": t2, "t3": t3}, False


def make(kind, filters):
    return PriceAction() if kind == "pa" else SMC(filters)


def _sim(job):
    kind, filters, fill, symbol, data_dir = job
    df_1h = pd.read_csv(os.path.join(data_dir, f"{symbol}_1h.csv"), parse_dates=["datetime"])
    df_4h = pd.read_csv(os.path.join(data_dir, f"{symbol}_4h.csv"), parse_dates=["datetime"])
    s = make(kind, filters)
    if fill == "close":
        s = CloseFill(s)
    return strategy_core.simulate_symbol(s, symbol, df_1h, df_4h)[0]


CONFIGS = [
    ("pa", ()),
    ("smc", ("htf", "rejection")),
    ("smc", ("htf", "mid", "rejection")),
    ("smc", ("htf", "narrow", "rejection")),
    ("smc", ("htf", "natural_rr", "rejection")),
    ("smc", ("htf", "narrow", "natural_rr", "rejection")),
    ("smc", ("adx", "htf", "rejection")),
    ("smc", ("htf", "rejection", "session")),
    ("smc", ("htf",)),
    ("smc", ("htf", "mid")),
    ("smc", ("htf", "narrow")),
]


def run(data_dir, from_date):
    jobs = [(k, f, fill, s, data_dir) for k, f in CONFIGS for fill in ("level", "close") for s in strategy_core.SYMBOLS]
    with ProcessPoolExecutor(max_workers=os.cpu_count() or 2) as pool:
        res = list(pool.map(_sim, jobs))
    start = to_unix(from_date)
    out = {}
    for (k, f, fill, _, _), trades in zip(jobs, res):
        out.setdefault((k, f, fill), []).extend(t for t in trades if pd.Timestamp(t["entry_time"]).timestamp() >= start)
    return {key: metrics(sorted(v, key=lambda t: t["entry_time"])) for key, v in out.items()}


def main():
    tune_dir, ver_dir, tune_from, ver_from = sys.argv[1:5]
    for name, d, f in (("TUNE", tune_dir, tune_from), ("VERIFY", ver_dir, ver_from)):
        r = run(d, f)
        print(f"\n{name}")
        for k, filt in CONFIGS:
            label = "price_action (adx)" if k == "pa" else "smc " + "+".join(filt)
            a, b = r[(k, filt, "level")], r[(k, filt, "close")]
            print(f"  {label:34s} level-fill {a}")
            print(f"  {'':34s} close-fill {b}")


if __name__ == "__main__":
    main()
