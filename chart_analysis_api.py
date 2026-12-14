"""The live report's per-symbol analysis as data (Charts page text view).

    GET /trading/analysis/{symbol}

The same content as the symbol's page in the live PDF (build_pdf.narrative +
build_levels_table): bias, the 4H / 1H / 15m read, confluence, what the
4H trend means for trading, key support / resistance, the diagonal trendline
checks and the four setups with stop-loss and T1-T3 - but as plain values, so
the page can show it as selectable text instead of an image.
"""
from fastapi import APIRouter, HTTPException

import analysis_store
import build_pdf

router = APIRouter(tags=["charts"])

OPTION_UNDERLYINGS = {"BTCUSD", "ETHUSD", "XAUTUSD"}

TIMEFRAMES = (("h4", "4-Hour", "dominant trend filter"),
              ("h1", "1-Hour", "structure / support-resistance map"),
              ("m15", "15-Minute", "entry trigger timing"))

SETUPS = (("buy", "BUY (support bounce)", "buy"),
          ("sell", "SELL (resistance rejection)", "sell"),
          ("breakout", "BUY Breakout (above resistance)", "buy"),
          ("breakdown", "SELL Breakdown (below support)", "sell"))


def trend_read(h4, has_options):
    """What the 4H trend means for trading (build_pdf.narrative's third paragraph)."""
    if "Uptrend" in h4["trend_bias"] or "Bullish" in h4["ema_bias"]:
        return ("The 4-Hour dominant trend is bullish, so the only full-conviction trade is buying dips into the "
                "1-Hour demand zone - chasing strength into resistance is lower-probability. The 15-minute chart is "
                "used purely to time the entry trigger (rejection wick / bullish engulfing / break of a minor "
                "down-structure) once price taps the marked support zone.")
    if "Downtrend" in h4["trend_bias"] or "Bearish" in h4["ema_bias"]:
        return ("The 4-Hour dominant trend is bearish, so the only full-conviction trade is fading rallies into the "
                "1-Hour supply zone - buying into strength is lower-probability. The 15-minute chart is used to time "
                "the short trigger (rejection wick / bearish engulfing / break of minor up-structure) once price "
                "taps the marked resistance zone.")
    text = ("The 4-Hour chart shows no clean dominant trend (no sequence of higher-highs/higher-lows or "
            "lower-highs/lower-lows) - the market is in a higher-timeframe range. Fade the edges of the range "
            "(buy the floor, sell the ceiling) with reduced size and tight risk, and stand aside - or flip to "
            "breakout mode - once the range resolves with a decisive close beyond either boundary on rising volume.")
    if has_options:
        text += " This is also the ideal condition for a defined-risk Iron Condor options structure (see Iron Condors below)."
    return text


@router.get("/trading/analysis/{symbol}", summary="The live report's analysis of one symbol, as text")
def analysis(symbol: str):
    symbol = symbol.upper()
    plans = analysis_store.load_plans()
    info = plans.get(symbol)
    if not info or not info.get("plan"):
        raise HTTPException(404, f"No analysis for {symbol} yet - click Regenerate All Charts.")
    h4, h1, m15, plan = info["h4"], info["h1"], info["m15"], info["plan"]
    generated_at, _ = analysis_store.load_plan_levels()
    has_options = symbol in OPTION_UNDERLYINGS
    tfs = {"h4": h4, "h1": h1, "m15": m15}
    return {
        "symbol": symbol,
        "name": build_pdf.ASSET_NAMES.get(symbol, symbol),
        "generated_at": generated_at,
        "price": plan.get("current_price"),
        "bias": plan.get("bias"),
        "method": "Multi-Timeframe Trend-Aligned Support/Resistance Pullback (MTF-TASR)",
        "timeframes": [{"key": k, "label": label, "role": role, "trend": tfs[k].get("trend_bias"),
                        "ema": tfs[k].get("ema_bias")} for k, label, role in TIMEFRAMES],
        "confluence": plan.get("confluence"),
        "trend_read": trend_read(h4, has_options),
        "levels": {"support_4h": h4.get("support") or [], "resistance_4h": h4.get("resistance") or [],
                   "support_1h": h1.get("support") or [], "resistance_1h": h1.get("resistance") or []},
        "trendlines": {"h4": plan.get("trendline_note_4h"), "h1": plan.get("trendline_note_1h")},
        "setups": [{"key": k, "name": name, "side": side, "entry": plan.get(f"{k}_entry"),
                    "sl": plan.get(f"{k}_sl"), "t1": plan.get(f"{k}_t1"), "t2": plan.get(f"{k}_t2"),
                    "t3": plan.get(f"{k}_t3")} for k, name, side in SETUPS],
        "exits_note": "Exits: 65% at T1 (stop -> entry), 25% at T2 (stop -> T1), rest at T3. "
                      "T1 is at least 1.5x the stop-loss distance.",
        "has_options": has_options,
    }
