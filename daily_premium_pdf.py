"""
Daily Premium backtest report (PDF) built from a daily_premium_bt.run_backtest
report: headline results, equity curve, monthly returns, the rules and
settings, breakdowns (month / coin / entry time), costs and risk notes, and
the full trade log. Written to reports/daily_premium/.
"""
import os
from collections import defaultdict
from datetime import datetime, timedelta, timezone

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import matplotlib.dates as mdates
from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import (Image, PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table,
                                TableStyle)

BASE = os.path.dirname(os.path.abspath(__file__))
OUT_DIR = os.path.join(BASE, "reports", "daily_premium")
IST = timezone(timedelta(hours=5, minutes=30))

# Chart colours (validated pair: blue = gain, red = loss; text/grid neutral).
GAIN, LOSS, TEXT, MUTED, GRID = "#257de0", "#dc3c3d", "#191919", "#666666", "#e7e7e7"
HEAD_BG = colors.HexColor("#f2f4f7")
LINE = colors.HexColor("#d9dde3")


def _ist_hour(h):
    m = (int(h) * 60 + 330) % 1440
    return f"{m // 60:02d}:{m % 60:02d}"


def _money(v, signed=False):
    if v is None:
        return "-"
    s = f"{abs(v):,.2f}"
    return (("+" if v >= 0 else "-") if signed else ("-" if v < 0 else "")) + "$" + s


def _pct(v, d=1, signed=False):
    if v is None:
        return "-"
    return f"{v:+.{d}f}%" if signed else f"{v:.{d}f}%"


def _style_table(t, header=True, zebra=True, font=8):
    st = [("FONT", (0, 0), (-1, -1), "Helvetica", font),
          ("TEXTCOLOR", (0, 0), (-1, -1), colors.HexColor(TEXT)),
          ("LINEBELOW", (0, 0), (-1, -1), 0.25, LINE),
          ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
          ("TOPPADDING", (0, 0), (-1, -1), 3), ("BOTTOMPADDING", (0, 0), (-1, -1), 3)]
    if header:
        st += [("FONT", (0, 0), (-1, 0), "Helvetica-Bold", font), ("BACKGROUND", (0, 0), (-1, 0), HEAD_BG),
               ("TEXTCOLOR", (0, 0), (-1, 0), colors.HexColor(MUTED))]
    t.setStyle(TableStyle(st))
    return t


def _equity_png(curve, path):
    xs = [datetime.fromisoformat(p["time"]) for p in curve]
    ys = [p["equity"] for p in curve]
    fig, ax = plt.subplots(figsize=(7.2, 2.8), dpi=160)
    ax.plot(xs, ys, color=GAIN, linewidth=1.6)
    ax.fill_between(xs, ys, min(ys), color=GAIN, alpha=0.08, linewidth=0)
    ax.set_ylabel("Strategy capital (USD)", color=MUTED, fontsize=8)
    _axes(ax)
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%b %y"))
    ax.annotate(f"${ys[-1]:,.0f}", (xs[-1], ys[-1]), textcoords="offset points", xytext=(-4, 6), ha="right",
                fontsize=8, color=TEXT)
    fig.tight_layout()
    fig.savefig(path)
    plt.close(fig)


def _months_png(months, path):
    labels = [datetime.strptime(m["month"], "%Y-%m").strftime("%b %y") for m in months]
    vals = [m["return_pct"] or 0 for m in months]
    fig, ax = plt.subplots(figsize=(7.2, 2.6), dpi=160)
    bars = ax.bar(labels, vals, color=[GAIN if v >= 0 else LOSS for v in vals], width=0.62, edgecolor="white",
                  linewidth=1)
    for b, v in zip(bars, vals):
        ax.annotate(f"{v:+.1f}%", (b.get_x() + b.get_width() / 2, max(v, 0)), textcoords="offset points",
                    xytext=(0, 3), ha="center", fontsize=6.5, color=TEXT)
    ax.axhline(0, color=MUTED, linewidth=0.6)
    ax.set_ylabel("Return in the month", color=MUTED, fontsize=8)
    _axes(ax)
    ax.tick_params(axis="x", labelsize=7)
    fig.tight_layout()
    fig.savefig(path)
    plt.close(fig)


def _axes(ax):
    for s in ("top", "right"):
        ax.spines[s].set_visible(False)
    for s in ("left", "bottom"):
        ax.spines[s].set_color(GRID)
    ax.grid(axis="y", color=GRID, linewidth=0.6)
    ax.set_axisbelow(True)
    ax.tick_params(colors=MUTED, labelsize=7.5)


def _example_table(r, P):
    side = "put" if r.get("sides") == "P" else "call"
    short = r["short_put"] if side == "put" else r["short_call"]
    long_ = r["long_put"] if side == "put" else r["long_call"]
    L = side[0].upper()
    import daily_premium_bt as bt
    cv = bt.CONTRACT_VALUE[r["underlying"]]
    lots = r["lots"]
    entry = datetime.fromisoformat(r["entry_time"]).astimezone(IST).strftime("%d %b %Y %H:%M IST")
    if r["reason"] in ("TAKE_PROFIT", "PROFIT_LOCK"):
        res = (f"{'take profit' if r['reason'] == 'TAKE_PROFIT' else 'profit lock'} at {datetime.fromisoformat(r['exit_time']).astimezone(IST).strftime('%H:%M IST')}: "
               f"bought back for {r['exit_cost']:.2f} (incl. fees)")
    else:
        res = f"held to 17:30, settled at {r['settle']:,.1f}: paid {r['exit_cost']:.2f} of the {r['width']:g} width"
    trend = (f"{r['trend_avg']:,.1f} - price {'above' if side == 'put' else 'below'} it -> sell a {side} spread"
             if r.get("trend_avg") else f"sell a {side} spread")
    rows = [["Step", "Numbers"],
            ["Coin / entry", f"{r['underlying']}, {entry}, price {r['spot']:,.1f}"],
            ["24-hour average", trend],
            ["Expected move", f"+/- {r['expected_move']:,.1f} (straddle / 0.8)"],
            ["Strikes", f"sell {short:g}{L} ({abs(short - r['spot']):,.0f} away), buy {long_:g}{L} (width {r['width']:g})"],
            ["Premium", f"{r['leg_prices'].get(f'{L}{short:g}', 0):.2f} sold - {r['leg_prices'].get(f'{L}{long_:g}', 0):.2f} bought "
                        f"(at mark) = credit {r['credit']:.2f} after the bid/ask spread"],
            ["Size", f"{lots} lots: max loss {_money(r['max_loss'] * cv * lots)} "
                     f"({100 * r['max_loss'] * cv * lots / r['equity_before']:.1f}% of {_money(r['equity_before'])})"],
            ["Result", f"{res} -> P&amp;L {_money(r['pnl_usd'], True)}"]]
    t = Table([[Paragraph(a, P), Paragraph(b, P)] for a, b in rows], colWidths=[32 * mm, 148 * mm], hAlign="LEFT")
    return _style_table(t)


def _is_default(st):
    import daily_premium_bt as bt
    d = bt.DEFAULTS
    keys = ("k", "w", "tp", "strike_rule", "short_premium", "risk_pct", "trend_hours", "em_source", "max_trades_per_day", "max_risk_usd", "min_iv_rv", "max_iv_rv", "pause_below_avg_days", "skip_weekdays", "low_iv", "low_iv_size", "default_sl_atr")
    return (sorted(st.get("entry_hours_utc") or []) == sorted(d["entry_hours_utc"])
            and all(str(st.get(k)) == str(d[k]) for k in keys) and sorted(st["underlyings"]) == ["BTC", "ETH"])


def build_pdf(report, path=None):
    os.makedirs(OUT_DIR, exist_ok=True)
    s, st, trades, months = report["summary"], report["settings"], report["trades"], report["months"]
    stamp = datetime.now(IST).strftime("%Y%m%d_%H%M%S")
    path = path or os.path.join(OUT_DIR, f"Daily_Premium_Backtest_{s['from_date']}_{s['to_date']}_{stamp}.pdf")
    eq_png, mo_png = path + ".equity.png", path + ".months.png"
    _equity_png(report["equity_curve"], eq_png)
    if months:
        _months_png(months, mo_png)

    ss = getSampleStyleSheet()
    H1 = ParagraphStyle("h1", parent=ss["Title"], fontSize=18, leading=22, spaceAfter=4, textColor=colors.HexColor(TEXT))
    H2 = ParagraphStyle("h2", parent=ss["Heading2"], fontSize=12, spaceBefore=10, spaceAfter=5, keepWithNext=1,
                        textColor=colors.HexColor(TEXT))
    P = ParagraphStyle("p", parent=ss["BodyText"], fontSize=8.8, leading=12.5, textColor=colors.HexColor(TEXT))
    SMALL = ParagraphStyle("s", parent=P, fontSize=7.8, leading=10.5, textColor=colors.HexColor(MUTED))
    SUB = ParagraphStyle("sub", parent=P, alignment=TA_CENTER, textColor=colors.HexColor(MUTED))

    hours = st.get("entry_hours_utc") or [st.get("entry_hour_utc")]
    hours_ist = ", ".join(_ist_hour(h) for h in sorted(hours))
    evening = any(int(h) >= 12 for h in hours)  # after 17:30 IST: the next day's expiry
    story = [Paragraph("Daily Premium - Backtest Report", H1),
             Paragraph(f"Daily BTC / ETH option credit spreads &nbsp;|&nbsp; {s['from_date']} to {s['to_date']} "
                       f"&nbsp;|&nbsp; generated {datetime.now(IST).strftime('%d %b %Y %H:%M')} IST", SUB),
             Spacer(1, 8)]
    d0 = datetime.strptime(s["from_date"], "%Y-%m-%d").strftime("%d %b %Y")
    d1 = datetime.strptime(s["to_date"], "%Y-%m-%d").strftime("%d %b %Y")
    HERO = ParagraphStyle("hero", parent=P, fontSize=13, leading=18, alignment=TA_CENTER)
    story += [Paragraph(f"<b>{_money(s['start_capital'])}</b> invested on {d0} &rarr; <b>{_money(s['end_capital'])}</b> "
                        f"on {d1} &nbsp;({_pct(s['total_return_pct'], 1, True)})", HERO), Spacer(1, 8)]

    # headline
    kpis = [["Win rate", _pct(s["win_rate"]), "Total return", _pct(s["total_return_pct"], 1, True)],
            ["Trades", f"{s['trades']} ({s['take_profit_exits']} take profit, {s['expiry_exits']} expiry)",
             "Average month", _pct(s["avg_month_pct"], 2, True)],
            ["Profit factor", f"{s['profit_factor']}", "Max drawdown", _pct(s["max_drawdown_pct"], 1)],
            ["Capital", f"{_money(s['start_capital'])} -> {_money(s['end_capital'])}", "Worst month",
             _pct(s["worst_month_pct"], 2, True)],
            ["Losing months", f"{s['losing_months']} of {s['months']}", "Worst trade (of capital)",
             _pct(s["worst_trade_pct"], 2, True)]]
    if s.get("total_fees") is not None:
        kpis += [["Profit before costs", _money(s.get("gross_profit"), True), "Exchange fees (deducted)",
                  _money(-s["total_fees"], True)],
                 ["Profit after costs", _money(s.get("net_profit"), True), "Bid/ask spread (deducted)",
                  _money(-s.get("total_spread_cost", 0), True)]]
    t = Table(kpis, colWidths=[30 * mm, 58 * mm, 40 * mm, 40 * mm])
    _style_table(t, header=False, font=9)
    t.setStyle(TableStyle([("FONT", (0, 0), (0, -1), "Helvetica", 8.5), ("FONT", (2, 0), (2, -1), "Helvetica", 8.5),
                           ("TEXTCOLOR", (0, 0), (0, -1), colors.HexColor(MUTED)),
                           ("TEXTCOLOR", (2, 0), (2, -1), colors.HexColor(MUTED)),
                           ("FONT", (1, 0), (1, -1), "Helvetica-Bold", 9), ("FONT", (3, 0), (3, -1), "Helvetica-Bold", 9)]))
    trend_rule = (f"Trend side only: put credit spread when the price is above its {st.get('trend_hours', 24)}-hour "
                  f"average, call credit spread when below")
    strat = [["Strategy used", ""],
             ["Coins", ", ".join(st["underlyings"]) + " options expiring at the next 17:30 IST"],
             ["Entry times (IST)", hours_ist + " - one trade per coin at a time"
              + (f", at most {st['max_trades_per_day']} trades a day" if st.get("max_trades_per_day") else "")],
             ["What is sold", trend_rule],
             ["Skip", "; ".join(x for x in (
                 f"no trade when options are cheap: the straddle's expected move below {float(st['min_iv_rv']):g}x "
                 f"the move the last 3 days' price swings imply" if st.get("min_iv_rv") else "",
                 f"no trade when options are expensive: above {float(st['max_iv_rv']):g}x that move"
                 if st.get("max_iv_rv") else "") if x) or "no option-price filter"],
             ["Pause", (f"no new trades on a day when the strategy's running result (every trade counted, also the "
                        f"skipped ones) is below its average of the last {int(st['pause_below_avg_days'])} days"
                        if st.get("pause_below_avg_days") else "none")],
             ["Days off", ("no trades on " + ", ".join(("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")[int(x)]
                                                     for x in st["skip_weekdays"])
                           + " (UTC); the pause still counts them") if st.get("skip_weekdays") else "none"],
             ["Calm market", ((f"annual IV at or below {float(st['low_iv']) * 100:g}%: "
                               + (f"{float(st['low_iv_size']):g}x size" if st.get("low_iv_size") else
                                  "no trade (followed with 0 lots, so it still holds the coin's slot)"))
                              if st.get("low_iv") else "normal size")],
             ["Short strike", (f"the option whose price is about {float(st.get('short_premium') or 0.16):g}x the expected move "
                               f"(at-the-money straddle)" if st.get("strike_rule") == "premium" else
                               f"{st['k']}x the expected move (at-the-money straddle) from the price")],
             ["Protection", f"long option {st['w']}x the move further out - fixes the maximum loss"],
             ["Take profit", f"when {round(float(st['tp']) * 100)}% of the premium is kept, else settle at 17:30"],
             ["Stop-loss", ((f"on the coin price: the farther of the option chain's stop (just past the open-interest wall "
                             f"or the break-even, the nearer) and the sold strike +/- {float(st['default_sl_atr']):g}x ATR(14) "
                             f"of 1-hour candles, worked out every 5 minutes; the trade closes when the price reaches it"
                             + ("; also " if st.get("usd_stop") or st.get("sl_x") else ""))
                            if st.get("default_sl_atr") else "")
              + (("dollar stop (below)" if st.get("usd_stop") else
                  ("" if st.get("default_sl_atr") else "none - the protective option is the stop")) if not st.get("sl_x") else
                 f"close when buying back costs {st['sl_x']}x the premium")],
             ["Size", (f"contracts as for the {st['k']}x-move spread: its max loss {st['risk_pct']}% of the strategy capital, compounding"
                       if st.get("strike_rule") == "premium" and st.get("size_from_em_strikes", True) else
                       f"max loss per trade {st['risk_pct']}% of the strategy capital, compounding")
                      + (f", but never more than ${float(st['max_risk_usd']):,.0f} per trade" if st.get("max_risk_usd") else "")]]
    if st.get("daily_limit_usd") or st.get("daily_limit_pct"):
        lim = f"the higher of ${float(st.get('daily_limit_usd') or 0):,.0f} and {float(st.get('daily_limit_pct') or 0):g}% of the capital"
        strat.append(["Daily loss limit", (f"{lim}: the day's trades are sized so together they can never lose more"
                                            if st.get("daily_limit_mode", "budget") == "budget" else
                                            f"{lim}: all open trades are closed once the day's loss reaches it (checked every 5 minutes)")])
    if st.get("max_risk_usd"):
        strat.append(["Max loss per trade", f"${float(st['max_risk_usd']):,.0f}"])
    if st.get("lots_cap"):
        strat.append(["Max contracts per trade", f"{int(st['lots_cap']):,}"])
    for k_, v_ in (st.get("extra_rows") or []):
        strat.append([k_, v_])
    if st.get("buy_option"):
        strat.append(["Extra: buy option", st["buy_option"]])
    if st.get("pyramid"):
        strat.append(["Add lots in profit", "once a trade has kept 50% of its premium, a second credit spread of the same size is "
                                            "sold on the same side, 1.0x the remaining expected move from the price (once per trade); "
                                            "take profit then applies to both together"])
    if st.get("usd_stop"):
        strat.append(["Dollar stop", f"close a trade when its open loss reaches ${float(st['usd_stop']):,.0f} "
                                     f"(checked every 5 minutes)"])
    if st.get("daily_loss_pct"):
        strat.append(["Daily loss limit", f"no new entries after closed losses of {st['daily_loss_pct']}% in a day"])
    sb = Table([[Paragraph(f"<b>{a}</b>" if i == 0 else a, P), Paragraph(b, P)] for i, (a, b) in enumerate(strat)],
               colWidths=[38 * mm, 142 * mm], hAlign="LEFT")
    sb.setStyle(TableStyle([("SPAN", (0, 0), (1, 0)), ("BACKGROUND", (0, 0), (-1, 0), HEAD_BG),
                            ("BOX", (0, 0), (-1, -1), 0.5, LINE), ("LINEBELOW", (0, 0), (-1, -1), 0.25, LINE),
                            ("TOPPADDING", (0, 0), (-1, -1), 2), ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
                            ("TEXTCOLOR", (0, 1), (0, -1), colors.HexColor(MUTED))]))
    story += [t, Spacer(1, 8), sb, PageBreak(), Paragraph("Strategy capital over time", H2),
              Image(eq_png, width=180 * mm, height=70 * mm)]
    if months:
        story += [Paragraph("Return by month", H2), Image(mo_png, width=180 * mm, height=65 * mm)]

    # rules
    story += [PageBreak(), Paragraph("How the strategy trades", H2)]
    rules = [
        f"Entries every day at <b>{hours_ist} IST</b> on {', '.join(st['underlyings'])} options that expire the "
        + ("<b>next 17:30 IST</b> (12:00 UTC): the same day for daytime entries, the next day for evening entries, "
           "which are held overnight. " if evening else
           "<b>same day at 17:30 IST</b> (12:00 UTC). Nothing is held overnight. ") +
        f"<b>One trade per coin at a time</b>: "
        f"an entry is skipped while that coin's earlier trade is still open.",
        (f"<b>Trend side only</b>: price vs its {st.get('trend_hours', 24)}-hour average. Above it a <b>put credit "
         f"spread</b> is sold below the price; below it a <b>call credit spread</b> above the price."),
        f"Expected move = the at-the-money straddle price (what the option market expects). Short strike "
        f"<b>{st['k']}x</b> that move from the price; protective long strike <b>{st['w']}x</b> further out, so the "
        f"maximum loss of every trade is fixed when it opens.",
        f"Take profit when <b>{round(float(st['tp']) * 100)}%</b> of the credit is kept (checked every 5 minutes "
        f"in the backtest, every 15 seconds live); otherwise the options settle at expiry. No stop-loss.",
        f"Size: lots so that one trade's maximum loss = <b>{st['risk_pct']}%</b> of the strategy capital (per coin), "
        f"compounding. Strategy capital = <b>{st.get('capital_pct', 50)}%</b> of the account. Lots are not capped in "
        f"the backtest; live trades are capped by Max lots and the risk config's max option contracts.",
    ]
    for i, r in enumerate(rules, 1):
        story.append(Paragraph(f"{i}. {r}", P))
        story.append(Spacer(1, 3))

    # worked examples from this backtest
    wins = [x for x in trades if x["reason"] == "TAKE_PROFIT" and x.get("leg_prices") and x.get("kind") != "long"]
    worst = min((x for x in trades if x.get("leg_prices") and x.get("kind") != "long"), key=lambda x: x["pnl_usd"], default=None)
    for title, ex in (("Example from this backtest - a typical winning trade", wins[len(wins) // 2] if wins else None),
                      ("Example from this backtest - the worst trade", worst)):
        if ex is None or (title.endswith("worst trade") and ex["pnl_usd"] >= 0):
            continue
        story += [Paragraph(title, H2), _example_table(ex, P)]

    # breakdowns
    story.append(Paragraph("By month", H2))
    rows = [["Month", "Trades", "Win rate", "Fees paid", "P&L (after fees)", "Return", "Balance at end"]]
    for m in months:
        rows.append([m["month"], m["trades"], _pct(m["win_rate"]), _money(-(m.get("fees") or 0), True),
                     _money(m["pnl"], True), _pct(m["return_pct"], 2, True), _money(m.get("balance_end"))])
    story.append(_style_table(Table(rows, colWidths=[22 * mm, 17 * mm, 20 * mm, 24 * mm, 32 * mm, 22 * mm, 30 * mm], hAlign="LEFT")))

    by_u = report.get("by_underlying") or {}
    rows = [["Coin", "Trades", "Win rate", "Profit factor", "Take profits", "P&L"]]
    for u, x in by_u.items():
        rows.append([u, x["trades"], _pct(x["win_rate"]), x["profit_factor"] or "-", x["take_profit"], _money(x["pnl"], True)])
    story += [Paragraph("By coin", H2),
              _style_table(Table(rows, colWidths=[22 * mm, 22 * mm, 24 * mm, 28 * mm, 26 * mm, 34 * mm], hAlign="LEFT"))]

    agg = defaultdict(lambda: {"n": 0, "w": 0, "pnl": 0.0, "g": 0.0, "l": 0.0})
    for tr in trades:
        a = agg[tr.get("entry_hour")]
        a["n"] += 1
        a["w"] += tr["r"] > 0
        a["pnl"] += tr["pnl_usd"]
        a["g" if tr["r"] > 0 else "l"] += abs(tr["r"])
    rows = [["Entry (IST)", "Trades", "Win rate", "Profit factor", "P&L"]]
    for h in sorted(agg, key=lambda x: -1 if x is None else x):
        a = agg[h]
        rows.append([_ist_hour(h) if h is not None else "-", a["n"], _pct(100 * a["w"] / a["n"]),
                     f"{a['g'] / a['l']:.2f}" if a["l"] else "-", _money(a["pnl"], True)])
    story += [Paragraph("By entry time", H2),
              _style_table(Table(rows, colWidths=[26 * mm, 22 * mm, 24 * mm, 28 * mm, 34 * mm], hAlign="LEFT")),
              Paragraph(f"{s['skipped_days']} planned entries were skipped (earlier trade still open, strike not "
                        f"listed, or no credit after the spread).", SMALL)]

    # costs and risks
    story += [Paragraph("Costs, data and risks", H2)]
    notes = [
        "<b>Prices</b>: Delta Exchange 5-minute MARK candles of every expired option contract; the perpetual's price "
        "at 12:00 UTC for settlement.",
        "<b>Costs</b>: every leg sold at the mark minus half the bid/ask spread and bought at the mark plus half "
        "(spreads measured on Delta's live same-day quotes: about $0.25-1.50 per BTC option, $0.05-0.50 per ETH "
        "option); Delta's option fee (0.01% of the underlying, capped at 3.5% of the premium) on every leg, in and out.",
        "<b>Tuned on this year</b>: the entry times, strike distances and risk size were chosen on Dec 2025 - Dec 2026 "
        "data (checked on Dec-Jul and Aug-Dec separately), so live results will very likely be lower than this report.",
        "<b>Tail risk</b>: most trades win small; one loss costs several wins. "
        + ("With these (default) settings, shuffling the order of the trading days 2,000 times gave a median max "
           "drawdown of about 16% and about a 1% chance of exceeding 30%." if _is_default(st) else
           "The drawdown above is the one this exact sequence of days produced; another order of the same days "
           "can produce a deeper one."),
        "<b>Live differences</b>: fills can be worse than the modelled spread on fast days; lots are capped live "
        "(max option contracts), which lowers both profit and risk versus this report.",
        "Past results do not guarantee future returns. This report is a simulation, not trading advice.",
    ]
    for n in notes:
        story += [Paragraph("- " + n, P), Spacer(1, 2)]

    # trade log
    story += [PageBreak(), Paragraph(f"Trade log ({len(trades)} trades)", H2)]
    story.append(Paragraph("Prices are per 1 coin (BTC / ETH), as Delta quotes them; amounts in USD are for the lots "
                           "traded. SELL = option sold (premium received), BUY = protective option bought. At the exit "
                           "the sold option is bought back and the protective one sold; held to 17:30 IST they settle at "
                           "their value at expiry. P&amp;L is after fees and the bid/ask spread.", SMALL))
    rows = [["Day", "Entry", "Exit", "Coin", "SELL strike:\nsold -> bought back", "BUY strike:\nbought -> sold",
             "Lots", "P&L before\nfees", "Fees", "P&L after\nfees", "Balance"]]
    for tr in trades:
        entry_t = datetime.fromisoformat(tr["entry_time"]).astimezone(IST).strftime("%H:%M")
        exit_t = datetime.fromisoformat(tr["exit_time"]).astimezone(IST).strftime("%H:%M")
        tag = {"TAKE_PROFIT": "TP", "STOP_LOSS": "SL", "DEFAULT_STOP": "SL", "EXPIRY": "exp", "DAILY_STOP": "DS",
               "PROFIT_LOCK": "PL"}.get(tr["reason"], "")
        fl = tr.get("fills") or []
        short = next((f for f in fl if f["action"] == "sell"), None)
        long_ = next((f for f in fl if f["action"] == "buy"), None)
        def fmt(f, kind):
            if not f:
                return "-"
            cp = "C" if "call" in f["leg"] else "P"
            return f"{f['strike']:g}{cp}: {f['entry']:.2f} -> {f['exit']:.2f}"
        if tr.get("kind") == "long":
            sell_txt = "-"
            buy_txt = f"{tr['strike']:g}{tr['opt']}: {tr['entry_price']:.2f} -> {tr['exit_price']:.2f}"
        else:
            sell_txt, buy_txt = fmt(short, "sell"), fmt(long_, "buy")
        fees = tr.get("fees_usd") or 0
        rows.append([tr["day"], entry_t, f"{exit_t} {tag}", tr["underlying"], sell_txt, buy_txt, tr["lots"],
                     _money(tr["pnl_usd"] + fees, True), _money(-fees, True), _money(tr["pnl_usd"], True),
                     _money(tr.get("balance_after"))])
    log = Table(rows, repeatRows=1, colWidths=[15 * mm, 9 * mm, 14 * mm, 9 * mm, 33 * mm, 30 * mm, 9 * mm,
                                               16 * mm, 13 * mm, 16 * mm, 17 * mm])
    _style_table(log, font=6.0)
    neg = [i for i, tr in enumerate(trades, 1) if tr["pnl_usd"] < 0]
    log.setStyle(TableStyle([("TEXTCOLOR", (9, i), (9, i), colors.HexColor(LOSS)) for i in neg]))
    story.append(log)

    def footer(canvas, doc):
        canvas.saveState()
        canvas.setFont("Helvetica", 7)
        canvas.setFillColor(colors.HexColor(MUTED))
        canvas.drawString(15 * mm, 10 * mm, "Daily Premium backtest - simulation on historical Delta Exchange data")
        canvas.drawRightString(195 * mm, 10 * mm, f"Page {doc.page}")
        canvas.restoreState()

    doc = SimpleDocTemplate(path, pagesize=A4, leftMargin=15 * mm, rightMargin=15 * mm, topMargin=14 * mm,
                            bottomMargin=16 * mm, title="Daily Premium - Backtest Report")
    doc.build(story, onFirstPage=footer, onLaterPages=footer)
    for p in (eq_png, mo_png):
        try:
            os.remove(p)
        except OSError:
            pass
    return path
