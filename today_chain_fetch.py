"""Pull every strike's live quote for today's (0DTE) BTC and ETH option
expiry, and analyze which strike is the best premium to SELL based on:
  - distance from spot (expressed via delta, a probability-of-ITM proxy)
  - premium collected
  - alignment with the current price-action bias/structure (support/
    resistance zones from data/plans.json)
"""
import requests
import json
import os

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
    return d["result"] if d.get("success") else None


def main():
    products = get_products()
    today_expiry_btc = "2026-10-07T12:00:00Z"
    today_expiry_eth = "2026-10-07T12:00:00Z"

    with open(os.path.join(DATA_DIR, "plans.json")) as f:
        plans = json.load(f)

    results = {}
    for sym, underlying, expiry in [("BTCUSD", "BTC", today_expiry_btc), ("ETHUSD", "ETH", today_expiry_eth)]:
        plan = plans[sym]["plan"]
        spot = plan["current_price"]
        contracts = [p for p in products if p["underlying_asset"]["symbol"] == underlying and p["settlement_time"] == expiry]
        rows = []
        for c in contracts:
            t = get_ticker(c["symbol"])
            if not t:
                continue
            q = t.get("quotes", {})
            greeks = t.get("greeks") or {}
            rows.append({
                "symbol": c["symbol"],
                "type": c["contract_type"],
                "strike": float(c["strike_price"]),
                "mark_price": float(t["mark_price"]) if t.get("mark_price") else None,
                "best_bid": float(q["best_bid"]) if q.get("best_bid") else None,
                "best_ask": float(q["best_ask"]) if q.get("best_ask") else None,
                "delta": float(greeks["delta"]) if greeks.get("delta") else None,
                "gamma": float(greeks["gamma"]) if greeks.get("gamma") else None,
                "theta": float(greeks["theta"]) if greeks.get("theta") else None,
                "iv": float(q["mark_iv"]) if q.get("mark_iv") else None,
                "oi": float(c.get("open_interest", 0)) if c.get("open_interest") else None,
            })
        results[sym] = {"spot": spot, "bias": plan["bias"], "confluence": plan["confluence"],
                         "support_1h": plan["support_1h"], "resistance_1h": plan["resistance_1h"],
                         "rows": sorted(rows, key=lambda x: x["strike"])}
        print(f"{sym}: {len(rows)} contracts fetched")

    with open(os.path.join(DATA_DIR, "today_chain.json"), "w") as f:
        json.dump(results, f, indent=2, default=str)
    return results


if __name__ == "__main__":
    main()
