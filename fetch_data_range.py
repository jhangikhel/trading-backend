"""
Fetch OHLC candle data for an explicit historical date range (used by the
backtest engine). Unlike fetch_data.py (which always pulls a fixed recent
lookback window for the live report), this fetcher takes explicit from/to
dates plus a warm-up buffer so swing/trend/EMA context exists right at the
start of the requested window.

Each backtest run writes into its own uniquely-named subfolder under
data_backtest/ so concurrent or repeated runs never collide or overwrite
each other's cached candles.
"""
import requests
import pandas as pd
import time
from concurrent.futures import ThreadPoolExecutor
import os
from datetime import datetime, timedelta, timezone

BASE = "https://api.india.delta.exchange/v2"
DATA_BACKTEST_ROOT = os.path.join(os.path.dirname(__file__), "data_backtest")

SYMBOLS = ["BTCUSD", "ETHUSD", "SOLUSD", "XAUTUSD", "SLVONUSD", "QQQBUSD", "NVDABUSD", "ANTBUSD", "GOOGLBUSD", "TSLABUSD", "MSFTBUSD", "AAPLBUSD", "AMZNBUSD", "METABUSD"]
FETCH_WORKERS = 4
WARMUP_DAYS = 20  # extra 1H history before from_date (>= 300 bars: strategy_core.TRAIL_WINDOW_1H)
WARMUP_DAYS_4H = 52  # extra 4H history (>= 300 bars: strategy_core.TRAIL_WINDOW_4H), same window live trading sees


# Report dates are India days (IST, UTC+05:30): "2026-12-13" means
# 00:00-23:59:59 IST, so today's trades fall inside "today".
IST = timezone(timedelta(hours=5, minutes=30))


def to_unix(date_str, end_of_day=False):
    dt = datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=IST)
    if end_of_day:
        dt = dt.replace(hour=23, minute=59, second=59)
    return int(dt.timestamp())


def fetch_candles_range(symbol, resolution, start_unix, end_unix):
    """Delta Exchange candle endpoint returns a bounded number of candles per
    call; for safety we page backward in ~1000-bar chunks matching the bar
    duration, so arbitrarily long ranges are covered without silent gaps."""
    bar_seconds = {"15m": 900, "1h": 3600, "4h": 14400, "1d": 86400}[resolution]
    chunk_seconds = bar_seconds * 1000  # ~1000 bars per request, well under any API cap

    all_rows = []
    cur_end = end_unix
    guard = 0
    while cur_end > start_unix and guard < 200:
        guard += 1
        cur_start = max(start_unix, cur_end - chunk_seconds)
        url = f"{BASE}/history/candles"
        params = {"resolution": resolution, "symbol": symbol, "start": cur_start, "end": cur_end}
        for attempt in range(6):
            r = requests.get(url, params=params, timeout=30)
            if r.status_code != 429:
                break
            time.sleep(5 * (attempt + 1))      # rate limited: long ranges need hundreds of requests
        r.raise_for_status()
        data = r.json()
        if not data.get("success"):
            raise RuntimeError(f"API error for {symbol} {resolution}: {data}")
        rows = data["result"]
        if rows:
            all_rows.extend(rows)
        elif all_rows:
            break       # ~1000 empty bars before existing ones: the symbol was not listed yet
        cur_end = cur_start - 1
        time.sleep(0.05)

    if not all_rows:
        return pd.DataFrame(columns=["datetime", "open", "high", "low", "close", "volume"])

    df = pd.DataFrame(all_rows)
    df = df.drop_duplicates(subset="time").sort_values("time").reset_index(drop=True)
    df["datetime"] = pd.to_datetime(df["time"], unit="s", utc=True)
    df = df[["datetime", "open", "high", "low", "close", "volume"]]
    return df


# Warm-up per resolution (>= 300 candles of the entry timeframe; the higher
# timeframe gets as much as the old 4H default so its trend has history).
WARMUP_BY_RES = {"15m": 5, "1h": WARMUP_DAYS, "4h": WARMUP_DAYS_4H, "1d": 320}
PAIRS = {"15m": ("1h", "15m"), "1h": ("4h", "1h"), "4h": ("1d", "4h")}


def fetch_range_for_backtest(from_date, to_date, run_id, with_15m=False, timeframe="1h", extra=()):
    """Fetch 1H and 4H candles for [from_date - WARMUP_DAYS, to_date] for all
    5 symbols, writing CSVs into data_backtest/<run_id>/. Returns the output
    directory path. extra: more resolutions to fetch (each with its
    WARMUP_BY_RES warm-up), e.g. the 4H + 1D a 4H strategy needs in the 1H
    portfolio backtest."""
    out_dir = os.path.join(DATA_BACKTEST_ROOT, run_id)
    os.makedirs(out_dir, exist_ok=True)

    end_unix = to_unix(to_date, end_of_day=True)
    warm_start_unix = to_unix(from_date) - WARMUP_DAYS * 86400
    warm_start_4h = to_unix(from_date) - WARMUP_DAYS_4H * 86400

    def fetch_symbol(symbol):
        # 15m only for strategies that confirm entries on it (e.g. SMC "ltf"):
        # same warm-up as 1H (a 15m bar is only ever read for its own hour).
        resolutions = list(PAIRS[timeframe]) + (["15m"] if with_15m and timeframe == "1h" else [])
        resolutions += [r for r in extra if r not in resolutions]
        for res in resolutions:
            if timeframe == "1h" and res in ("15m", "1h", "4h"):
                start = warm_start_4h if res == "4h" else warm_start_unix
            else:
                start = to_unix(from_date) - WARMUP_BY_RES[res] * 86400
            df = fetch_candles_range(symbol, res, start, end_unix)
            fname = os.path.join(out_dir, f"{symbol}_{res}.csv")
            df.to_csv(fname, index=False)
            print(f"{symbol} {res}: {len(df)} candles -> {fname}")

    with ThreadPoolExecutor(FETCH_WORKERS) as pool:
        list(pool.map(fetch_symbol, SYMBOLS))      # list(): re-raises the first error

    return out_dir


if __name__ == "__main__":
    import sys
    if len(sys.argv) >= 3:
        f, t = sys.argv[1], sys.argv[2]
    else:
        f, t = "2026-08-06", "2026-10-05"
    run_id = f"test_{f}_{t}"
    fetch_range_for_backtest(f, t, run_id)
