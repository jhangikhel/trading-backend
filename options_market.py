"""
Options market data (Delta Exchange India, public endpoints - no keys needed)
==============================================================================
Delta lists options on BTC, ETH and XAUT (Gold). Prices (bid/ask/mark) are
quoted in USD per 1 unit of the underlying coin; one contract is
`contract_value` coins (0.001 BTC, 0.01 ETH, 0.001 XAUT), so the premium of
one contract = price * contract_value.

Everything here is read-only and cached briefly so a dashboard refreshing
every few seconds can't hammer the exchange:
  products (strikes/expiries)  5 minutes
  tickers (quotes, IV, greeks) 5 seconds
"""
import threading
import time
from datetime import datetime, timezone

import requests

import fetch_data

BASE = fetch_data.BASE
UNDERLYINGS = {"BTC": "BTCUSD", "ETH": "ETHUSD", "XAUT": "XAUTUSD"}  # option underlying -> perp watched
LABELS = {"BTC": "Bitcoin", "ETH": "Ethereum", "XAUT": "Gold (XAUT)"}
PRODUCTS_TTL = 300
TICKERS_TTL = 5

_lock = threading.Lock()
_products = {"at": 0.0, "items": []}
_tickers = {}  # underlying -> {"at", "items": {symbol: ticker}}


class OptionsDataError(RuntimeError):
    pass


def _get(path, params=None):
    r = requests.get(f"{BASE}{path}", params=params, timeout=20)
    r.raise_for_status()
    data = r.json()
    if not data.get("success", True):
        raise OptionsDataError(f"Delta API error on {path}: {data.get('error')}")
    return data


def _f(v):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f == f else None  # drop NaN


def _parse_time(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def products():
    """All live option products (cached)."""
    with _lock:
        if time.time() - _products["at"] < PRODUCTS_TTL and _products["items"]:
            return _products["items"]
    items, after = [], None
    for _ in range(20):
        params = {"contract_types": "call_options,put_options", "states": "live", "page_size": 500}
        if after:
            params["after"] = after
        data = _get("/products", params)
        items += data["result"]
        after = (data.get("meta") or {}).get("after")
        if not after:
            break
    parsed = []
    for p in items:
        u = (p.get("underlying_asset") or {}).get("symbol")
        if u not in UNDERLYINGS:
            continue
        parsed.append({
            "product_id": p["id"], "symbol": p["symbol"], "underlying": u,
            "option_type": "call" if p["contract_type"] == "call_options" else "put",
            "strike": _f(p["strike_price"]), "expiry": p["settlement_time"],
            "contract_value": _f(p.get("contract_value")) or 0.0, "tick_size": _f(p.get("tick_size")) or 0.1,
            "trading_status": p.get("trading_status"),
            # fee = min(taker rate x underlying notional, premium cap x premium)
            "taker_commission_rate": _f(p.get("taker_commission_rate")),
            "premium_commission_rate": _f((p.get("product_specs") or {}).get("premium_commission_rate")),
        })
    with _lock:
        _products.update(at=time.time(), items=parsed)
    return parsed


def product(symbol):
    for p in products():
        if p["symbol"] == symbol:
            return p
    # A just-listed option may not be in the cache yet.
    with _lock:
        _products["at"] = 0.0
    for p in products():
        if p["symbol"] == symbol:
            return p
    raise OptionsDataError(f"Unknown or expired option {symbol}")


def _ticker_view(t):
    q = t.get("quotes") or {}
    g = t.get("greeks") or {}
    return {
        "bid": _f(q.get("best_bid")), "ask": _f(q.get("best_ask")), "mark": _f(t.get("mark_price")),
        "bid_size": _f(q.get("bid_size")), "ask_size": _f(q.get("ask_size")),
        "iv": _f(q.get("mark_iv") or t.get("mark_vol")), "bid_iv": _f(q.get("bid_iv")), "ask_iv": _f(q.get("ask_iv")),
        "delta": _f(g.get("delta")), "gamma": _f(g.get("gamma")), "theta": _f(g.get("theta")),
        "vega": _f(g.get("vega")), "oi": _f(t.get("oi")), "spot": _f(t.get("spot_price")),
    }


def tickers(underlying):
    """{symbol: quote view} for every option on `underlying` (cached 5 s)."""
    with _lock:
        c = _tickers.get(underlying)
        if c and time.time() - c["at"] < TICKERS_TTL:
            return c["items"]
    data = _get("/tickers", {"contract_types": "call_options,put_options", "underlying_asset_symbols": underlying})
    items = {t["symbol"]: _ticker_view(t) for t in data["result"]}
    with _lock:
        _tickers[underlying] = {"at": time.time(), "items": items}
    return items


def quote(symbol):
    """Fresh quote for one option (not cached - used right before orders)."""
    t = _get(f"/tickers/{symbol}")["result"]
    return _ticker_view(t)


def spot(underlying):
    """Underlying price: the perp mark price (what triggers watch)."""
    return float(fetch_data.fetch_ticker(UNDERLYINGS[underlying])["mark_price"])


def check_underlying(underlying):
    u = (underlying or "").upper()
    if u not in UNDERLYINGS:
        raise OptionsDataError(f"underlying must be one of {list(UNDERLYINGS)}")
    return u


def expiries(underlying):
    u = check_underlying(underlying)
    now = datetime.now(timezone.utc)
    out = {}
    for p in products():
        if p["underlying"] != u:
            continue
        e = p["expiry"]
        if _parse_time(e) <= now:
            continue
        out.setdefault(e, 0)
        out[e] += 1
    return [{"expiry": e, "hours_left": round((_parse_time(e) - now).total_seconds() / 3600, 1), "contracts": n}
            for e, n in sorted(out.items())]


def chain(underlying, expiry):
    """Calls and puts by strike for one expiry, with quotes and greeks."""
    u = check_underlying(underlying)
    rows = {}
    contract_value = None
    for p in products():
        if p["underlying"] != u or p["expiry"] != expiry:
            continue
        contract_value = p["contract_value"]
        rows.setdefault(p["strike"], {"strike": p["strike"], "call": None, "put": None})
        rows[p["strike"]][p["option_type"]] = {
            "symbol": p["symbol"], "product_id": p["product_id"], "trading_status": p["trading_status"]}
    if not rows:
        raise OptionsDataError(f"No {u} options expire at {expiry}")
    quotes = tickers(u)
    spot_price = None
    for row in rows.values():
        for side in ("call", "put"):
            if row[side]:
                q = quotes.get(row[side]["symbol"]) or {}
                row[side].update(q)
                spot_price = spot_price or q.get("spot")
    try:
        spot_price = spot(u)
    except Exception:
        pass
    strikes = sorted(rows)
    atm = min(strikes, key=lambda k: abs(k - spot_price)) if spot_price else None
    return {
        "underlying": u, "label": LABELS[u], "watch_symbol": UNDERLYINGS[u], "expiry": expiry,
        "hours_left": round((_parse_time(expiry) - datetime.now(timezone.utc)).total_seconds() / 3600, 2),
        "spot": spot_price, "atm_strike": atm, "contract_value": contract_value,
        "rows": [rows[k] for k in strikes], "ts": datetime.now(timezone.utc).isoformat(),
    }


def option_view(symbol):
    """Product + fresh quote for one option (pricing details panel)."""
    p = product(symbol)
    q = quote(symbol)
    return {**p, **q, "label": LABELS[p["underlying"]], "watch_symbol": UNDERLYINGS[p["underlying"]]}


CANDLE_RES = {"15m": 900, "1h": 3600, "4h": 14400, "1d": 86400}


def candles(underlying, resolution="1h", bars=120):
    """OHLC of the underlying perp for the price chart."""
    u = check_underlying(underlying)
    if resolution not in CANDLE_RES:
        raise OptionsDataError(f"resolution must be one of {list(CANDLE_RES)}")
    bars = max(20, min(int(bars), 500))
    end = int(time.time())
    start = end - CANDLE_RES[resolution] * bars
    data = _get("/history/candles", {"resolution": resolution, "symbol": UNDERLYINGS[u], "start": start, "end": end})
    rows = sorted(data["result"], key=lambda c: c["time"])
    return [{"t": c["time"], "o": _f(c["open"]), "h": _f(c["high"]), "l": _f(c["low"]), "c": _f(c["close"])} for c in rows]


def settlement_price(underlying, expiry_iso):
    """Approximate settlement price: close of the perp's 1-minute candle at
    the expiry time (Delta settles on its index; this is within a few USD)."""
    t = int(_parse_time(expiry_iso).timestamp())
    data = _get("/history/candles", {"resolution": "1m", "symbol": UNDERLYINGS[underlying],
                                     "start": t - 120, "end": t + 60})
    rows = [c for c in data["result"] if c["time"] <= t] or data["result"]
    if not rows:
        raise OptionsDataError("no candle at expiry")
    return float(sorted(rows, key=lambda c: c["time"])[-1]["close"])
