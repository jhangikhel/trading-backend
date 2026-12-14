"""Fetch OHLC candle data from Delta Exchange public API."""
import requests
import pandas as pd
import time
import json
import os
import analysis_store

BASE = "https://api.india.delta.exchange/v2"

ASSETS = {
    "BTCUSD": "Bitcoin (BTCUSD Perpetual)",
    "ETHUSD": "Ethereum (ETHUSD Perpetual)",
    "SOLUSD": "Solana (SOLUSD Perpetual)",
    "XAUTUSD": "Gold (XAUT/Tether Gold Perpetual)",
    "SLVONUSD": "Silver (iShares Silver ONDO Perpetual)",
    "QQQBUSD": "Nasdaq 100 (QQQ bStocks Perpetual)",
    "NVDABUSD": "NVIDIA (NVDA bStocks Perpetual)",
    "ANTBUSD": "Anthropic (ANT bStocks Perpetual)",
    "GOOGLBUSD": "Alphabet / Google (GOOGL bStocks Perpetual)",
    "TSLABUSD": "Tesla (TSLA bStocks Perpetual)",
    "MSFTBUSD": "Microsoft (MSFT bStocks Perpetual)",
    "AAPLBUSD": "Apple (AAPL bStocks Perpetual)",
    "AMZNBUSD": "Amazon (AMZN bStocks Perpetual)",
    "METABUSD": "Meta (META bStocks Perpetual)",
}

RESOLUTIONS = {
    # >= 300 closed bars each: the strategy window (strategy_core.TRAIL_WINDOW_*),
    # identical to what the backtest analyzes at every bar.
    "4h": 3600 * 24 * 56,   # ~56 days of 4h candles (~336 bars) - higher-timeframe trend
    "1h": 3600 * 24 * 15,   # ~15 days of 1h candles (~360 bars) - structure, levels and entries
    "15m": 3600 * 24 * 3,   # ~3 days of 15m candles (~288 bars) - entry trigger
}


def fetch_candles(symbol, resolution, lookback_seconds):
    end = int(time.time())
    start = end - lookback_seconds
    url = f"{BASE}/history/candles"
    params = {"resolution": resolution, "symbol": symbol, "start": start, "end": end}
    r = requests.get(url, params=params, timeout=30)
    r.raise_for_status()
    data = r.json()
    if not data.get("success"):
        raise RuntimeError(f"API error for {symbol} {resolution}: {data}")
    rows = data["result"]
    df = pd.DataFrame(rows)
    df = df.sort_values("time").reset_index(drop=True)
    df["datetime"] = pd.to_datetime(df["time"], unit="s", utc=True)
    df = df[["datetime", "open", "high", "low", "close", "volume"]]
    return df


def fetch_ticker(symbol):
    url = f"{BASE}/tickers/{symbol}"
    r = requests.get(url, timeout=30)
    r.raise_for_status()
    return r.json()["result"]


def main():
    out_dir = os.path.join(os.path.dirname(__file__), "data")
    os.makedirs(out_dir, exist_ok=True)
    summary = {}
    for symbol in ASSETS:
        summary[symbol] = {}
        for res, lookback in RESOLUTIONS.items():
            df = fetch_candles(symbol, res, lookback)
            fname = os.path.join(out_dir, f"{symbol}_{res}.csv")
            df.to_csv(fname, index=False)
            print(f"{symbol} {res}: {len(df)} candles -> {fname}")
        ticker = fetch_ticker(symbol)
        summary[symbol]["ticker"] = ticker
        time.sleep(0.3)
    analysis_store.save_tickers(summary)
    print("Done fetching all data.")


if __name__ == "__main__":
    main()
