"""Build the final Price Action Analysis PDF report."""
import json
import os
from datetime import datetime, timedelta, timezone

import analysis_store
from reportlab.lib.pagesizes import A4
from reportlab.lib.units import mm
from reportlab.lib import colors
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.enums import TA_LEFT, TA_CENTER, TA_JUSTIFY
from reportlab.platypus import (
    SimpleDocTemplate, Paragraph, Spacer, Image, Table, TableStyle,
    PageBreak, HRFlowable, KeepTogether
)

BASE = os.path.dirname(__file__)
DATA_DIR = os.path.join(BASE, "data")
CHART_DIR = os.path.join(BASE, "charts")
REPORTS_LIVE_DIR = os.path.join(BASE, "reports", "live")
os.makedirs(REPORTS_LIVE_DIR, exist_ok=True)

ASSET_NAMES = {
    "BTCUSD": "Bitcoin (BTC/USD)",
    "ETHUSD": "Ethereum (ETH/USD)",
    "SOLUSD": "Solana (SOL/USD)",
    "XAUTUSD": "Gold (XAU/USD proxy via Tether Gold perpetual)",
    "SLVONUSD": "Silver (XAG/USD proxy via iShares Silver ONDO perpetual)",
    "QQQBUSD": "Nasdaq 100 (QQQ bStocks perpetual)",
    "NVDABUSD": "NVIDIA (NVDA bStocks perpetual)",
    "ANTBUSD": "Anthropic (ANT bStocks perpetual)",
    "GOOGLBUSD": "Alphabet / Google (GOOGL bStocks perpetual)",
    "TSLABUSD": "Tesla (TSLA bStocks perpetual)",
    "MSFTBUSD": "Microsoft (MSFT bStocks perpetual)",
    "AAPLBUSD": "Apple (AAPL bStocks perpetual)",
    "AMZNBUSD": "Amazon (AMZN bStocks perpetual)",
    "METABUSD": "Meta (META bStocks perpetual)",
}

ASSET_ORDER = ["BTCUSD", "ETHUSD", "XAUTUSD", "SLVONUSD", "SOLUSD", "QQQBUSD", "NVDABUSD", "ANTBUSD", "GOOGLBUSD", "TSLABUSD", "MSFTBUSD", "AAPLBUSD", "AMZNBUSD", "METABUSD"]



# All report times are shown in India time.
IST = timezone(timedelta(hours=5, minutes=30))

def fmt(v, symbol):
    decimals = 2
    if symbol in ("SOLUSD", "SLVONUSD"):
        decimals = 3
    return f"{v:,.{decimals}f}"


def narrative(symbol, h4, h1, m15, plan):
    name = ASSET_NAMES[symbol]
    price = plan["current_price"]

    lines = []
    lines.append(
        f"<b>{name}</b> is currently trading near <b>{fmt(price, symbol)}</b>. Using the "
        f"<b>Multi-Timeframe Trend-Aligned Support/Resistance Pullback (MTF-TASR)</b> approach: the "
        f"<b>4-Hour</b> chart (dominant trend filter) reads as <b>{h4['trend_bias']}</b>, "
        f"{h4['ema_bias'].lower()}; the <b>1-Hour</b> chart (structure / S-R map) reads as "
        f"<b>{h1['trend_bias']}</b>, {h1['ema_bias'].lower()}; and the <b>15-Minute</b> chart "
        f"(entry trigger timing) reads as <b>{m15['trend_bias']}</b>, {m15['ema_bias'].lower()}."
    )
    lines.append(f"<b>Confluence read:</b> {plan['confluence']}.")

    if "Uptrend" in h4["trend_bias"] or "Bullish" in h4["ema_bias"]:
        lines.append(
            "The 4-Hour dominant trend is bullish, so the only full-conviction trade is buying dips into the "
            "1-Hour demand zone - chasing strength into resistance is lower-probability. The 15-minute chart is "
            "used purely to time the entry trigger (rejection wick / bullish engulfing / break of a minor "
            "down-structure) once price taps the marked support zone."
        )
    elif "Downtrend" in h4["trend_bias"] or "Bearish" in h4["ema_bias"]:
        lines.append(
            "The 4-Hour dominant trend is bearish, so the only full-conviction trade is fading rallies into the "
            "1-Hour supply zone - buying into strength is lower-probability. The 15-minute chart is used to time "
            "the short trigger (rejection wick / bearish engulfing / break of minor up-structure) once price taps "
            "the marked resistance zone."
        )
    else:
        lines.append(
            "The 4-Hour chart shows no clean dominant trend (no sequence of higher-highs/higher-lows or "
            "lower-highs/lower-lows) - the market is in a higher-timeframe range. In this condition a 12-year "
            "price-action approach is to fade the edges of the range (buy the floor, sell the ceiling) with "
            "reduced size and tight risk, and stand aside - or flip to breakout mode - once the range resolves "
            "with a decisive close beyond either boundary on rising volume. This is also the ideal condition for "
            "a defined-risk <b>Iron Condor</b> options structure (see the Iron Condor section)."
        )

    lines.append(
        f"<b>Key 4H support:</b> {', '.join(fmt(x, symbol) for x in h4['support'])} &nbsp;|&nbsp; "
        f"<b>Key 4H resistance:</b> {', '.join(fmt(x, symbol) for x in h4['resistance'])}<br/>"
        f"<b>Key 1H support:</b> {', '.join(fmt(x, symbol) for x in h1['support'])} &nbsp;|&nbsp; "
        f"<b>Key 1H resistance:</b> {', '.join(fmt(x, symbol) for x in h1['resistance'])}"
    )

    lines.append(
        f"<b>Diagonal trendline check (4H):</b> {plan.get('trendline_note_4h', 'n/a')}<br/>"
        f"<b>Diagonal trendline check (1H):</b> {plan.get('trendline_note_1h', 'n/a')}"
    )
    return "<br/><br/>".join(lines)


def build_levels_table(symbol, plan, styles):
    def t3(setup):  # plans saved before three targets existed have no T3
        v = plan.get(f"{setup}_t3")
        return fmt(v, symbol) if v is not None else "-"

    data = [
        ["Setup", "Trigger / Entry", "Stop-Loss", "T1 (65% exit)", "T2 (25%)", "T3 (10%)"],
        ["BUY (support bounce)", fmt(plan["buy_entry"], symbol), fmt(plan["buy_sl"], symbol),
         fmt(plan["buy_t1"], symbol), fmt(plan["buy_t2"], symbol), t3("buy")],
        ["SELL (resistance rejection)", fmt(plan["sell_entry"], symbol), fmt(plan["sell_sl"], symbol),
         fmt(plan["sell_t1"], symbol), fmt(plan["sell_t2"], symbol), t3("sell")],
        ["BUY Breakout (above resistance)", fmt(plan["breakout_entry"], symbol), fmt(plan["breakout_sl"], symbol),
         fmt(plan["breakout_t1"], symbol), fmt(plan["breakout_t2"], symbol), t3("breakout")],
        ["SELL Breakdown (below support)", fmt(plan["breakdown_entry"], symbol), fmt(plan["breakdown_sl"], symbol),
         fmt(plan["breakdown_t1"], symbol), fmt(plan["breakdown_t2"], symbol), t3("breakdown")],
        ["Exits: 65% at T1 (stop -> entry), 25% at T2 (stop -> T1), rest at T3. "
         "T1 is at least 1.5x the stop-loss distance.", "", "", "", "", ""],
    ]
    tbl = Table(data, colWidths=[52 * mm, 26 * mm, 24 * mm, 24 * mm, 22 * mm, 22 * mm], hAlign="LEFT")
    tbl.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1b2a4a")),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("FONTSIZE", (0, 0), (-1, -1), 8.3),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.whitesmoke, colors.HexColor("#eef1f7")]),
        ("TEXTCOLOR", (0, 1), (0, 1), colors.HexColor("#1b8a3a")),
        ("TEXTCOLOR", (0, 2), (0, 2), colors.HexColor("#1b4fb0")),
        ("TEXTCOLOR", (0, 3), (0, 3), colors.HexColor("#1b8a3a")),
        ("TEXTCOLOR", (0, 4), (0, 4), colors.HexColor("#1b4fb0")),
        ("FONTNAME", (0, 1), (0, -2), "Helvetica-Bold"),
        ("SPAN", (0, -1), (-1, -1)),
        ("FONTSIZE", (0, -1), (-1, -1), 7.2),
        ("TEXTCOLOR", (0, -1), (-1, -1), colors.HexColor("#555555")),
        ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#bbbbbb")),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
    ]))
    return tbl


TF_LABELS = {"4h": "4-Hour", "1h": "1-Hour", "15m": "15-Minute"}


def build_target_methods_table(symbol, plan, styles):
    """Per-timeframe (4H/1H/15M) x per-direction (BUY/SELL) comparison of the
    4 independent target-projection methods plus their consensus average."""
    tbt = plan.get("targets_by_timeframe")
    if not tbt:
        return None
    header = ["Timeframe", "Direction", "1. Risk-Mult.\n(1.5R)", "2. Fibonacci\nExt. (161.8%)",
              "3. ATR\nVolatility (2x)", "4. Classical\nPivot Point", "Consensus\n(Average)"]
    data = [header]
    for tf in ["4h", "1h", "15m"]:
        tfdata = tbt.get(tf, {})
        for direction, dlabel in [("buy", "BUY"), ("sell", "SELL")]:
            m = tfdata.get(direction, {})
            data.append([
                TF_LABELS[tf], dlabel,
                fmt(m.get("risk_multiple_1_5R"), symbol) if m.get("risk_multiple_1_5R") is not None else "-",
                fmt(m.get("fibonacci_ext_1618"), symbol) if m.get("fibonacci_ext_1618") is not None else "-",
                fmt(m.get("atr_2x"), symbol) if m.get("atr_2x") is not None else "-",
                fmt(m.get("pivot_classical"), symbol) if m.get("pivot_classical") is not None else "-",
                fmt(m.get("consensus_avg"), symbol) if m.get("consensus_avg") is not None else "-",
            ])
    tbl = Table(data, colWidths=[22 * mm, 16 * mm, 22 * mm, 24 * mm, 22 * mm, 22 * mm, 24 * mm], hAlign="LEFT")
    style = [
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1b2a4a")),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("FONTSIZE", (0, 0), (-1, -1), 7.6),
        ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#bbbbbb")),
        ("ALIGN", (1, 0), (-1, -1), "CENTER"),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ("FONTNAME", (0, 1), (1, -1), "Helvetica-Bold"),
        ("FONTNAME", (6, 1), (6, -1), "Helvetica-Bold"),
        ("TEXTCOLOR", (6, 1), (6, -1), colors.HexColor("#1b2a4a")),
        ("BACKGROUND", (6, 1), (6, -1), colors.HexColor("#eef1f7")),
    ]
    # Shade BUY rows green-tinted, SELL rows blue-tinted, alternating by timeframe block
    for i in range(1, len(data)):
        direction = data[i][1]
        bg = colors.HexColor("#eaf7ea") if direction == "BUY" else colors.HexColor("#eaf0fa")
        style.append(("BACKGROUND", (0, i), (1, i), bg))
        style.append(("TEXTCOLOR", (1, i), (1, i),
                      colors.HexColor("#1b8a3a") if direction == "BUY" else colors.HexColor("#1b4fb0")))
    tbl.setStyle(TableStyle(style))
    return tbl


def fmt_premium(v):
    return f"${float(v):,.2f}"


def option_expiry_label(iso):
    dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(IST).strftime("%d %b %Y, %H:%M IST")


def build_options_table(row, symbol):
    bias = row["bias"]
    data = [["Side", "Option Symbol (Strike)", "Premium (mark)", "Delta", "Breakeven at Expiry"]]
    if "RANGE" in bias:
        # Range market: both sides are equally valid at their respective extreme.
        call_label = "CALL (at support bounce)"
        put_label = "PUT (at resistance rejection)"
    elif "SELL-ON-RISE" in bias or "Downtrend" in bias:
        call_label = "CALL (counter-trend / range-fade)"
        put_label = "PUT (primary - bias-aligned)"
    else:  # BUY-ON-DIPS / Uptrend
        call_label = "CALL (primary - bias-aligned)"
        put_label = "PUT (counter-trend / range-fade)"
    data.append([call_label, f"{row['call_symbol']}", fmt_premium(row["call_premium"]),
                 f"{float(row['call_delta']):.2f}", fmt(row["call_be"], symbol)])
    data.append([put_label, f"{row['put_symbol']}", fmt_premium(row["put_premium"]),
                 f"{float(row['put_delta']):.2f}", fmt(row["put_be"], symbol)])
    tbl = Table(data, colWidths=[62 * mm, 44 * mm, 28 * mm, 16 * mm, 30 * mm], hAlign="LEFT")
    tbl.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1b2a4a")),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("FONTSIZE", (0, 0), (-1, -1), 7.8),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.whitesmoke, colors.HexColor("#eef1f7")]),
        ("TEXTCOLOR", (0, 1), (0, 1), colors.HexColor("#1b8a3a")),
        ("TEXTCOLOR", (0, 2), (0, 2), colors.HexColor("#1b4fb0")),
        ("FONTNAME", (0, 1), (0, -1), "Helvetica-Bold"),
        ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#bbbbbb")),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
    ]))
    return tbl


def build_condor_legs_table(condor, symbol):
    legs = condor["legs"]
    data = [["Leg", "Action", "Option Symbol (Strike)", "Price Used", "Delta"]]
    rows = [
        ("Long Put (protection)", "BUY", legs["long_put"], legs["long_put"]["best_ask"]),
        ("Short Put (income)", "SELL", legs["short_put"], legs["short_put"]["best_bid"]),
        ("Short Call (income)", "SELL", legs["short_call"], legs["short_call"]["best_bid"]),
        ("Long Call (protection)", "BUY", legs["long_call"], legs["long_call"]["best_ask"]),
    ]
    for label, action, leg, px in rows:
        data.append([label, action, leg["symbol"], fmt_premium(px) if px else "-",
                     f"{float(leg['delta']):.2f}" if leg.get("delta") else "-"])
    tbl = Table(data, colWidths=[48 * mm, 16 * mm, 50 * mm, 26 * mm, 20 * mm], hAlign="LEFT")
    tbl.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1b2a4a")),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("FONTSIZE", (0, 0), (-1, -1), 7.8),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.whitesmoke, colors.HexColor("#eef1f7")]),
        ("TEXTCOLOR", (1, 1), (1, 2), colors.HexColor("#b00020")),
        ("TEXTCOLOR", (1, 3), (1, 4), colors.HexColor("#1b8a3a")),
        ("FONTNAME", (0, 1), (1, -1), "Helvetica-Bold"),
        ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#bbbbbb")),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
    ]))
    return tbl


def build_condor_summary_table(condor, symbol):
    rr = condor["max_profit"] / condor["max_loss"] if condor["max_loss"] else float("inf")
    data = [
        ["Metric", "Value"],
        ["Net Credit Received (Max Profit)", fmt_premium(condor["max_profit"]) + " per lot"],
        ["Max Possible Loss (defined-risk)", fmt_premium(condor["max_loss"]) + " per lot"],
        ["Reward : Risk Ratio", f"{rr:.2f} : 1"],
        ["Profit Zone (price stays between)", f"{fmt(condor['profit_zone'][0], symbol)} - {fmt(condor['profit_zone'][1], symbol)}"],
        ["Upper Breakeven", fmt(condor["upper_breakeven"], symbol)],
        ["Lower Breakeven", fmt(condor["lower_breakeven"], symbol)],
        ["Call Wing Width / Put Wing Width", f"{fmt(condor['call_width'], symbol)} / {fmt(condor['put_width'], symbol)}"],
    ]
    tbl = Table(data, colWidths=[72 * mm, 72 * mm], hAlign="LEFT")
    tbl.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1b2a4a")),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("FONTSIZE", (0, 0), (-1, -1), 8.5),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.whitesmoke, colors.HexColor("#eef1f7")]),
        ("TEXTCOLOR", (1, 1), (1, 1), colors.HexColor("#1b8a3a")),
        ("TEXTCOLOR", (1, 2), (1, 2), colors.HexColor("#b00020")),
        ("FONTNAME", (0, 1), (0, -1), "Helvetica-Bold"),
        ("FONTNAME", (1, 1), (1, 2), "Helvetica-Bold"),
        ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#bbbbbb")),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
    ]))
    return tbl


def main():
    all_plans = analysis_store.load_plans()
    options_rows = analysis_store.load_options_summary()
    condors = analysis_store.load_iron_condors()

    styles = getSampleStyleSheet()
    styles.add(ParagraphStyle(name="TitleBig", fontSize=26, leading=30, alignment=TA_CENTER,
                               textColor=colors.HexColor("#1b2a4a"), fontName="Helvetica-Bold", spaceAfter=10))
    styles.add(ParagraphStyle(name="SubTitle", fontSize=13, leading=17, alignment=TA_CENTER,
                               textColor=colors.HexColor("#555555"), spaceAfter=4))
    styles.add(ParagraphStyle(name="AssetHeading", fontSize=17, leading=20, textColor=colors.HexColor("#1b2a4a"),
                               fontName="Helvetica-Bold", spaceBefore=4, spaceAfter=6))
    styles.add(ParagraphStyle(name="BiasBanner", fontSize=11.5, leading=15, textColor=colors.white,
                               fontName="Helvetica-Bold", backColor=colors.HexColor("#b05a00"),
                               alignment=TA_LEFT, spaceBefore=4, spaceAfter=10, borderPadding=6))
    styles.add(ParagraphStyle(name="Body", fontSize=9.6, leading=14, alignment=TA_JUSTIFY, spaceAfter=8))
    styles.add(ParagraphStyle(name="ChartCaption", fontSize=8.5, leading=11, alignment=TA_CENTER,
                               textColor=colors.HexColor("#666666"), spaceAfter=10))
    styles.add(ParagraphStyle(name="Small", fontSize=8, leading=11, textColor=colors.HexColor("#777777")))

    gen_dt = datetime.now(IST)
    timestamp_tag = gen_dt.strftime("%d%m%Y%H%M")
    out_pdf = os.path.join(REPORTS_LIVE_DIR, f"Price_Action_Report_{timestamp_tag}.pdf")

    doc = SimpleDocTemplate(out_pdf, pagesize=A4,
                             topMargin=16 * mm, bottomMargin=14 * mm,
                             leftMargin=14 * mm, rightMargin=14 * mm)
    story = []

    # ---------------- Cover Page ----------------
    story.append(Spacer(1, 40 * mm))
    story.append(Paragraph("Price Action Trade Plan", styles["TitleBig"]))
    story.append(Paragraph("BTC &middot; ETH &middot; Gold &middot; Silver &middot; SOL", styles["SubTitle"]))
    story.append(Paragraph("4-Hour, 1-Hour &amp; 15-Minute Multi-Timeframe Read + Iron Condor Strategy", styles["SubTitle"]))
    story.append(Paragraph("Delta Exchange Live Market Data", styles["SubTitle"]))
    gen_time = gen_dt.strftime("%d %b %Y, %H:%M IST")
    story.append(Spacer(1, 6 * mm))
    story.append(Paragraph(f"Generated: {gen_time}", styles["SubTitle"]))
    story.append(Spacer(1, 30 * mm))
    story.append(HRFlowable(width="80%", thickness=1, color=colors.HexColor("#cccccc"), hAlign="CENTER"))
    story.append(Spacer(1, 6 * mm))
    disclaimer = (
        "This report applies a rule-based, structure-only price-action methodology "
        "(swing highs/lows, trend sequencing, support/resistance clustering) to live OHLC data pulled "
        "from Delta Exchange's public market-data API. It is generated for educational / research purposes "
        "and is <b>not financial advice</b>. Crypto, gold and silver derivatives are highly leveraged and "
        "volatile instruments - always size positions using the stop-loss distance shown and risk only a small, "
        "pre-defined percentage of capital per trade."
    )
    story.append(Paragraph(disclaimer, ParagraphStyle(name="Disclaimer", parent=styles["Body"], alignment=TA_CENTER,
                                                        fontSize=9, textColor=colors.HexColor("#555555"))))
    story.append(PageBreak())

    # ---------------- Methodology Page ----------------
    story.append(Paragraph("Strategy &amp; Methodology - How These Levels Were Built", styles["AssetHeading"]))
    story.append(Paragraph(
        "<b>Strategy applied: Multi-Timeframe Trend-Aligned Support/Resistance Pullback (MTF-TASR).</b> "
        "This is a classic top-down price-action approach used by professional discretionary traders: trade only "
        "in the direction of the highest timeframe's trend, use the middle timeframe to map the structure (support/"
        "resistance), and use the lowest timeframe purely to time entries with a tight, logical stop.",
        styles["Body"]))
    method_points = [
        "<b>1. 4-Hour chart = Dominant Trend Filter.</b> This sets the only direction we want to trade with full "
        "conviction (Buy-only in a 4H uptrend, Sell-only in a 4H downtrend). If the 4H has no clear trend, the "
        "instrument is treated as a higher-timeframe range (best suited to range-fade trades or an Iron Condor).",
        "<b>2. 1-Hour chart = Structure Map.</b> 5-bar fractal swing highs/lows are clustered (within ~0.15%) into "
        "clean horizontal support/resistance zones - treat each level as a small zone, not a laser line. This is "
        "also where the stop-loss and Target 2 (swing) levels are anchored.",
        "<b>3. Diagonal Trendline Check.</b> Alongside the horizontal zones, a least-squares diagonal trendline is "
        "fitted through the most recent swing lows (rising support trendline) and swing highs (falling resistance "
        "trendline) on both the 4H and 1H charts - exactly as a discretionary trader would draw one by hand. "
        "Price holding above a rising support trendline, or below a falling resistance trendline, confirms the "
        "diagonal structure is intact; a close through either line is an early warning that the prevailing "
        "structure may be fading, even before a horizontal level is touched. Each asset page reports this "
        "diagonal read for both timeframes, and the lines themselves are drawn directly on the 4H and 1H charts.",
        "<b>4. 15-Minute chart = Entry Trigger.</b> Once price pulls back into the 1H zone in the direction of the "
        "4H trend, the 15M chart times the actual entry (rejection wick / engulfing candle / break of minor "
        "counter-structure).",
        "<b>5. Confluence scoring:</b> <b>HIGH PROBABILITY</b> = 4H and 1H trend agree (full alignment - highest "
        "conviction, normal size). <b>MEDIUM PROBABILITY</b> = 4H trends but 1H is pulling back/ranging (valid "
        "pullback-in-trend entry, standard size). <b>LOW PROBABILITY / RANGE-ONLY</b> = no clear 4H trend "
        "(reduced size, fade range edges only, or prefer the Iron Condor structure instead of a directional bet).",
        "<b>6. Entries:</b> BUY = pullback into the nearest 15M support (within the 1H structure); "
        "SELL = rally into the nearest 15M resistance. Breakout/Breakdown alternates are given for when the "
        "range resolves directionally - all four setups now carry both Target 1 and Target 2 in the levels table. "
        "Before acting on any entry, confirm it with (a) a candle close beyond/at the level in the trade's "
        "direction (not just a wick-touch), (b) RSI(14) on the correct side of 50 (&le;50 for buys, &ge;50 for "
        "sells), and (c) volume on the trigger candle at or above its own trailing 20-bar average - "
        "a backtested A/B comparison confirmed all three checks materially improve trade quality (see the "
        "Backtest Report for the exact before/after figures).",
        "<b>7. Stop-Loss:</b> placed just beyond the most recent 1H swing low (for longs) / swing high (for "
        "shorts), i.e. beyond the point that would invalidate the structure - not an arbitrary percentage.",
        "<b>8. Targets:</b> Target 1 = 1.5x the initial risk (R-multiple); Target 2 = the next opposing swing "
        "level on the 1-Hour chart (for BUY/SELL pullback setups) or the next 4-Hour structural level beyond the "
        "breakout/breakdown entry (for the Breakout/Breakdown setups), with a measured-move fallback if no further "
        "level is mapped. Target 1 is always the nearer objective and Target 2 the further one.",
        "<b>8b. Target Forecast by Timeframe (4 methods):</b> each asset page also includes a dedicated table "
        "projecting Buy/Sell targets on EACH of the 4H/1H/15M timeframes using 4 independent methods - "
        "Risk-Multiple, Fibonacci Extension, ATR Volatility, and Classical Pivot Point - plus their consensus "
        "average, so you can see where multiple independent techniques agree.",
        "<b>9. Iron Condor overlay:</b> for instruments reading RANGE/NEUTRAL on the 4H (no directional edge), a "
        "defined-risk Iron Condor is constructed instead - selling the 1H resistance zone as the short call strike "
        "and the 1H support zone as the short put strike, hedged one strike further out on each side. See the "
        "dedicated Iron Condor section for full Min/Max profit and loss math.",
        "<b>10. Risk management:</b> Risk a fixed small % of capital (e.g. 0.5-1%) per directional idea; if price "
        "reaches the stop-loss, the idea is invalidated - do not average down. For the Iron Condor, risk is "
        "already capped at the quoted Max Loss per lot - never add naked legs to \"fix\" a losing condor.",
    ]
    for p in method_points:
        story.append(Paragraph(p, styles["Body"]))
    story.append(Spacer(1, 4 * mm))
    story.append(HRFlowable(width="100%", thickness=0.6, color=colors.HexColor("#cccccc")))
    story.append(Spacer(1, 4 * mm))
    story.append(Paragraph(
        "<b>Market data source:</b> Delta Exchange public REST API (api.india.delta.exchange) - live perpetual "
        "futures OHLC candles. Gold is tracked via the XAUT (Tether Gold) perpetual and Silver via the SLVON "
        "(iShares Silver / ONDO) perpetual, both of which closely track spot XAU/USD and XAG/USD.", styles["Small"]))
    story.append(PageBreak())

    # ---------------- Breakout vs Rejection Explainer Page ----------------
    story.append(Paragraph("Breakout vs. Rejection - Key Price-Action Concepts", styles["AssetHeading"]))
    story.append(Paragraph(
        "Every level in the Buy/Sell table on each asset's page is tested in one of two ways: price either "
        "<b>breaks</b> through it, or gets <b>rejected</b> by it. Telling these apart correctly, in real time, is "
        "the single most important skill in this strategy - it decides whether you take the Breakout/Breakdown "
        "row or the Buy/Sell (pullback) row from the levels table.", styles["Body"]))

    story.append(Paragraph("What is a Breakout (and Breakdown)?",
                            ParagraphStyle(name="h_breakout", parent=styles["Body"], fontName="Helvetica-Bold",
                                           fontSize=10.5, spaceBefore=4, spaceAfter=3,
                                           textColor=colors.HexColor("#1b8a3a"))))
    story.append(Paragraph(
        "A <b>breakout</b> happens when price pushes through a 1-Hour resistance zone and <b>closes beyond it</b> "
        "(a breakdown is the same event at support, to the downside). In this strategy a breakout is only treated "
        "as valid - i.e. worth taking the \"BUY Breakout (above resistance)\" row - when it shows <b>all</b> of the "
        "following on the 15-Minute chart: (1) a full candle <b>close</b> beyond the level, not just a wick "
        "poking through; (2) <b>rising volume</b> on the breakout candle versus the preceding few candles, showing "
        "real participation rather than a thin spike; (3) <b>agreement with the 4-Hour dominant trend</b> - a "
        "breakout above resistance is far higher-probability during a 4H uptrend than during a 4H downtrend or "
        "range. After a valid breakout, the broken resistance typically flips into new support - the entry can "
        "also be taken on a retest of that former resistance rather than chasing the breakout candle itself.",
        styles["Body"]))

    story.append(Paragraph("What is a (Sell) Rejection?",
                            ParagraphStyle(name="h_rejection", parent=styles["Body"], fontName="Helvetica-Bold",
                                           fontSize=10.5, spaceBefore=6, spaceAfter=3,
                                           textColor=colors.HexColor("#1b4fb0"))))
    story.append(Paragraph(
        "A <b>rejection</b> (a \"sell rejection\" at resistance, or a \"buy rejection\" at support) happens when "
        "price pushes <b>into</b> a level but fails to close beyond it, and instead reverses sharply away - this "
        "is the trigger for the \"SELL (resistance rejection)\" row in the levels table. Classic rejection "
        "signatures on the 15-Minute chart include: (1) a <b>long upper wick</b> (pin bar / rejection wick) at "
        "resistance, showing buyers were overwhelmed by sellers within the same candle; (2) a <b>bearish engulfing "
        "candle</b>, where a down-candle fully swallows the prior up-candle's range; (3) a <b>failure to make a "
        "new high</b> on a second test of the same zone (a lower high forming right at resistance); (4) ideally, "
        "<b>declining volume</b> into the level, suggesting the move lacks the strength to break through. A sell "
        "rejection is the highest-probability short entry precisely when it lines up with a 4H/1H bearish "
        "confluence (SELL-ON-RISE bias) - selling a rejection against a bullish 4H trend is a much lower-probability, "
        "counter-trend trade.", styles["Body"]))

    story.append(Paragraph("How to Tell Them Apart in Real Time",
                            ParagraphStyle(name="h_compare", parent=styles["Body"], fontName="Helvetica-Bold",
                                           fontSize=10.5, spaceBefore=6, spaceAfter=3,
                                           textColor=colors.HexColor("#1b2a4a"))))
    compare_data = [
        ["Signal", "Breakout / Breakdown", "Rejection"],
        ["Candle close", "Closes beyond the level", "Closes back inside the range"],
        ["Wick behaviour", "Small wick, strong-bodied candle", "Long wick through the level (pin bar)"],
        ["Volume", "Rising / above-average", "Flat or declining into the level"],
        ["4H trend alignment", "Confirms the 4H trend continuing", "Often marks a 4H pullback extreme"],
        ["Levels-table row used", "BUY Breakout / SELL Breakdown", "BUY (support bounce) / SELL (resistance rejection)"],
        ["Best follow-up entry", "Retest of the broken level as new S/R", "Immediate entry on the rejection candle close"],
    ]
    cmp_tbl = Table(compare_data, colWidths=[32 * mm, 58 * mm, 58 * mm], hAlign="LEFT")
    cmp_tbl.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1b2a4a")),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("FONTNAME", (0, 1), (0, -1), "Helvetica-Bold"),
        ("FONTSIZE", (0, 0), (-1, -1), 8.2),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.whitesmoke, colors.HexColor("#eef1f7")]),
        ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#bbbbbb")),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
    ]))
    story.append(cmp_tbl)
    story.append(Spacer(1, 3 * mm))
    story.append(Paragraph(
        "<b>Common trap - the false breakout:</b> price wicks beyond the level intrabar but closes back inside "
        "(failing the \"candle close\" test above) - this is actually a rejection wearing a breakout's clothes, "
        "and is one of the most reliable reversal signals when it happens against a weak or absent 4H trend. "
        "This is also precisely the condition an <b>Iron Condor</b> is designed to profit from: a level holds "
        "(gets rejected) rather than breaking, keeping price inside the condor's profit zone through expiry.",
        styles["Body"]))
    story.append(PageBreak())

    # ---------------- How to Spot Breakout/Breakdown Live, Per Symbol ----------------
    story.append(Paragraph("How to Spot a Breakout or Breakdown Live - Per-Symbol Watch Levels", styles["AssetHeading"]))
    story.append(Paragraph(
        "You don't need this report open to catch the next move live - here are the exact 1-Hour structural "
        "levels to watch for each instrument right now, plus a simple, repeatable candle check that confirms a "
        "real break rather than a false one.", styles["Body"]))

    watch_data = [["Instrument", "Current Price", "Watch for BREAKOUT above", "Watch for BREAKDOWN below"]]
    for symbol in ASSET_ORDER:
        plan = all_plans[symbol]["plan"]
        watch_data.append([
            ASSET_NAMES[symbol].split(" (")[0],
            fmt(plan["current_price"], symbol),
            fmt(plan["breakout_entry"], symbol),
            fmt(plan["breakdown_entry"], symbol),
        ])
    watch_tbl = Table(watch_data, colWidths=[28 * mm, 30 * mm, 48 * mm, 48 * mm], hAlign="LEFT")
    watch_tbl.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1b2a4a")),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("FONTSIZE", (0, 0), (-1, -1), 8.6),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.whitesmoke, colors.HexColor("#eef1f7")]),
        ("TEXTCOLOR", (2, 1), (2, -1), colors.HexColor("#1b8a3a")),
        ("TEXTCOLOR", (3, 1), (3, -1), colors.HexColor("#b00020")),
        ("FONTNAME", (2, 1), (3, -1), "Helvetica-Bold"),
        ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#bbbbbb")),
        ("ALIGN", (1, 0), (-1, -1), "CENTER"),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("TOPPADDING", (0, 0), (-1, -1), 5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
    ]))
    story.append(watch_tbl)
    story.append(Spacer(1, 4 * mm))

    story.append(Paragraph("The 3-Step Live Confirmation Checklist (use for ANY symbol above)",
                            ParagraphStyle(name="h_checklist", parent=styles["Body"], fontName="Helvetica-Bold",
                                           fontSize=10.5, spaceBefore=2, spaceAfter=4,
                                           textColor=colors.HexColor("#1b2a4a"))))
    checklist_points = [
        "<b>Step 1 - Watch the level, not the news.</b> Pull up the symbol's chart and mark the Breakout or "
        "Breakdown price from the table above as a horizontal line. Ignore every price move until price actually "
        "reaches that line.",
        "<b>Step 2 - Wait for the CANDLE CLOSE, not just a touch.</b> When price trades through the line, do "
        "nothing until the current candle finishes and closes. On the <b>1-Hour chart</b>, a close beyond the "
        "line is the primary, most reliable signal. If you're watching live and want earlier (but slightly "
        "less reliable) confirmation, a <b>15-Minute candle close</b> beyond the line can be used instead - "
        "just know it carries more false-signal risk than waiting for the 1H close.",
        "<b>Step 3 - Check the volume bar under that candle.</b> Compare it to the previous 2-3 candles' volume "
        "bars. Rising / above-average volume on the breaking candle = genuine participation, a real break. "
        "Flat or shrinking volume = weak hands, treat it with suspicion even if the candle closed beyond the line.",
        "<b>(Optional, higher-confidence) Step 4 - Wait for the retest.</b> After a valid break, price often "
        "pulls back to \"kiss\" the broken level before continuing (old resistance becomes new support on a "
        "breakout; old support becomes new resistance on a breakdown). Entering on that retest - once it holds - "
        "is typically the safer, higher reward:risk entry versus chasing the original breakout candle.",
    ]
    for p in checklist_points:
        story.append(Paragraph(p, styles["Body"]))
    story.append(Spacer(1, 2 * mm))
    story.append(Paragraph(
        "<b>Red flag to remember:</b> if price pierces the line by a wick only and the candle closes back "
        "<i>inside</i> the range before you've acted, that is <b>not</b> a breakout/breakdown - it is a rejection "
        "(see the previous page), and the correct reaction is to fade it back into the range, not chase it.",
        ParagraphStyle(name="redflag", parent=styles["Body"], fontSize=9, textColor=colors.HexColor("#b05a00"))))
    story.append(PageBreak())

    # ---------------- Summary Table ----------------
    story.append(Paragraph("Quick-Reference Summary - All Instruments", styles["AssetHeading"]))
    summary_rows = [["Instrument", "Price", "4H Trend", "Confluence", "Buy Entry", "Buy SL", "Sell Entry", "Sell SL"]]
    for symbol in ASSET_ORDER:
        plan = all_plans[symbol]["plan"]
        conf_short = plan["confluence"].split(" - ")[0].replace(" PROBABILITY", "").replace(" / RANGE-ONLY", "")
        summary_rows.append([
            ASSET_NAMES[symbol].split(" (")[0], fmt(plan["current_price"], symbol),
            plan["trend_4h"].split(" (")[0],
            conf_short,
            fmt(plan["buy_entry"], symbol), fmt(plan["buy_sl"], symbol),
            fmt(plan["sell_entry"], symbol), fmt(plan["sell_sl"], symbol),
        ])
    sum_tbl = Table(summary_rows, colWidths=[22 * mm, 20 * mm, 22 * mm, 20 * mm, 20 * mm, 18 * mm, 20 * mm, 18 * mm], hAlign="LEFT")
    sum_tbl.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1b2a4a")),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("FONTSIZE", (0, 0), (-1, -1), 7.6),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.whitesmoke, colors.HexColor("#eef1f7")]),
        ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#bbbbbb")),
        ("ALIGN", (1, 0), (-1, -1), "CENTER"),
        ("TOPPADDING", (0, 0), (-1, -1), 5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
    ]))
    story.append(sum_tbl)
    story.append(PageBreak())

    # ---------------- Per-asset pages ----------------
    for symbol in ASSET_ORDER:
        info = all_plans[symbol]
        h4, h1, m15, plan = info["h4"], info["h1"], info["m15"], info["plan"]

        story.append(Paragraph(ASSET_NAMES[symbol], styles["AssetHeading"]))
        story.append(Paragraph(f"BIAS:&nbsp;&nbsp;{plan['bias']}", styles["BiasBanner"]))
        story.append(Paragraph(narrative(symbol, h4, h1, m15, plan), styles["Body"]))
        story.append(Spacer(1, 2 * mm))
        story.append(build_levels_table(symbol, plan, styles))
        story.append(Spacer(1, 4 * mm))

        img0 = Image(os.path.join(CHART_DIR, f"{symbol}_4h.png"), width=168 * mm, height=63 * mm)
        story.append(img0)
        story.append(Paragraph(f"{ASSET_NAMES[symbol]} - 4 Hour chart (dominant trend filter)", styles["ChartCaption"]))
        story.append(PageBreak())

        story.append(Paragraph(f"{ASSET_NAMES[symbol]} - Target Forecast by Timeframe (4 Methods)",
                                styles["AssetHeading"]))
        story.append(Paragraph(
            "Each timeframe's own Buy and Sell entry is projected forward using four independent, "
            "well-established target-setting methods, so you can see where they agree (higher confidence) "
            "and where they diverge: <b>(1) Risk-Multiple</b> - 1.5x this trade's own stop-loss distance; "
            "<b>(2) Fibonacci Extension</b> - 161.8% projection of the most recent completed swing leg; "
            "<b>(3) ATR Volatility</b> - 2x the current Average True Range from entry, adapting to this "
            "instrument's live volatility; <b>(4) Classical Pivot Point</b> - the nearest floor-trader pivot "
            "level (R1/R2 for longs, S1/S2 for shorts) derived from the prior bar's High/Low/Close. The "
            "<b>Consensus</b> column is the simple average of all four - a quick single number when the "
            "four methods broadly agree.", styles["Body"]))
        tm_tbl = build_target_methods_table(symbol, plan, styles)
        if tm_tbl:
            story.append(tm_tbl)
        story.append(PageBreak())

        story.append(Paragraph(ASSET_NAMES[symbol], styles["AssetHeading"]))
        img1 = Image(os.path.join(CHART_DIR, f"{symbol}_1h.png"), width=168 * mm, height=63 * mm)
        story.append(img1)
        story.append(Paragraph(f"{ASSET_NAMES[symbol]} - 1 Hour chart with Buy / Sell / Stop-Loss levels", styles["ChartCaption"]))

        img2 = Image(os.path.join(CHART_DIR, f"{symbol}_15m.png"), width=168 * mm, height=63 * mm)
        story.append(img2)
        story.append(Paragraph(f"{ASSET_NAMES[symbol]} - 15 Minute chart (entry trigger timeframe)", styles["ChartCaption"]))

        story.append(PageBreak())

    # ---------------- Options Strategy Section ----------------
    story.append(Paragraph("Options Strategy - Call / Put, Strike &amp; Expiry", styles["AssetHeading"]))
    story.append(Paragraph(
        "Delta Exchange currently lists live options chains only for <b>Bitcoin (BTC)</b>, <b>Ethereum (ETH)</b> "
        "and <b>Gold (XAUT)</b>. There is <b>no listed options market for Solana (SOL) or Silver (SLVON)</b> on "
        "Delta Exchange at this time - for those two, trade the directional bias using the perpetual futures "
        "Buy/Sell/Stop-Loss levels already given on their respective pages. "
        "For BTC/ETH/Gold below, two expiries are shown: a <b>Fast</b> expiry sized to the 15-Minute entry "
        "trigger, and a <b>Swing</b> expiry sized to the 1-Hour structure target. Strikes shown are At-The-Money "
        "(delta &asymp; 0.50) for the cleanest directional exposure; premiums and deltas are <b>live mid-market "
        "marks</b> at report generation time and will move with the underlying.", styles["Body"]))

    opt_by_symbol = {}
    for r in options_rows:
        opt_by_symbol.setdefault(r["symbol"], []).append(r)

    for symbol in ["BTCUSD", "ETHUSD", "XAUTUSD"]:
        rows = opt_by_symbol.get(symbol, [])
        if not rows:
            continue
        plan = all_plans[symbol]["plan"]
        story.append(Spacer(1, 3 * mm))
        story.append(Paragraph(f"{ASSET_NAMES[symbol]} &ndash; {plan['bias']}",
                                ParagraphStyle(name=f"opt_{symbol}", parent=styles["Body"],
                                               fontName="Helvetica-Bold", fontSize=10.5, spaceAfter=3,
                                               textColor=colors.HexColor("#1b2a4a"))))
        for row in sorted(rows, key=lambda r: r["horizon"], reverse=True):
            horizon_label = "SWING (1H-structure target)" if row["horizon"] == "swing" else "FAST (15M entry trigger)"
            story.append(Paragraph(
                f"<b>{horizon_label}</b> &nbsp;&ndash;&nbsp; Expiry: <b>{option_expiry_label(row['expiry'])}</b> "
                f"({row['days_left']} left) &nbsp;|&nbsp; Spot at generation: {fmt(row['spot'], symbol)}",
                ParagraphStyle(name=f"h_{symbol}_{row['horizon']}", parent=styles["Small"], fontSize=8.6, spaceBefore=4, spaceAfter=2)))
            story.append(build_options_table(row, symbol))
            story.append(Spacer(1, 2 * mm))
        story.append(Spacer(1, 3 * mm))

    story.append(Spacer(1, 3 * mm))
    story.append(HRFlowable(width="100%", thickness=0.6, color=colors.HexColor("#cccccc")))
    story.append(Spacer(1, 3 * mm))
    story.append(Paragraph(
        "<b>How to use this:</b> Enter the option in the direction marked \"primary\" only once the underlying "
        "price action confirms the corresponding Buy/Sell trigger level from this asset's levels table (don't buy "
        "the option just because a level is nearby - wait for the candle confirmation). Treat the stop-loss as "
        "the underlying price level, not a fixed premium % - exit the option immediately if the underlying trades "
        "through the stop-loss. Target 1 / Target 2 on the underlying is where you book profit by selling the "
        "option back to the market; do not hold purely speculative positions to expiry. Position-size using the "
        "quoted premium as your maximum defined risk per lot.", styles["Body"]))
    story.append(PageBreak())

    # ---------------- Iron Condor Section ----------------
    story.append(Paragraph("Iron Condor - Defined-Risk Range Strategy", styles["AssetHeading"]))
    story.append(Paragraph(
        "An <b>Iron Condor</b> is a non-directional, theta-positive options structure built by <b>selling</b> an "
        "out-of-the-money Call and an out-of-the-money Put (collecting premium), each hedged by <b>buying</b> a "
        "further out-of-the-money Call/Put for protection. It profits if the underlying stays between the two "
        "short strikes through expiry - the ideal strategy whenever the 4-Hour chart shows no clear dominant "
        "trend (RANGE/NEUTRAL confluence), i.e. when a level is expected to hold (be <b>rejected</b>) rather than "
        "<b>break</b> (see the Breakout vs. Rejection page). Both max profit and max loss are fully defined the "
        "moment the trade is placed. <b>The condors below use a near-term weekly expiry</b> (roughly a week out) "
        "to balance meaningful premium collected against manageable gamma/theta risk - short strikes are placed "
        "at the 1-Hour resistance (short call) and 1-Hour support (short put) zones identified by the "
        "price-action engine; long strikes are the next listed strike further out-of-the-money for protection.",
        styles["Body"]))

    today_date = datetime.now(IST).date()
    for symbol in ["BTCUSD", "ETHUSD", "XAUTUSD"]:
        condor = condors.get(symbol)
        if not condor:
            continue
        plan = all_plans[symbol]["plan"]
        expiry_date = datetime.fromisoformat(condor["expiry"].replace("Z", "+00:00")).date()
        is_0dte = expiry_date == today_date
        days_out = (expiry_date - today_date).days
        expiry_tag = "TODAY (0DTE)" if is_0dte else f"~{days_out} day{'s' if days_out != 1 else ''} out (weekly)"
        story.append(Spacer(1, 4 * mm))
        story.append(Paragraph(f"{ASSET_NAMES[symbol]} Iron Condor &ndash; Expiry {option_expiry_label(condor['expiry'])} &ndash; {expiry_tag}",
                                ParagraphStyle(name=f"ic_{symbol}", parent=styles["Body"],
                                               fontName="Helvetica-Bold", fontSize=11.5, spaceAfter=4,
                                               textColor=colors.HexColor("#1b2a4a"))))
        story.append(build_condor_legs_table(condor, symbol))
        story.append(Spacer(1, 2 * mm))
        story.append(build_condor_summary_table(condor, symbol))
        story.append(Spacer(1, 2 * mm))
        rr = condor["max_profit"] / condor["max_loss"] if condor["max_loss"] else float("inf")
        if rr < 1.0:
            story.append(Paragraph(
                f"&#9888; <b>Caution:</b> this condor's reward:risk is {rr:.2f}:1 (max loss exceeds max profit) at "
                f"current live pricing. The wide, far-OTM strikes required by the current 1H support/resistance "
                f"zones leave relatively little premium to collect on this expiry. Consider this a lower-quality "
                f"setup right now - tighter strikes (closer to spot, accepting more assignment risk) or waiting "
                f"for a cleaner range-bound (LOW/no 4H trend) read would improve the credit collected.",
                ParagraphStyle(name=f"warn_{symbol}", parent=styles["Body"], fontSize=8.6,
                                textColor=colors.HexColor("#b05a00"), spaceAfter=4)))
        story.append(Spacer(1, 2 * mm))
        img_ic = Image(os.path.join(CHART_DIR, f"{symbol}_iron_condor.png"), width=160 * mm, height=96 * mm)
        caption = Paragraph(f"{ASSET_NAMES[symbol]} - Iron Condor payoff diagram at expiry (per 1 lot)", styles["ChartCaption"])
        story.append(KeepTogether([img_ic, caption]))
        story.append(PageBreak())

    story.append(Paragraph(
        "<b>No options market for Solana (SOL) or Silver (SLVON):</b> Delta Exchange does not currently list "
        "options on these two underlyings, so an Iron Condor cannot be constructed for them. Trade their RANGE "
        "bias using the perpetual futures Buy/Sell/Stop-Loss levels on their respective pages instead.",
        styles["Body"]))
    story.append(Spacer(1, 3 * mm))
    story.append(HRFlowable(width="100%", thickness=0.6, color=colors.HexColor("#cccccc")))
    story.append(Spacer(1, 3 * mm))
    story.append(Paragraph(
        "<b>Managing the Iron Condor:</b> Close the entire 4-leg structure (don't leg out) if the underlying "
        "closes decisively beyond either short strike before expiry - this is the price-action signal that the "
        "range has broken and the thesis is invalidated. Many professional condor traders take profit early at "
        "50-75% of max profit rather than holding to expiry, and will roll the untested side closer if one side "
        "is severely tested. Never remove the long (protective) legs to \"save on cost\" - that converts a "
        "defined-risk trade into an undefined-risk one.", styles["Body"]))

    doc.build(story)
    print(f"PDF generated: {out_pdf}")
    return out_pdf


if __name__ == "__main__":
    main()
