"""Pull live BTC / ETH / Gold(XAUT) option chains from Delta Exchange and
pick the most relevant Call/Put strikes + expiries for the price-action
trade plan already produced (data/plans.json)."""
import requests
import json
import os
from datetime import datetime, timezone, timedelta

BASE = "https://api.india.delta.exchange/v2"
DATA_DIR = os.path.join(os.path.dirname(__file__), "data")


def get_products():
    r = requests.get(f"{BASE}/products", params={"page_size": 1000, "contract_types": "call_options,put_options"}, timeout=30)
    r.raise_for_status()
    return r.json()["result"]


def get_ticker(symbol):
    r = requests.get(f"{BASE}/tickers/{symbol}", timeout=30)
    r.raise_for_status()
    d = r.json()
    if not d.get("success"):
        return None
    return d["result"]


def nearest_strike(products, underlying, expiry, target_price, opt_type):
    cands = [p for p in products if p["underlying_asset"]["symbol"] == underlying
             and p["settlement_time"] == expiry and p["contract_type"] == opt_type]
    if not cands:
        return None
    best = min(cands, key=lambda p: abs(float(p["strike_price"]) - target_price))
    return best


def pick_expiries(products, underlying):
    """Dynamically select a 'fast' (nearest available) and 'swing' (closest
    to 7 days out, falling back to whatever is available) expiry for this
    underlying - computed fresh from the live products list every call, so
    this never goes stale no matter when the API is invoked."""
    now = datetime.now(timezone.utc)
    exps = sorted(set(
        p["settlement_time"] for p in products
        if p["underlying_asset"]["symbol"] == underlying
    ))
    future = [e for e in exps if datetime.fromisoformat(e.replace("Z", "+00:00")) > now]
    if not future:
        return None, None
    fast = future[0]
    target_dt = now + timedelta(days=7)
    far_enough = [e for e in future if datetime.fromisoformat(e.replace("Z", "+00:00")) >= now + timedelta(days=5)]
    if far_enough:
        swing = min(far_enough, key=lambda e: abs((datetime.fromisoformat(e.replace("Z", "+00:00")) - target_dt).total_seconds()))
    else:
        swing = future[-1]
    return swing, fast


def main():
    products = get_products()
    with open(os.path.join(DATA_DIR, "plans.json")) as f:
        plans = json.load(f)

    spot = {
        "BTCUSD": get_ticker("BTCUSD")["mark_price"],
        "ETHUSD": get_ticker("ETHUSD")["mark_price"],
        "XAUTUSD": get_ticker("XAUTUSD")["mark_price"],
    }
    spot = {k: float(v) for k, v in spot.items()}
    print("Spot:", spot)

    underlyings = {"BTCUSD": "BTC", "ETHUSD": "ETH", "XAUTUSD": "XAUT"}
    configs = []
    for sym, underlying in underlyings.items():
        swing_exp, fast_exp = pick_expiries(products, underlying)
        if swing_exp is None:
            print(f"No listed options expiries found for {underlying} - skipping")
            continue
        configs.append((sym, underlying, swing_exp, fast_exp))

    out = {}
    for sym, underlying, swing_exp, fast_exp in configs:
        plan = plans[sym]["plan"]
        px = spot[sym]
        res = {}
        for label, expiry in [("swing", swing_exp), ("fast", fast_exp)]:
            call_atm = nearest_strike(products, underlying, expiry, px, "call_options")
            put_atm = nearest_strike(products, underlying, expiry, px, "put_options")
            call_t = nearest_strike(products, underlying, expiry, plan["buy_t2"], "call_options")
            put_t = nearest_strike(products, underlying, expiry, plan["sell_t2"], "put_options")

            def ticker_info(p):
                if not p:
                    return None
                t = get_ticker(p["symbol"])
                if not t:
                    return None
                return {
                    "symbol": p["symbol"],
                    "strike": p["strike_price"],
                    "expiry": p["settlement_time"],
                    "mark_price": t.get("mark_price"),
                    "best_bid": t.get("quotes", {}).get("best_bid"),
                    "best_ask": t.get("quotes", {}).get("best_ask"),
                    "delta": (t.get("greeks") or {}).get("delta") if t.get("greeks") else None,
                    "iv": (t.get("greeks") or {}).get("spot_iv") if t.get("greeks") else t.get("mark_vol"),
                }

            res[label] = {
                "expiry": expiry,
                "call_atm": ticker_info(call_atm),
                "put_atm": ticker_info(put_atm),
                "call_near_target": ticker_info(call_t),
                "put_near_target": ticker_info(put_t),
            }
        out[sym] = {"spot": px, "bias": plan["bias"], "chain": res}
        print(f"\n=== {sym} spot={px} bias={plan['bias']} ===")
        print(json.dumps(res, indent=2, default=str))

    with open(os.path.join(DATA_DIR, "options_plan.json"), "w") as f:
        json.dump(out, f, indent=2, default=str)


if __name__ == "__main__":
    main()

