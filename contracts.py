"""
Contract sizes (Delta Exchange "contract_value")
==================================================
Live positions are opened in contracts (lots) - see trading_scheduler.py and
price_triggers.py: lots = units / contract_value. Every P&L calculation on a
live position must convert back: units = lots * contract_value. Paper
positions are already stored in underlying units.

Values come from Delta's public product endpoint and are cached for the life
of the process. If the exchange can't be reached, the last known values below
are used so closing a position never fails over a lookup.
"""
import threading

import requests

import fetch_data

# Last known values (GET /v2/products/{symbol} -> contract_value), Dec 2026.
FALLBACK_CONTRACT_VALUES = {
    "BTCUSD": 0.001,
    "ETHUSD": 0.01,
    "SOLUSD": 1.0,
    "XAUTUSD": 0.001,
    "SLVONUSD": 0.1,
    "QQQBUSD": 0.01,
    "NVDABUSD": 0.01,
    "ANTBUSD": 0.1,
    "GOOGLBUSD": 0.01,
    "TSLABUSD": 0.01,
    "MSFTBUSD": 0.01,
    "AAPLBUSD": 0.01,
    "AMZNBUSD": 0.01,
    "METABUSD": 0.01,
}

_cache = {}
_lock = threading.Lock()


def contract_value(symbol):
    """Underlying units per contract for `symbol` (cached)."""
    with _lock:
        if symbol in _cache:
            return _cache[symbol]
    try:
        r = requests.get(f"{fetch_data.BASE}/products/{symbol}", timeout=10)
        r.raise_for_status()
        value = float(r.json()["result"].get("contract_value") or 0)
        if value <= 0:
            raise ValueError("missing contract_value")
    except Exception:
        if symbol not in FALLBACK_CONTRACT_VALUES:
            raise
        return FALLBACK_CONTRACT_VALUES[symbol]  # not cached: retry the API next time
    with _lock:
        _cache[symbol] = value
    return value


def is_paper_position(order_ids, default=None):
    """True if a position was opened in paper mode (order_ids carries
    "paper": true), False if it holds real exchange order ids, `default`
    if there's nothing to go on (empty/missing order_ids)."""
    if isinstance(order_ids, str):
        import json
        try:
            order_ids = json.loads(order_ids)
        except ValueError:
            order_ids = None
    if isinstance(order_ids, dict) and order_ids:
        return bool(order_ids.get("paper"))
    return default


def units(symbol, size, is_paper):
    """Position size in underlying units (coins), whichever way it's stored."""
    return size if is_paper else size * contract_value(symbol)
