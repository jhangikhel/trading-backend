import json
import os
from datetime import datetime, timezone

DATA_DIR = os.path.join(os.path.dirname(__file__), "data")


def days_left(expiry_iso):
    exp = datetime.fromisoformat(expiry_iso.replace("Z", "+00:00"))
    now = datetime.now(timezone.utc)
    delta = exp - now
    hrs = delta.total_seconds() / 3600
    if hrs < 24:
        return f"{hrs:.0f}h"
    return f"{hrs/24:.1f}d"


def breakeven(strike, premium, is_call):
    strike = float(strike)
    premium = float(premium)
    return strike + premium if is_call else strike - premium


def main():
    with open(os.path.join(DATA_DIR, "options_plan.json")) as f:
        opt = json.load(f)
    with open(os.path.join(DATA_DIR, "plans.json")) as f:
        plans = json.load(f)

    rows = []
    for sym in ["BTCUSD", "ETHUSD", "XAUTUSD"]:
        if sym not in opt or opt[sym] is None:
            continue  # no listed options chain available for this underlying right now
        plan = plans[sym]["plan"]
        bias = plan["bias"]
        spot = opt[sym]["spot"]
        for horizon in ["fast", "swing"]:
            c = opt[sym]["chain"][horizon]["call_atm"]
            p = opt[sym]["chain"][horizon]["put_atm"]
            if not c or not p:
                continue
            exp = c["expiry"]
            rows.append({
                "symbol": sym, "bias": bias, "spot": spot, "horizon": horizon,
                "expiry": exp, "days_left": days_left(exp),
                "call_symbol": c["symbol"], "call_strike": c["strike"], "call_premium": c["mark_price"],
                "call_delta": c["delta"], "call_be": breakeven(c["strike"], c["mark_price"], True),
                "put_symbol": p["symbol"], "put_strike": p["strike"], "put_premium": p["mark_price"],
                "put_delta": p["delta"], "put_be": breakeven(p["strike"], p["mark_price"], False),
                "buy_entry": plan["buy_entry"], "buy_sl": plan["buy_sl"], "buy_t1": plan["buy_t1"], "buy_t2": plan["buy_t2"],
                "sell_entry": plan["sell_entry"], "sell_sl": plan["sell_sl"], "sell_t1": plan["sell_t1"], "sell_t2": plan["sell_t2"],
            })

    with open(os.path.join(DATA_DIR, "options_summary.json"), "w") as f:
        json.dump(rows, f, indent=2, default=str)

    for r in rows:
        print(f"\n{r['symbol']} [{r['horizon']}] spot={r['spot']:.2f} bias={r['bias']}")
        print(f"  Expiry: {r['expiry']} ({r['days_left']} left)")
        print(f"  CALL {r['call_symbol']}: premium~{float(r['call_premium']):.2f}, delta={float(r['call_delta']):.2f}, breakeven={r['call_be']:.2f}")
        print(f"  PUT  {r['put_symbol']}: premium~{float(r['put_premium']):.2f}, delta={float(r['put_delta']):.2f}, breakeven={r['put_be']:.2f}")
    return rows


if __name__ == "__main__":
    main()
