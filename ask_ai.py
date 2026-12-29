"""Ask AI (page /ask-ai): the AI's read of one coin's options market for the nearest expiry.

Per coin (BTC, ETH, XAUT) and the timeframe picked for it:
  * gather(): the coin's perp candles on that timeframe (150) and ATR(14); the nearest option expiry at least
    45 minutes away (today's, or tomorrow's once today's has expired) with its chain: ATM IV, the straddle and
    expected move, put/call open-interest ratio, max pain, the call and put walls (option_chain_levels.analyse),
    the 25-delta skew, realized volatility (1-hour candles of the last 7 days) and IV / RV, and the quotes and
    greeks of the strikes near the price; plus what the app's own strategies would trade now (their preview
    plans: Daily premium, the Iron condor section, the Gold condor section, Twin spreads,
    Ladder spreads, Price Action patterns).
  * prompt() / SCHEMA: what the AI is sent and the JSON it must answer with: a bias, stop-loss and targets T1-T3
    on the coin price for that timeframe, the best of the three strategies (scored), and the legs of a trade on
    that expiry.
  * check(): the AI's answer checked against the chain: levels on the wrong side of the price are dropped, each
    leg must be a listed strike of that expiry, the legs must make the structure named; the credit (sell at the
    bid, buy at the ask, and at the mark), width, max loss, break-evens, reward/risk and net greeks are worked
    out here, never taken from the AI.
Nothing is ordered: the answer is advice shown on the page.
"""
import json
import math
from datetime import datetime, timedelta, timezone

import daily_premium as dp
import gold_condor_paper as gcp
import iron_condor_paper as icp
import option_chain_levels as ocl
import options_market as om
import pattern_trades as pp
import trade_controls as tc
import ladder_spreads as ls
import twin_spreads as ts
import twin_spreads_bt as tsbt

COINS = ("BTC", "ETH", "XAUT")
TIMEFRAMES = tuple(om.CANDLE_RES)            # 15m 1h 4h 1d
BARS = 150                                  # candles sent to the AI
MIN_HOURS = 0.75                            # an expiry closer than this is skipped (as Daily premium's plan)
RV_BARS = 7 * 24                            # realized volatility: 1-hour candles of the last 7 days
TABLE_EM = 3.0                              # chain table: strikes within this many expected moves of the price
TABLE_MAX = 40                              # ... and at most this many, nearest the price
IST = timezone(timedelta(hours=5, minutes=30))
STRATEGIES = {"dp": "Daily premium", "ic": "Iron condor", "fly": "Iron butterfly", "none": "No trade"}
STRUCTURES = ("call_spread", "put_spread", "iron_condor", "iron_butterfly", "none")
# which structures each strategy trades (a mismatch with the pick is reported, not dropped)
STRATEGY_STRUCTURES = {"dp": ("call_spread", "put_spread"), "ic": ("iron_condor",), "fly": ("iron_butterfly",),
                       "none": ("none",)}


def _iso(t):
    return t.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse(s):
    return datetime.fromisoformat(str(s).replace("Z", "+00:00"))


def nearest_expiry(u, now=None):
    """The nearest expiry at least MIN_HOURS away (ISO string) and its hours left; (None, None) if none listed."""
    now = now or datetime.now(timezone.utc)
    for e in om.expiries(u):
        h = (_parse(e["expiry"]) - now).total_seconds() / 3600
        if h >= MIN_HOURS:
            return e["expiry"], round(h, 2)
    return None, None


def realized_vol(rows, seconds):
    """Annualized volatility of the close-to-close log returns of candles `seconds` long (None: too few)."""
    closes = [r["c"] for r in rows if r.get("c")]
    rets = [math.log(b / a) for a, b in zip(closes, closes[1:]) if a and b]
    if len(rets) < 10:
        return None
    m = sum(rets) / len(rets)
    var = sum((x - m) ** 2 for x in rets) / (len(rets) - 1)
    return math.sqrt(var) * math.sqrt(365 * 86400 / seconds)


def skew_25d(rows):
    """(25-delta put IV - 25-delta call IV, call strike, put strike): the options nearest delta +0.25 / -0.25."""
    calls = [(r["strike"], r["call"]) for r in rows if (r.get("call") or {}).get("delta") is not None
             and (r["call"].get("iv") or 0) > 0]
    puts = [(r["strike"], r["put"]) for r in rows if (r.get("put") or {}).get("delta") is not None
            and (r["put"].get("iv") or 0) > 0]
    if not calls or not puts:
        return None, None, None
    ck, cq = min(calls, key=lambda x: abs(x[1]["delta"] - 0.25))
    pk, pq = min(puts, key=lambda x: abs(x[1]["delta"] + 0.25))
    return pq["iv"] - cq["iv"], ck, pk


def chain_table(rows, spot, em):
    """The strikes near the price with both sides' quotes and greeks (what the AI picks its legs from)."""
    near = [r for r in rows if r.get("strike") is not None and (not em or abs(r["strike"] - spot) <= TABLE_EM * em)]
    near = sorted(sorted(near, key=lambda r: abs(r["strike"] - spot))[:TABLE_MAX], key=lambda r: r["strike"])
    keys = ("bid", "ask", "mark", "iv", "delta", "gamma", "theta", "vega", "oi")
    return [{"strike": r["strike"], **{f"{s}_{k}": (r.get(s) or {}).get(k) for s in ("call", "put") for k in keys}}
            for r in near]


def _plan_view(name, p):
    """A strategy's preview plan, short: its trade (legs, credit) or why it would not trade."""
    if not isinstance(p, dict):
        return {"strategy": name, "error": str(p)}
    legs = [{k: l.get(k) for k in ("leg", "action", "strike", "bid", "ask", "mark") if l.get(k) is not None}
            for l in p.get("legs") or []]
    out = {"strategy": name, "would_trade": not p.get("problems") and bool(legs), "problems": p.get("problems") or [],
           "expiry": p.get("expiry"), "legs": legs}
    for k in ("structure", "entry_time", "side", "trend", "credit", "width", "iv_rv", "atm_iv", "lots",
              "expected_move", "estimate", "max_loss_per_lot"):
        if p.get(k) is not None:
            out[k] = p[k]
    return out


def strategy_plans(u):
    """What the app's strategies would trade on `u` now (their preview routes); errors are kept as text."""
    out = []
    try:
        out.append(_plan_view("Daily premium (same-day credit spread)", dp.plan(u)))
    except Exception as e:
        out.append({"strategy": "Daily premium (same-day credit spread)", "error": str(e)})
    for sec in (icp.SECTION, gcp.SECTION):
        if u in sec.coins:
            try:
                out.append(_plan_view(f"{sec.title} section", sec.plan(u)))
            except Exception as e:
                out.append({"strategy": f"{sec.title} section", "error": str(e)})
    if u in tsbt.COINS:
        out += _ts_views(u, ts, "Twin spreads") + _ts_views(u, ls, "Ladder spreads")
    name = f"{pp.NAME} (4-hour futures breakouts, {pp.MODE})"
    try:
        out.append({"strategy": name, **pp.plan(u)})
    except Exception as e:
        out.append({"strategy": name, "error": str(e)})
    return out


def _ts_views(u, mod, title):
    """The spreads of Twin spreads / Ladder spreads' next entry on `u` (in the strategy's mode), each as a plan of its own."""
    name = f"{title} ({mod.get_settings().get('mode') or 'paper'})"
    try:
        p = mod.plan(u)
    except Exception as e:
        return [{"strategy": name, "error": str(e)}]
    chk = p.get("checks") or {}
    out = []
    for t in p.get("trades") or [{}]:
        v = _plan_view(f"{name}: {t.get('name') or 'no spread'}",
                       {**t, "expiry": p.get("expiry"), "entry_time": p.get("entry_time"), "estimate": p.get("estimate"),
                        "iv_rv": chk.get("iv_rv"), "expected_move": chk.get("expected_move"),
                        "problems": p.get("problems") or ([t["reason"]] if t.get("status") != "ready" and t.get("reason")
                                                          else [])})
        if t.get("status") != "ready":
            v["would_trade"] = False
        out.append(v)
    return out


def gather(u, timeframe, now=None):
    """Everything the AI is shown about one coin (raises tc.ControlError when the market can't be read)."""
    if u not in COINS:
        raise tc.ControlError(f"coin must be one of {list(COINS)}")
    if timeframe not in TIMEFRAMES:
        raise tc.ControlError(f"timeframe must be one of {list(TIMEFRAMES)}")
    now = now or datetime.now(timezone.utc)
    candles = om.candles(u, timeframe, bars=BARS)
    spot = om.spot(u)
    atr = tc._atr(candles)
    expiry, hours = nearest_expiry(u, now)
    if not expiry:
        raise tc.ControlError(f"No {u} option expiry is listed more than 45 minutes ahead.")
    ch = om.chain(u, expiry)
    rows = ch["rows"]
    a = ocl.analyse(rows, spot, [], set(), 0.0)
    rv_rows = om.candles(u, "1h", bars=RV_BARS)
    rv = realized_vol(rv_rows, 3600)
    skew, skew_call, skew_put = skew_25d(rows)
    exp_t = _parse(expiry)
    day = "today" if exp_t.astimezone(IST).date() == now.astimezone(IST).date() else (
        "tomorrow" if exp_t.astimezone(IST).date() == (now.astimezone(IST) + timedelta(days=1)).date() else "later")
    return {
        "coin": u, "label": om.LABELS[u], "timeframe": timeframe, "at": _iso(now), "spot": spot, "atr": atr,
        "expiry": expiry, "expiry_day": day, "hours_left": hours, "contract_value": ch.get("contract_value"),
        "market": {"atm_strike": a["atm_strike"], "atm_iv": a["atm_iv"], "straddle": a["straddle"],
                   "expected_move": a["expected_move"], "pcr_oi": a["pcr"], "call_oi": a["call_oi"],
                   "put_oi": a["put_oi"], "max_pain": a["max_pain"], "call_wall": a["call_wall"],
                   "put_wall": a["put_wall"], "rv_7d": rv,
                   "iv_rv": (a["atm_iv"] / rv) if a["atm_iv"] and rv else None,
                   "skew_25d": skew, "skew_call_strike": skew_call, "skew_put_strike": skew_put},
        "strikes": [r["strike"] for r in rows],
        "chain": chain_table(rows, spot, a["expected_move"]),
        "_rows": rows, "_candles": candles,
        "plans": strategy_plans(u),
    }


# ---------------------------------------------------------------- the question

_NUM = {"type": ["number", "null"]}
SCHEMA = {
    "type": "object",
    "properties": {
        "bias": {"type": "string", "enum": ["up", "down", "range"]},
        "summary": {"type": "string"},
        "levels": {
            "type": "object",
            "properties": {"direction": {"type": "string", "enum": ["up", "down"]}, "stop_loss": _NUM,
                           "t1": _NUM, "t2": _NUM, "t3": _NUM, "reason": {"type": "string"}},
            "required": ["direction", "stop_loss", "t1", "t2", "t3", "reason"], "additionalProperties": False},
        "strategy": {
            "type": "object",
            "properties": {"pick": {"type": "string", "enum": list(STRATEGIES)},
                           "scores": {"type": "object",
                                      "properties": {"dp": {"type": "integer"}, "ic": {"type": "integer"},
                                                     "fly": {"type": "integer"}},
                                      "required": ["dp", "ic", "fly"], "additionalProperties": False},
                           "why": {"type": "string"}},
            "required": ["pick", "scores", "why"], "additionalProperties": False},
        "trade": {
            "type": "object",
            "properties": {"structure": {"type": "string", "enum": list(STRUCTURES)},
                           "legs": {"type": "array", "items": {
                               "type": "object",
                               "properties": {"action": {"type": "string", "enum": ["sell", "buy"]},
                                              "type": {"type": "string", "enum": ["call", "put"]},
                                              "strike": {"type": "number"}},
                               "required": ["action", "type", "strike"], "additionalProperties": False}},
                           "why": {"type": "string"}},
            "required": ["structure", "legs", "why"], "additionalProperties": False},
        "risks": {"type": "string"},
        "confidence": {"type": "integer"},
    },
    "required": ["bias", "summary", "levels", "strategy", "trade", "risks", "confidence"],
    "additionalProperties": False,
}

SYSTEM = (
    "You are an options trader on Delta Exchange (crypto and gold options with daily expiries, European, cash "
    "settled in USD). For one coin you get its price candles on a chosen timeframe, the option chain of its "
    "nearest expiry with IV, greeks and open interest, and what this app's strategies would trade now. You answer with JSON only.\n"
    "The strategies:\n"
    "- dp (Daily premium): a credit spread on the trend side - a put spread (sell a put, buy a lower put) when the "
    "trend is up, a call spread (sell a call, buy a higher call) when it is down. It wins when the price stays on "
    "its side of the sold strike.\n"
    "- ic (Iron condor): sell an out-of-the-money put spread and call spread. It wins when the price stays "
    "between the two sold strikes.\n"
    "- fly (Iron butterfly): sell the at-the-money call and put at the same strike and buy a wing on each side. "
    "The most credit, the most when the price ends near the sold strike, but it loses sooner on a move.\n"
    "- none: no trade on this expiry, when nothing has an edge.\n"
    "The app also runs Price Action patterns: futures, bought or sold at a 4-hour close that breaks a double top / "
    "bottom or a box with the trend. Its open trade or signal is evidence for the bias and the levels; it has no "
    "option legs and is never the pick.\n"
    "The fields:\n"
    "- bias: up / down / range, for the time to the expiry.\n"
    "- levels: on the coin price, from the candles of the chosen timeframe (swing highs and lows, support and "
    "resistance, ATR) and the open-interest walls. direction 'up': stop_loss below the current price and "
    "t1 < t2 < t3 above it; 'down': stop_loss above and t1 > t2 > t3 below. With a range bias give the side the "
    "price is more likely to test first. null only when a level cannot be set.\n"
    "- strategy: pick the best of dp / ic / fly (or none) for this expiry and score each 0-100.\n"
    "- trade: the legs of that trade on THIS expiry, strikes only from the chain table given: call_spread (sell a "
    "call, buy a higher call), put_spread (sell a put, buy a lower put), iron_condor (sell a put below and a call "
    "above the price, buy a lower put and a higher call), iron_butterfly (sell a call and a put at the same "
    "strike near the price, buy a lower put and a higher call); none with no legs.\n"
    "- risks: what would make the trade lose, and what to watch.\n"
    "- confidence: 0-100.\n"
    "Weigh: IV level and IV against realized volatility (sell premium when options are rich), the time left and "
    "theta against gamma near expiry, vega, the 25-delta skew, the put/call open-interest ratio, max pain, the "
    "call and put walls as resistance and support, the expected move (the sold strikes' distance from the price "
    "in expected moves), the bid/ask spread of the legs, and the app strategies' plans and their problems. Be "
    "concrete and short."
)


def _n(v, d=2):
    return "-" if v is None else f"{v:,.{d}f}"


def prompt(g):
    """The user message for one coin."""
    m = g["market"]
    exp_ist = _parse(g["expiry"]).astimezone(IST)
    tf_s = om.CANDLE_RES[g["timeframe"]]
    candles = "\n".join(f"{datetime.fromtimestamp(r['t'], timezone.utc):%Y-%m-%d %H:%M},{r['o']:g},{r['h']:g},"
                        f"{r['l']:g},{r['c']:g}" for r in g["_candles"])
    cols = ["strike"] + [f"{s}_{k}" for s in ("call", "put")
                         for k in ("bid", "ask", "mark", "iv", "delta", "gamma", "theta", "vega", "oi")]
    table = "\n".join([",".join(cols)] + [",".join("" if r[c] is None else f"{r[c]:.6g}" for c in cols)
                                          for r in g["chain"]])
    name = g["label"] if g["coin"] in g["label"] else f"{g['label']} ({g['coin']})"
    return (
        f"Coin: {name}. Now: {_parse(g['at']):%Y-%m-%d %H:%M} UTC. Price: {g['spot']:g}.\n"
        f"Timeframe for the levels: {g['timeframe']} ({tf_s // 60} minutes a candle). ATR(14) on it: {_n(g['atr'])}.\n\n"
        f"Option expiry: {g['expiry']} ({exp_ist:%d %b %H:%M} IST, {g['expiry_day']}), {g['hours_left']} hours left. "
        f"Contract size {g['contract_value']} {g['coin']}; premiums, greeks and theta (per day) are per 1 coin.\n"
        f"ATM strike {_n(m['atm_strike'], 0)}, ATM IV {_n((m['atm_iv'] or 0) * 100, 1)}%, ATM straddle "
        f"{_n(m['straddle'])}, expected move to expiry +/-{_n(m['expected_move'])} (straddle / 0.8).\n"
        f"Realized volatility (1-hour candles, last 7 days): {_n((m['rv_7d'] or 0) * 100, 1)}%; IV / RV "
        f"{_n(m['iv_rv'])}.\n"
        f"25-delta skew (put IV - call IV): {_n((m['skew_25d'] or 0) * 100, 1)} vol points (call {_n(m['skew_call_strike'], 0)}, "
        f"put {_n(m['skew_put_strike'], 0)}).\n"
        f"Open interest: calls {_n(m['call_oi'])}, puts {_n(m['put_oi'])}, put/call ratio {_n(m['pcr_oi'])}; max "
        f"pain {_n(m['max_pain'], 0)}; call wall (most call OI above the price) {_n(m['call_wall'], 0)}; put wall "
        f"{_n(m['put_wall'], 0)}.\n\n"
        f"Chain of this expiry, strikes near the price (iv as a fraction, oi in contracts):\n{table}\n\n"
        f"What this app's strategies would trade now (their own rules; problems = why they would skip):\n"
        f"{json.dumps(g['plans'], default=str)}\n\n"
        f"{g['coin']} {g['timeframe']} candles (UTC time,open,high,low,close), oldest first:\n{candles}\n\n"
        f"Give the bias, the stop-loss and targets T1-T3 on the {g['timeframe']} timeframe, the best strategy, and the "
        f"trade on this expiry."
    )


# ---------------------------------------------------------------- the answer, checked

def parse(text):
    try:
        return json.loads(text[text.find("{"): text.rfind("}") + 1])
    except ValueError:
        raise tc.ControlError("The AI answer was not valid JSON - try again.")


def _num(v):
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def check_levels(lv, spot):
    """The AI's stop and targets, those on the wrong side of the price dropped (with a note)."""
    lv = lv or {}
    d = lv.get("direction") if lv.get("direction") in ("up", "down") else None
    out = {"direction": d, "reason": (lv.get("reason") or "").strip(), "dropped": []}
    if d is None:
        out["dropped"].append("No direction: no levels.")
        return out
    up = d == "up"
    sl = _num(lv.get("stop_loss"))
    if sl is not None and ((sl < spot) if up else (sl > spot)):
        out["stop_loss"] = round(sl, 2)
    elif sl is not None:
        out["dropped"].append(f"Stop-loss {sl:g} is on the wrong side of the price {spot:g} for a move {d}.")
    last = spot
    for k in ("t1", "t2", "t3"):
        v = _num(lv.get(k))
        if v is None:
            continue
        if (v > last) if up else (v < last):
            out[k] = round(v, 2)
            last = v
        else:
            out["dropped"].append(f"{k.upper()} {v:g} is not {'above' if up else 'below'} "
                                  f"{'the price' if last == spot else 'the target before it'} ({last:g}).")
    return out


def _quote(rows, kind, strike):
    for r in rows:
        if r.get("strike") is not None and abs(float(r["strike"]) - strike) < 1e-9:
            return r.get(kind)
    return None


def check_trade(tr, rows, spot, contract_value):
    """The AI's legs priced on the chain: credit at bid/ask and at mark, width, max loss, break-evens, net
    greeks, and the problems (a strike not listed, no bid to sell, legs that don't make the structure)."""
    tr = tr or {}
    st = tr.get("structure") if tr.get("structure") in STRUCTURES else None
    out = {"structure": st, "why": (tr.get("why") or "").strip(), "legs": [], "problems": []}
    if st is None:
        out["problems"].append("Unknown structure.")
        return out
    if st == "none":
        if tr.get("legs"):
            out["problems"].append("No trade, but legs were given: they are ignored.")
        return out
    legs = []
    for l in tr.get("legs") or []:
        k, kind, act = _num(l.get("strike")), l.get("type"), l.get("action")
        if k is None or kind not in ("call", "put") or act not in ("sell", "buy"):
            out["problems"].append(f"A leg is incomplete: {l}.")
            continue
        q = _quote(rows, kind, k)
        if q is None:
            out["problems"].append(f"No {kind} at strike {k:g} on this expiry.")
            continue
        legs.append({"action": act, "type": kind, "strike": k, "symbol": q.get("symbol"),
                     **{x: q.get(x) for x in ("bid", "ask", "mark", "iv", "delta", "gamma", "theta", "vega", "oi")}})
    legs.sort(key=lambda l: (l["strike"], l["type"]))
    out["legs"] = legs
    shape = _shape_problem(st, legs, spot)
    if shape:
        out["problems"].append(shape)
        return out
    for l in legs:
        if l["action"] == "sell" and not l.get("bid"):
            out["problems"].append(f"No bid on the {l['type']} {l['strike']:g} to sell.")
        if l["action"] == "buy" and not l.get("ask"):
            out["problems"].append(f"No offer on the {l['type']} {l['strike']:g} to buy.")
    sign = lambda l: 1 if l["action"] == "sell" else -1
    if all((l.get("bid") if l["action"] == "sell" else l.get("ask")) for l in legs):
        out["credit"] = round(sum(sign(l) * (l["bid"] if l["action"] == "sell" else l["ask"]) for l in legs), 4)
    if all(l.get("mark") is not None for l in legs):
        out["credit_mark"] = round(sum(sign(l) * l["mark"] for l in legs), 4)
    sold = {l["type"]: l["strike"] for l in legs if l["action"] == "sell"}
    bought = {l["type"]: l["strike"] for l in legs if l["action"] == "buy"}
    widths = [abs(sold[t] - bought[t]) for t in sold if t in bought]
    width = max(widths) if widths else None
    out["width"] = width
    cr = out.get("credit")
    if cr is not None and width:
        out["max_loss"] = round(width - cr, 4)
        out["reward_risk"] = round(cr / (width - cr), 3) if width > cr else None
        if cr <= 0:
            out["problems"].append("No net credit at the current bid/ask.")
        out["break_even_up"] = round(sold["call"] + cr, 2) if "call" in sold else None
        out["break_even_down"] = round(sold["put"] - cr, 2) if "put" in sold else None
    if contract_value:
        cv = float(contract_value)
        out["contract_value"] = cv
        for k in ("credit", "max_loss"):
            if out.get(k) is not None:
                out[f"{k}_per_lot"] = round(out[k] * cv, 4)
    greeks = {}
    for g in ("delta", "gamma", "theta", "vega"):
        if all(l.get(g) is not None for l in legs):
            greeks[g] = round(sum(-sign(l) * l[g] for l in legs), 6)   # the position: sold legs count minus
    out["net_greeks"] = greeks
    return out


def _shape_problem(st, legs, spot):
    """None when the legs make the structure, else what is wrong."""
    sells = [l for l in legs if l["action"] == "sell"]
    buys = [l for l in legs if l["action"] == "buy"]
    by = lambda ls, t: [l["strike"] for l in ls if l["type"] == t]
    sc, sp, bc, bp = by(sells, "call"), by(sells, "put"), by(buys, "call"), by(buys, "put")
    name = st.replace("_", " ")
    if st == "call_spread":
        if not (len(sc) == 1 and len(bc) == 1 and not sp and not bp):
            return "A call spread needs one call sold and one call bought."
        return None if bc[0] > sc[0] else "A call spread buys the higher call (the bought call is not above the sold one)."
    if st == "put_spread":
        if not (len(sp) == 1 and len(bp) == 1 and not sc and not bc):
            return "A put spread needs one put sold and one put bought."
        return None if bp[0] < sp[0] else "A put spread buys the lower put (the bought put is not below the sold one)."
    if not (len(sc) == len(sp) == len(bc) == len(bp) == 1):
        return f"An {name} needs one call and one put sold and one of each bought."
    if not (bp[0] < sp[0] and bc[0] > sc[0]):
        return f"An {name} buys a put below the sold put and a call above the sold call."
    if st == "iron_condor" and not (sp[0] < sc[0]):
        return "An iron condor sells the put below the sold call."
    if st == "iron_butterfly" and sp[0] != sc[0]:
        return "An iron butterfly sells the call and the put at the same strike."
    return None


def check(ans, g):
    """The answer as the page shows it: the AI's text and choices, levels and trade checked here."""
    st = ans.get("strategy") or {}
    pick = st.get("pick") if st.get("pick") in STRATEGIES else "none"
    scores = {k: max(0, min(100, int(_num((st.get("scores") or {}).get(k)) or 0))) for k in ("dp", "ic", "fly")}
    trade = check_trade(ans.get("trade"), g["_rows"], g["spot"], g.get("contract_value"))
    if trade.get("structure") and trade["structure"] not in STRATEGY_STRUCTURES[pick]:
        trade["problems"].append(f"The legs make a {trade['structure'].replace('_', ' ')}, not what "
                                 f"{STRATEGIES[pick]} trades.")
    conf = _num(ans.get("confidence"))
    return {
        "bias": ans.get("bias") if ans.get("bias") in ("up", "down", "range") else None,
        "summary": (ans.get("summary") or "").strip(),
        "levels": check_levels(ans.get("levels"), g["spot"]),
        "strategy": {"pick": pick, "name": STRATEGIES[pick], "scores": scores, "why": (st.get("why") or "").strip()},
        "trade": trade,
        "risks": (ans.get("risks") or "").strip(),
        "confidence": None if conf is None else max(0, min(100, int(conf))),
    }


def public(g):
    """The gathered data without the internals (raw chain rows, candles)."""
    return {k: v for k, v in g.items() if not k.startswith("_")}
