"""
Iron Condor Builder
====================
Constructs a defined-risk Iron Condor (Sell OTM Call + Sell OTM Put, each
hedged with a further OTM long Call/Put) for every underlying that has a
listed options chain on Delta Exchange (currently BTC, ETH, Gold/XAUT).

Strike selection logic (price-action driven, not random deltas):
  - Short Call strike = nearest listed strike AT or ABOVE the 1H
    resistance zone (the ceiling price action is expected to respect).
  - Short Put strike  = nearest listed strike AT or BELOW the 1H
    support zone (the floor price action is expected to respect).
  - Long Call / Long Put = the next listed strike further out-of-the-money
    (one strike-width further) - this caps max loss (defined-risk condor).

This matches the "RANGE / NEUTRAL" read already produced by the
multi-timeframe price-action engine: an Iron Condor is a range-bound,
theta-positive strategy, so it is best suited to instruments currently
NOT showing a strong 4H trend (see analyze.py confluence field).
"""
import requests
import json
import os
from datetime import datetime, timezone, timedelta

BASE = "https://api.india.delta.exchange/v2"
DATA_DIR = os.path.join(os.path.dirname(__file__), "data")

UNDERLYINGS = {"BTCUSD": "BTC", "ETHUSD": "ETH", "XAUTUSD": "XAUT"}


def get_products():
    r = requests.get(f"{BASE}/products", params={"page_size": 1000, "contract_types": "call_options,put_options"}, timeout=30)
    r.raise_for_status()
    return r.json()["result"]


def get_ticker(symbol):
    r = requests.get(f"{BASE}/tickers/{symbol}", timeout=30)
    r.raise_for_status()
    d = r.json()
    return d["result"] if d.get("success") else None


def pick_swing_expiry(products, underlying):
    """Dynamically pick an expiry ~7 days out (falling back to whatever is
    available) - computed fresh every call so this never goes stale."""
    now = datetime.now(timezone.utc)
    exps = sorted(set(
        p["settlement_time"] for p in products
        if p["underlying_asset"]["symbol"] == underlying
    ))
    future = [e for e in exps if datetime.fromisoformat(e.replace("Z", "+00:00")) > now]
    if not future:
        return None
    target_dt = now + timedelta(days=7)
    far_enough = [e for e in future if datetime.fromisoformat(e.replace("Z", "+00:00")) >= now + timedelta(days=5)]
    if far_enough:
        return min(far_enough, key=lambda e: abs((datetime.fromisoformat(e.replace("Z", "+00:00")) - target_dt).total_seconds()))
    return future[-1]


def strikes_for(products, underlying, expiry, opt_type):
    cands = [p for p in products if p["underlying_asset"]["symbol"] == underlying
             and p["settlement_time"] == expiry and p["contract_type"] == opt_type]
    return sorted(set(float(p["strike_price"]) for p in cands)), {float(p["strike_price"]): p["symbol"] for p in cands}


def find_product_at(strike_map, strike):
    return strike_map.get(strike)


def build_condor(symbol, underlying, expiry, products, h1_support, h1_resistance):
    call_strikes, call_map = strikes_for(products, underlying, expiry, "call_options")
    put_strikes, put_map = strikes_for(products, underlying, expiry, "put_options")
    if not call_strikes or not put_strikes:
        return None

    # Short call: nearest listed strike >= resistance zone ceiling
    short_call_strike = min([s for s in call_strikes if s >= h1_resistance], default=max(call_strikes))
    # Long call: next listed strike above the short call (wing)
    above = [s for s in call_strikes if s > short_call_strike]
    long_call_strike = min(above) if above else short_call_strike

    # Short put: nearest listed strike <= support zone floor
    short_put_strike = max([s for s in put_strikes if s <= h1_support], default=min(put_strikes))
    below = [s for s in put_strikes if s < short_put_strike]
    long_put_strike = max(below) if below else short_put_strike

    sc_sym = find_product_at(call_map, short_call_strike)
    lc_sym = find_product_at(call_map, long_call_strike)
    sp_sym = find_product_at(put_map, short_put_strike)
    lp_sym = find_product_at(put_map, long_put_strike)

    legs = {}
    for label, sym in [("short_call", sc_sym), ("long_call", lc_sym), ("short_put", sp_sym), ("long_put", lp_sym)]:
        t = get_ticker(sym)
        q = (t or {}).get("quotes", {})
        legs[label] = {
            "symbol": sym,
            "strike": None,
            "best_bid": float(q.get("best_bid")) if q.get("best_bid") else None,
            "best_ask": float(q.get("best_ask")) if q.get("best_ask") else None,
            "mark_price": float(t.get("mark_price")) if t and t.get("mark_price") else None,
            "delta": (t.get("greeks") or {}).get("delta") if t and t.get("greeks") else None,
        }
    legs["short_call"]["strike"] = short_call_strike
    legs["long_call"]["strike"] = long_call_strike
    legs["short_put"]["strike"] = short_put_strike
    legs["long_put"]["strike"] = long_put_strike

    # Conservative net credit: sell at bid, buy at ask
    sc_bid = legs["short_call"]["best_bid"] or legs["short_call"]["mark_price"]
    lc_ask = legs["long_call"]["best_ask"] or legs["long_call"]["mark_price"]
    sp_bid = legs["short_put"]["best_bid"] or legs["short_put"]["mark_price"]
    lp_ask = legs["long_put"]["best_ask"] or legs["long_put"]["mark_price"]

    call_credit = sc_bid - lc_ask
    put_credit = sp_bid - lp_ask
    net_credit = call_credit + put_credit

    call_width = long_call_strike - short_call_strike
    put_width = short_put_strike - long_put_strike

    max_profit = net_credit
    max_loss = max(call_width, put_width) - net_credit
    upper_breakeven = short_call_strike + net_credit
    lower_breakeven = short_put_strike - net_credit

    return {
        "symbol": symbol, "underlying": underlying, "expiry": expiry,
        "legs": legs,
        "call_width": call_width, "put_width": put_width,
        "call_credit": call_credit, "put_credit": put_credit,
        "net_credit": net_credit,
        "max_profit": max_profit, "max_loss": max_loss,
        "upper_breakeven": upper_breakeven, "lower_breakeven": lower_breakeven,
        "profit_zone": [short_put_strike, short_call_strike],
    }


def main():
    products = get_products()
    with open(os.path.join(DATA_DIR, "plans.json")) as f:
        plans = json.load(f)

    out = {}
    for symbol, underlying in UNDERLYINGS.items():
        expiry = pick_swing_expiry(products, underlying)
        if expiry is None:
            print(f"No listed options expiries found for {underlying} - skipping")
            continue
        plan = plans[symbol]["plan"]
        h1 = plans[symbol]["h1"]
        h1_support = h1["nearest_support"]
        h1_resistance = h1["nearest_resistance"]
        condor = build_condor(symbol, underlying, expiry, products, h1_support, h1_resistance)
        out[symbol] = condor
        print(f"\n=== {symbol} Iron Condor (expiry {expiry}) ===")
        print(json.dumps(condor, indent=2, default=str))

    with open(os.path.join(DATA_DIR, "iron_condors.json"), "w") as f:
        json.dump(out, f, indent=2, default=str)


if __name__ == "__main__":
    main()
