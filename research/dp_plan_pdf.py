"""Daily Premium strategy plan (PDF) with worked examples - for the user.
Numbers in the examples come straight from daily_premium_bt (real Delta data).
Usage: python research/dp_plan_pdf.py <out.pdf>"""
import os
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

import daily_premium_bt as bt

IST = timezone(timedelta(hours=5, minutes=30))
TEXT, MUTED, LOSS, GAIN = "#191919", "#666666", "#dc3c3d", "#006c10"
HEAD_BG, LINE = colors.HexColor("#f2f4f7"), colors.HexColor("#d9dde3")
CAPITAL = 1000.0  # example strategy capital


def ist(h):
    m = (h * 60 + 330) % 1440
    return f"{m // 60:02d}:{m % 60:02d}"


def tbl(rows, widths, font=8.5, header=True):
    t = Table(rows, colWidths=[w * mm for w in widths], hAlign="LEFT")
    st = [("FONT", (0, 0), (-1, -1), "Helvetica", font), ("TEXTCOLOR", (0, 0), (-1, -1), colors.HexColor(TEXT)),
          ("LINEBELOW", (0, 0), (-1, -1), 0.25, LINE), ("VALIGN", (0, 0), (-1, -1), "TOP"),
          ("TOPPADDING", (0, 0), (-1, -1), 3), ("BOTTOMPADDING", (0, 0), (-1, -1), 3)]
    if header:
        st += [("FONT", (0, 0), (-1, 0), "Helvetica-Bold", font), ("BACKGROUND", (0, 0), (-1, 0), HEAD_BG),
               ("TEXTCOLOR", (0, 0), (-1, 0), colors.HexColor(MUTED))]
    t.setStyle(TableStyle(st))
    return t


def example(u, day, hour):
    r = bt.simulate_day(u, datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=timezone.utc),
                        {**bt.DEFAULTS, "entry_hour_utc": hour})
    cv = bt.CONTRACT_VALUE[u]
    risk_usd = CAPITAL * bt.DEFAULTS["risk_pct"] / 100
    lots = int(risk_usd // (r["max_loss"] * cv))
    r.update(cv=cv, lots=lots, risk_usd=risk_usd)
    return r


def money(v):
    return ("+" if v >= 0 else "-") + f"${abs(v):,.2f}"


def example_rows(r):
    side = "put" if r["sides"] == "P" else "call"
    short = r["short_put"] if side == "put" else r["short_call"]
    long_ = r["long_put"] if side == "put" else r["long_call"]
    ps, pl = r["leg_prices"][f"{side[0].upper()}{short:g}"], r["leg_prices"][f"{side[0].upper()}{long_:g}"]
    hs_s, hs_l = bt.half_spread(r["underlying"], ps), bt.half_spread(r["underlying"], pl)
    cv, lots = r["cv"], r["lots"]
    usd = lambda per_coin: per_coin * cv * lots
    dist = abs(short - r["spot"])
    exit_t = datetime.fromisoformat(r["exit_time"]).astimezone(IST).strftime("%H:%M IST")
    outcome = (f"Take profit at {exit_t}: bought back for {r['exit_cost']:.2f} (incl. fees), at or below "
               f"30% of the {r['credit']:.2f} credit" if r["reason"] == "TAKE_PROFIT" else
               f"Held to expiry. Settle {r['settle']:,.1f} is "
               + ("beyond the long strike - full width lost" if r["exit_cost"] >= r["width"] - 1e-6 else
                  f"between the strikes - lost {r['exit_cost']:.2f} of the {r['width']:g} width"))
    return [
        ["Step", "What happens", "Numbers"],
        ["1. Price", f"{r['underlying']} perpetual at entry", f"{r['spot']:,.1f}"],
        ["2. Trend", f"24-hour average {r['trend_avg']:,.1f}; price is {'above' if side == 'put' else 'below'} it",
         f"sell a {side.upper()} credit spread"],
        ["3. Expected move", "at-the-money straddle / 0.8", f"+/- {r['expected_move']:,.1f}"],
        ["4. Short strike", f"first listed strike {'below' if side == 'put' else 'above'} price -/+ 1.0 x move",
         f"{short:g} ({dist:,.0f} away)"],
        ["5. Long strike", "first listed strike 1.0 x move further out (protection)", f"{long_:g} (width {r['width']:g})"],
        ["6. Prices", "sell short at bid, buy long at ask (mark -/+ half spread)",
         f"{ps - hs_s:.2f} - {pl + hs_l:.2f} = credit {r['credit']:.2f}"],
        ["7. Max loss", "width - credit + fees, per 1 coin", f"{r['max_loss']:.2f}  ({r['max_loss'] * cv:.3f} USD per lot)"],
        ["8. Lots", f"strategy capital ${CAPITAL:,.0f} x {bt.DEFAULTS['risk_pct']}% = ${r['risk_usd']:.0f} max loss",
         f"{lots} lots  (credit ${usd(r['credit']):.2f}, max loss ${usd(r['max_loss']):.2f})"],
        ["9. Take profit", "buy back when cost <= 30% of the credit (70% kept)", f"at {0.3 * r['credit']:.2f} or less"],
        ["10. Result", outcome, f"P&amp;L {r['pnl']:+.2f} per coin = {money(usd(r['pnl']))}  ({100 * usd(r['pnl']) / CAPITAL:+.2f}% of capital)"],
    ]


def main(out):
    ss = getSampleStyleSheet()
    H1 = ParagraphStyle("h1", parent=ss["Title"], fontSize=19, leading=23, textColor=colors.HexColor(TEXT))
    H2 = ParagraphStyle("h2", parent=ss["Heading2"], fontSize=12.5, spaceBefore=10, spaceAfter=5, keepWithNext=1,
                        textColor=colors.HexColor(TEXT))
    P = ParagraphStyle("p", parent=ss["BodyText"], fontSize=9.2, leading=13, textColor=colors.HexColor(TEXT))
    SUB = ParagraphStyle("sub", parent=P, alignment=TA_CENTER, textColor=colors.HexColor(MUTED))
    SMALL = ParagraphStyle("sm", parent=P, fontSize=8, leading=10.5, textColor=colors.HexColor(MUTED))
    cell = ParagraphStyle("c", parent=P, fontSize=8.3, leading=10.5)
    wrap = lambda rows: [[Paragraph(str(c), cell) for c in r] for r in rows]

    d = bt.DEFAULTS
    hours = d["entry_hours_utc"]
    rep = bt.run_backtest("2025-12-02", "2026-12-15", {}, CAPITAL)
    s = rep["summary"]

    story = [Paragraph("Daily Premium - Strategy Plan", H1),
             Paragraph(f"Intraday option income on BTC and ETH &nbsp;|&nbsp; {datetime.now(IST).strftime('%d %b %Y')}", SUB),
             Spacer(1, 10),
             Paragraph("What it does", H2),
             Paragraph("Five times every morning the strategy <b>sells a small option credit spread</b> on BTC and on ETH "
                       "that <b>expires the same day at 17:30 IST</b>. It collects a premium up front and keeps it if the "
                       "price stays on the safe side of the sold strike until expiry - which, on the side away from the "
                       "trend, happened in about 97% of the backtested trades. A protective option bought at the same time "
                       "fixes the most a trade can lose before it opens. Everything is placed and closed automatically.", P),
             Paragraph("Daily timeline (IST)", H2),
             tbl(wrap([["Time", "What the system does"]] +
                      [[ist(h), "Entry: for BTC and ETH, read the price, trend and option chain; place the credit spread "
                                "(protective long first, then the short). Skipped for a coin whose earlier trade is still open."]
                       for h in hours] +
                      [["all day", "Every 15 seconds: if buying a trade back costs 30% of its credit or less, close it "
                                   "(70% of the premium kept)."],
                       ["17:30", "Expiry: open trades settle automatically at the 17:30 price. No position is ever held overnight."]]),
                 [22, 158]),
             Paragraph("The rules", H2)]
    rules = [
        "<b>Which side</b>: compare the price with its 24-hour average. Above it (up-trend) sell a <b>put spread</b> "
        "below the price; below it (down-trend) sell a <b>call spread</b> above the price. The market has to reverse "
        "against its own trend to hurt the trade.",
        "<b>How far</b>: the option market's expected move for the rest of the day = at-the-money straddle price / 0.8. "
        f"Short strike <b>{d['k']}x</b> that move away from the price; protective long strike <b>{d['w']}x</b> further out.",
        f"<b>Exit</b>: take profit when <b>{round(d['tp'] * 100)}%</b> of the premium is kept, otherwise settle at "
        "17:30. <b>No stop-loss</b> - the protective option is the stop (see the stop-loss study below).",
        f"<b>Size</b>: lots so one trade's maximum loss = <b>{d['risk_pct']}%</b> of the strategy capital "
        f"(<b>{d['capital_pct']}%</b> of the account). Profits compound: the size grows with the capital.",
        "<b>Safety</b>: one trade per coin at a time; the daily loss breaker and max option contracts (Risk management) "
        "apply; the kill switch closes everything; Paper or Live is the strategy's own switch.",
    ]
    for i, r in enumerate(rules, 1):
        story += [Paragraph(f"{i}. {r}", P), Spacer(1, 2)]

    # examples
    story += [PageBreak(), Paragraph("Worked example 1 - a normal winning trade", H2),
              Paragraph(f"Strategy capital ${CAPITAL:,.0f} (for example, 20% of a $5,000 account). Real Delta prices.", SMALL)]
    ex1 = example("BTC", "2026-11-10", 2)
    story += [Paragraph(f"BTC, {ex1['day']}, entry {ist(2)} IST", P), tbl(wrap(example_rows(ex1)), [24, 82, 74], font=8)]
    ex2 = example("ETH", "2026-11-10", 2)
    story += [Paragraph("Worked example 2 - the same morning on ETH (down-trend, call spread)", H2),
              Paragraph(f"ETH, {ex2['day']}, entry {ist(2)} IST", P), tbl(wrap(example_rows(ex2)), [24, 82, 74], font=8)]
    ex3 = example("BTC", "2025-12-14", 2)
    story += [PageBreak(), Paragraph("Worked example 3 - a losing trade (what the risk looks like)", H2),
              Paragraph(f"BTC, {ex3['day']}, entry {ist(2)} IST. BTC fell about 1,000 in the afternoon and settled below the short strike.", P),
              tbl(wrap(example_rows(ex3)), [24, 82, 74], font=8),
              Spacer(1, 4),
              Paragraph(f"One loss like this ({100 * ex3['pnl'] * ex3['cv'] * ex3['lots'] / CAPITAL:+.1f}% of capital) "
                        f"costs about as much as {abs(ex3['pnl'] / ex1['pnl']):.0f} winning trades like example 1. The strategy "
                        "is profitable because such losses were rare (about 3 in 100 trades) - this is the risk to accept.", P)]

    # stop-loss study
    story += [Paragraph("Why the stop-loss is not made smaller", H2),
              Paragraph("Tested on the same year, 5 entries a day, each variant at the largest risk that kept the "
                        "year's drawdown at or below 30%:", P),
              tbl(wrap([["Variant", "Year", "Win rate", "Profit factor"],
                        ["Current: protection 1.0x move, no stop", "+1,124%", "96.9%", "2.03"],
                        ["Narrower protection 0.75x", "+468%", "96.6%", "1.72"],
                        ["Narrower protection 0.5x", "+227%", "96.0%", "1.52"],
                        ["Stop-loss at 4x the credit", "-1%", "82.3%", "1.01"],
                        ["Stop-loss at 3x the credit", "-12%", "75.6%", "0.94"],
                        ["Stop-loss at 1.5-2x the credit", "-24% / -25%", "39-59%", "0.58-0.76"],
                        ["Stop-loss + size on the stop", "no risk level keeps drawdown <= 30%", "", ""]]),
                  [70, 50, 25, 30]),
              Paragraph("Same-day option prices jump for minutes and then fall back toward zero; a stop sells at those "
                        "jumps and turns winners into losers. A narrower protection costs relatively more, so less premium "
                        "is kept. Both lower profit, so the current design stays. (The +1,124% row uses 15.5% risk, which "
                        "in shuffled tests exceeds 30% drawdown 70% of the time - the plan uses 11%.)", SMALL)]

    # backtest
    story += [Paragraph("Backtest with these settings (Dec 2025 - Dec 2026)", H2),
              tbl(wrap([["Trades", "Win rate", "Profit factor", "Year", "Avg month", "Max drawdown", "Worst month"],
                        [s["trades"], f"{s['win_rate']}%", s["profit_factor"], f"{s['total_return_pct']:+.0f}%",
                         f"{s['avg_month_pct']:+.1f}%", f"{s['max_drawdown_pct']:.1f}%", f"{s['worst_month_pct']:+.1f}%"]]),
                  [22, 22, 26, 22, 26, 30, 28]),
              Paragraph("Settings tuned on this same year, so expect live results below this. Shuffling the days 2,000 "
                        "times: median drawdown about 24%, 17.5% chance of more than 30%.", SMALL)]

    # rollout plan
    story += [PageBreak(), Paragraph("The plan from here", H2)]
    plan = [
        ["Phase", "What", "Move on when"],
        ["1. Paper (2-4 weeks)", "Switch Daily premium on in Paper mode. All entries, take profits and settlements run "
                                 "automatically on live prices; compare with the backtest weekly (Trades table, Decision log).",
         "At least 60 trades, win rate >= 90%, profit factor >= 1.3, no failed or half-open trades."],
        ["2. Live, small", "Switch Live (phrase SELL OPTIONS). Max loss per trade 5% instead of 11%; raise Risk management "
                           "-> max option contracts so the planned lots fit.",
         "2-4 weeks matching paper within a few percent; fills close to the quotes shown in the preview."],
        ["3. Live, full size", "Max loss per trade 11% (the tested setting).",
         "Keep reviewing monthly; re-run the backtest on new data each month."],
        ["Stop rules", "Pause (switch off) if the live drawdown reaches 20%, if 3 trades hit max loss within a week, or "
                       "if fills are repeatedly worse than the preview. Kill switch closes everything at once.", ""],
    ]
    story.append(tbl(wrap(plan), [32, 88, 60]))
    story += [Spacer(1, 6),
              Paragraph("Not trading advice. Option selling can lose the full width of a spread on a single day; "
                        "past results do not guarantee future returns.", SMALL)]

    def footer(c, doc):
        c.saveState()
        c.setFont("Helvetica", 7)
        c.setFillColor(colors.HexColor(MUTED))
        c.drawString(15 * mm, 10 * mm, "Daily Premium - strategy plan")
        c.drawRightString(195 * mm, 10 * mm, f"Page {doc.page}")
        c.restoreState()

    SimpleDocTemplate(out, pagesize=A4, leftMargin=15 * mm, rightMargin=15 * mm, topMargin=14 * mm, bottomMargin=16 * mm,
                      title="Daily Premium - Strategy Plan").build(story, onFirstPage=footer, onLaterPages=footer)
    print(out)


if __name__ == "__main__":
    main(sys.argv[1])
