"""Fetch 5m and 15m candles (2025-12-01 .. now) for the intraday study.
Cached in data_backtest/intraday/<SYMBOL>_<res>.csv; only missing tail is re-fetched."""
import os, sys, time
from datetime import datetime, timezone
import pandas as pd, requests
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from fetch_data_range import BASE, SYMBOLS, DATA_BACKTEST_ROOT

OUT = os.path.join(DATA_BACKTEST_ROOT, "intraday")
BAR = {"5m": 300, "15m": 900}
START = int(datetime(int(os.environ.get("START_YEAR", "2025")), 12 if os.environ.get("START_YEAR", "2025") == "2025" else 1, 1, tzinfo=timezone.utc).timestamp())


def fetch(symbol, res, start, end):
    rows, cur_end = [], end
    while cur_end > start:
        cur_start = max(start, cur_end - BAR[res] * 1000)
        for attempt in range(5):
            try:
                r = requests.get(f"{BASE}/history/candles", params={"resolution": res, "symbol": symbol,
                                 "start": cur_start, "end": cur_end}, timeout=30)
                r.raise_for_status(); break
            except Exception:
                time.sleep(2 + attempt * 3)
        else:
            raise RuntimeError(f"{symbol} {res} failed")
        rows += r.json().get("result") or []
        cur_end = cur_start - 1
        time.sleep(0.05)
    df = pd.DataFrame(rows)
    if df.empty:
        return df
    df = df.drop_duplicates("time").sort_values("time")
    return df[["time", "open", "high", "low", "close", "volume"]]


def main():
    os.makedirs(OUT, exist_ok=True)
    end = int(time.time())
    syms = os.environ.get("SYMS", ",".join(SYMBOLS)).split(",")
    suffix = os.environ.get("SUFFIX", "")
    for res in sys.argv[1:] or ["15m", "5m"]:
        for s in syms:
            df = fetch(s, res, START, end)
            df.to_csv(os.path.join(OUT, f"{s}_{res}{suffix}.csv"), index=False)
            print(s, res, len(df), flush=True)


if __name__ == "__main__":
    main()
