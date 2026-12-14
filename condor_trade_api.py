"""Take the live report's iron condor as one trade (Charts page button).

    GET  /options/condor/{symbol}/quote?lots=N   the report's 4 legs re-quoted live:
                                                 net credit, max profit / loss in USD,
                                                 breakevens, fees
    POST /options/condor/{symbol}/open           open all 4 legs (body: lots, confirm)

The legs and expiry are the ones printed in the latest live report
(analysis_store.load_iron_condors); prices are the live bid / ask at click
time. Protection legs are bought first, then the short legs are sold, so a
short leg is never held uncovered. If any leg does not fill completely, every
leg that did fill is closed again ("undone") so no half condor is left open.
After it opens the four legs are ordinary option positions: closed manually.

Logged to the decision log as OPTION_CONDOR_OPENED / OPTION_CONDOR_FAILED
(shown on the Trade Logs page); each leg also logs its own OPTION_BUY / SELL.
"""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

import analysis_store
import app_logger
import options_market as om
import options_trading as ot
import risk_manager as rm

router = APIRouter(prefix="/options/condor", tags=["options"])

UNDERLYINGS = ("BTCUSD", "ETHUSD", "XAUTUSD")
# (report key, label, action): protection first, then income legs.
LEGS = (("long_put", "Long Put (protection)", "buy"),
        ("long_call", "Long Call (protection)", "buy"),
        ("short_put", "Short Put (income)", "sell"),
        ("short_call", "Short Call (income)", "sell"))


class OpenIn(BaseModel):
    lots: int = Field(1, ge=1, le=1000)
    confirm: bool = False


def _condor(symbol):
    if symbol not in UNDERLYINGS:
        raise HTTPException(404, f"No listed options for {symbol}")
    c = analysis_store.load_iron_condors().get(symbol)
    if not c:
        raise HTTPException(404, f"The latest live report has no iron condor for {symbol} - regenerate the report.")
    return c


def _expiry(c):
    try:
        return datetime.fromisoformat(str(c["expiry"]).replace("Z", "+00:00"))
    except (KeyError, ValueError):
        return None


def build_quote(symbol, lots):
    """Live prices for the report's condor and the resulting P&L for `lots`."""
    c = _condor(symbol)
    exp = _expiry(c)
    expired = bool(exp and exp <= datetime.now(timezone.utc))
    legs, problems, credit, fees, cv = [], [], 0.0, 0.0, None

    def fetch(sym):  # product + fresh quote, or the error
        try:
            return om.product(sym), om.quote(sym)
        except Exception as e:  # expired / delisted / network
            return e

    def fetch_spot():
        try:
            return om.spot(c.get("underlying"))
        except Exception:
            return None

    syms = [((c.get("legs") or {}).get(key) or {}).get("symbol") for key, _, _ in LEGS]
    with ThreadPoolExecutor(max_workers=5) as pool:  # 5 independent Delta calls: ~1s instead of ~6s
        spot_f = pool.submit(fetch_spot)
        fetched = dict(zip(syms, pool.map(lambda x: fetch(x) if x else None, syms)))
        spot = spot_f.result()

    for (key, label, action), sym in zip(LEGS, syms):
        leg = {"leg": key, "label": label, "action": action, "symbol": sym, "strike": None,
               "bid": None, "ask": None, "price": None}
        if not sym:
            problems.append(f"{label}: missing in the report")
            legs.append(leg)
            continue
        got = fetched.get(sym)
        if isinstance(got, Exception) or got is None:
            problems.append(f"{label} {sym}: {got}")
            legs.append(leg)
            continue
        p, q = got
        price = q.get("ask") if action == "buy" else q.get("bid")
        leg.update(strike=p["strike"], bid=q.get("bid"), ask=q.get("ask"), price=price,
                   contract_value=p["contract_value"])
        cv = cv or p["contract_value"]
        if not price:
            problems.append(f"{label} {sym}: no {'offer' if action == 'buy' else 'bid'} right now")
        else:
            credit += price if action == "sell" else -price
            fees += ot.estimate_fee(p, price, lots, q.get("spot"))
        legs.append(leg)

    strikes = {l["leg"]: l["strike"] for l in legs}
    out = {"symbol": symbol, "underlying": c.get("underlying"), "expiry": c.get("expiry"), "expired": expired,
           "lots": lots, "mode": rm.get_mode(), "spot": spot, "legs": legs, "problems": problems,
           "report_credit": c.get("net_credit") or c.get("max_profit")}
    complete = not problems and not expired and cv and all(v is not None for v in strikes.values())
    if complete:
        width = max(strikes["short_put"] - strikes["long_put"], strikes["long_call"] - strikes["short_call"])
        units = cv * lots  # underlying units per leg
        out.update({
            "net_credit": round(credit, 6),                    # per 1 unit of the underlying
            "max_profit_usd": round(credit * units, 2),        # kept if price expires inside the short strikes
            "max_loss_usd": round((width - credit) * units, 2),  # beyond a long strike at expiry
            "fees_usd": round(fees, 2),
            "breakevens": [round(strikes["short_put"] - credit, 2), round(strikes["short_call"] + credit, 2)],
            "profit_zone": [strikes["short_put"], strikes["short_call"]],
            "contract_value": cv,
        })
        if credit <= 0:
            out["problems"].append("No net credit at live prices - the condor would not pay anything.")
    out["can_open"] = complete and credit > 0
    return out


def _register(symbol, lots, q, fills):
    """Hands the opened condor to the adjustment manager (condor_manager,
    when it exists): it links the 4 leg positions. Never fails the trade."""
    try:
        import condor_manager
    except ImportError:
        return None
    try:
        return condor_manager.register(symbol, lots, q, fills)
    except Exception as e:
        app_logger.log_error("options", f"Iron condor {symbol} opened but not registered for adjustments: {e}")
        return None


@router.get("/{symbol}/quote", summary="The report's iron condor re-quoted live, with max profit / loss for N lots")
def quote(symbol: str, lots: int = Query(1, ge=1, le=1000)):
    return build_quote(symbol.upper(), lots)


@router.post("/{symbol}/open", summary="Open the report's iron condor: all 4 legs, or none")
def open_condor(symbol: str, body: OpenIn):
    symbol = symbol.upper()
    if not body.confirm:
        raise HTTPException(400, "Confirm the trade first (confirm=true).")
    q = build_quote(symbol, body.lots)
    if not q["can_open"]:
        raise HTTPException(409, "Can't open this condor now: " + ("; ".join(q["problems"]) or "expired"))

    filled = []   # (leg, action, contracts) that went through
    fills = []    # the same, as dicts with the position ids (for the condor manager)
    failure = None
    for leg in q["legs"]:
        try:
            r = ot.place_order(leg["symbol"], leg["action"], body.lots, source="condor",
                               note=f"Iron condor {symbol} - {leg['label']}", skip_confirmation=True)
        except ot.OptionsError as e:
            failure = f"{leg['label']} {leg['symbol']}: {e}"
            break
        if not r.get("fill"):  # live IOC order with nothing filled
            failure = f"{leg['label']} {leg['symbol']}: {r.get('message') or 'nothing filled'}"
            break
        got = int(r["fill"].get("contracts") or 0)
        filled.append((leg, leg["action"], got))
        fills.append({"leg": leg["leg"], "symbol": leg["symbol"], "action": leg["action"], "contracts": got,
                      "position_id": (r.get("position") or {}).get("id"), "price": r["fill"].get("price")})
        if got < body.lots:
            failure = f"{leg['label']} {leg['symbol']}: only {got} of {body.lots} filled"
            break

    if failure is None:
        text = (f"{q['mode'].upper()} iron condor {symbol} x{body.lots}: "
                + ", ".join(f"{l['action']} {l['symbol']}" for l in q["legs"])
                + f" - credit ~{q['max_profit_usd']:.2f} USD, max loss ~{q['max_loss_usd']:.2f} USD")
        rm.log_decision(symbol, "OPTION_CONDOR_OPENED", text,
                        {"lots": body.lots, "legs": [l["symbol"] for l in q["legs"]],
                         "max_profit_usd": q["max_profit_usd"], "max_loss_usd": q["max_loss_usd"]})
        app_logger.log_info("options", text)
        return {"ok": True, "message": text, "quote": q, "condor_id": _register(symbol, body.lots, q, fills)}

    # Undo: close every leg that filled, newest first.
    undone, undo_errors = [], []
    for leg, action, contracts in reversed(filled):
        back = "sell" if action == "buy" else "buy"
        try:
            ot.place_order(leg["symbol"], back, contracts, source="condor",
                           note=f"Undo iron condor {symbol} - {leg['label']}", skip_confirmation=True)
            undone.append(leg["symbol"])
        except ot.OptionsError as e:
            undo_errors.append(f"{leg['symbol']}: {e}")
    text = (f"Iron condor {symbol} x{body.lots} not opened - {failure}. "
            + (f"Undid {len(undone)} filled leg(s): {', '.join(undone)}. " if undone else "No leg had filled. ")
            + (f"COULD NOT UNDO: {'; '.join(undo_errors)} - close these on the Options page. " if undo_errors else ""))
    rm.log_decision(symbol, "OPTION_CONDOR_FAILED", text, {"lots": body.lots, "failure": failure,
                                                           "undone": undone, "undo_errors": undo_errors})
    app_logger.log_error("options", text)
    raise HTTPException(409 if not undo_errors else 500, text)
