"""
Closed option trades report (PDF) for the frontend's Overview -> Closed option trades page.

The page sends the trades it shows (its filters and sort applied: Daily premium, Iron condor, Iron butterfly,
Gold condor, Twin spreads, Ladder spreads, Price Action patterns, Ask AI and single option positions, P&L after fees) and this builds the
report from them, so the PDF always matches the screen: the selection, a summary (trades, win rate, P&L, fees, profit factor, best /
worst trade, worst drop), P&L over time, by strategy, by month and every trade in the page's order. Built in
memory (nothing written to disk) with matplotlib's object API, not pyplot, as requests run in parallel threads.
"""
import io
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from xml.sax.saxutils import escape

import matplotlib
matplotlib.use("Agg")
import matplotlib.dates as mdates
from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.figure import Figure
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.lib.utils import simpleSplit
from reportlab.platypus import Image, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

IST = timezone(timedelta(hours=5, minutes=30))

# Same palette as the other reports (daily_premium_pdf): blue = gain, red = loss; text / grid neutral.
GAIN, LOSS, TEXT, MUTED, GRID = "#257de0", "#dc3c3d", "#191919", "#666666", "#e7e7e7"
HEAD_BG = colors.HexColor("#f2f4f7")
LINE = colors.HexColor("#d9dde3")
PAGE = landscape(A4)
CHUNK = 50   # trades per table in the trade list
MARGIN = 12 * mm

# The standard PDF fonts only carry Windows-1252: swap the symbols the page's text uses, drop what is left.
_SWAP = {"→": "->", "←": "<-", "≈": "~", "≥": ">=", "≤": "<=", "−": "-", "✓": "v", "✔": "v", "✗": "x", "▸": ">"}


def _safe(s):
    s = "".join(_SWAP.get(c, c) for c in str(s or ""))
    return s.encode("cp1252", errors="ignore").decode("cp1252")


def _p(s, style):
    return Paragraph(escape(_safe(s)), style)


def _lines(s, width, size=7.4, most=None):
    """Plain text wrapped to width (points) as one string of lines, for a table cell: far quicker than a Paragraph
    in a table of thousands of rows (measured once, not again on every split and draw). most: cut to that many
    characters first."""
    s = _safe(s)
    if most and len(s) > most:
        s = s[:most - 1].rstrip() + "\u2026"
    return "\n".join(simpleSplit(s, "Helvetica", size, width)) or "-"


def parse_time(v):
    """An ISO time from the server (naive = UTC) as an aware datetime."""
    d = datetime.fromisoformat(str(v).strip().replace(" ", "T").replace("Z", "+00:00"))
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _ist(d, fmt="%d %b %Y %H:%M"):
    return d.astimezone(IST).strftime(fmt) if d else "-"


def _money(v, signed=False):
    if v is None:
        return "-"
    sign = ("+" if v > 0 else "-" if v < 0 else "") if signed else ("-" if v < 0 else "")
    return f"{sign}${abs(v):,.2f}"


def _held(a, b):
    if not a or not b or b < a:
        return "-"
    m = round((b - a).total_seconds() / 60)
    if m < 60:
        return f"{m}m"
    if m < 48 * 60:
        return f"{m // 60}h {m % 60}m"
    return f"{m // 1440}d {(m % 1440) // 60}h"


def summarize(trades):
    """Totals of the trades (each {pnl, fees, closed (datetime)}): P&L after fees, fees as a cost (>= 0)."""
    n = len(trades)
    pnls = [t["pnl"] for t in trades]
    won = sum(p for p in pnls if p > 0)
    lost = -sum(p for p in pnls if p <= 0)
    wins = sum(1 for p in pnls if p > 0)
    eq = peak = dd = 0.0
    for t in sorted(trades, key=lambda t: t["closed"]):
        eq += t["pnl"]
        peak = max(peak, eq)
        dd = min(dd, eq - peak)
    return {
        "trades": n, "wins": wins, "losses": n - wins,
        "win_rate": 100.0 * wins / n if n else None,
        "pnl": sum(pnls), "fees": sum(t["fees"] for t in trades),
        "avg": sum(pnls) / n if n else None,
        "avg_win": won / wins if wins else None,
        "avg_loss": -lost / (n - wins) if n - wins else None,
        "best": max(pnls) if n else None, "worst": min(pnls) if n else None,
        "profit_factor": won / lost if lost else None,
        "worst_drop": dd,
    }


def _groups(trades, key):
    out = OrderedDict()
    for t in trades:
        out.setdefault(key(t), []).append(t)
    return out


def _equity_png(trades):
    pts = sorted(trades, key=lambda t: t["closed"])
    xs, ys, eq = [], [], 0.0
    for t in pts:
        eq += t["pnl"]
        xs.append(t["closed"].astimezone(IST).replace(tzinfo=None))
        ys.append(eq)
    if len(xs) == 1:   # one point draws nothing: start the line at zero just before it
        xs.insert(0, xs[0] - timedelta(hours=1))
        ys.insert(0, 0.0)
    fig = Figure(figsize=(10.4, 2.7), dpi=160)
    FigureCanvasAgg(fig)
    ax = fig.add_subplot(111)
    color = GAIN if ys[-1] >= 0 else LOSS
    ax.plot(xs, ys, color=color, linewidth=1.6)
    ax.fill_between(xs, ys, 0, color=color, alpha=0.08, linewidth=0)
    ax.axhline(0, color=MUTED, linewidth=0.6)
    ax.set_ylabel("P&L after fees (USD)", color=MUTED, fontsize=8)
    for s in ("top", "right"):
        ax.spines[s].set_visible(False)
    for s in ("left", "bottom"):
        ax.spines[s].set_color(GRID)
    ax.grid(axis="y", color=GRID, linewidth=0.6)
    ax.set_axisbelow(True)
    ax.tick_params(colors=MUTED, labelsize=7.5)
    loc = mdates.AutoDateLocator(maxticks=8)
    ax.xaxis.set_major_locator(loc)
    ax.xaxis.set_major_formatter(mdates.ConciseDateFormatter(loc))
    ax.annotate(_money(ys[-1], True), (xs[-1], ys[-1]), textcoords="offset points", xytext=(-4, 6), ha="right",
                fontsize=8, color=TEXT)
    fig.tight_layout()
    buf = io.BytesIO()
    fig.savefig(buf, format="png")
    buf.seek(0)
    return buf


def _style(t, font=8, zebra=False, right_from=None):
    st = [("FONT", (0, 0), (-1, -1), "Helvetica", font),
          ("TEXTCOLOR", (0, 0), (-1, -1), colors.HexColor(TEXT)),
          ("LINEBELOW", (0, 0), (-1, -1), 0.25, LINE),
          ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
          ("TOPPADDING", (0, 0), (-1, -1), 3), ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
          ("FONT", (0, 0), (-1, 0), "Helvetica-Bold", font), ("BACKGROUND", (0, 0), (-1, 0), HEAD_BG),
          ("TEXTCOLOR", (0, 0), (-1, 0), colors.HexColor(MUTED))]
    if right_from is not None:
        st.append(("ALIGN", (right_from, 0), (-1, -1), "RIGHT"))
    if zebra:
        st.append(("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#fafbfc")]))
    t.setStyle(TableStyle(st))
    return t


def _pnl_colors(t, rows, col, first=1):
    """Colour column col of rows first.. by the sign of the values in rows (blue gain, red loss)."""
    st = []
    for i, v in enumerate(rows):
        if v:
            st.append(("TEXTCOLOR", (col, first + i), (col, first + i), colors.HexColor(GAIN if v > 0 else LOSS)))
    if st:
        t.setStyle(TableStyle(st))


def _breakdown(groups, label, width):
    head = [label, "Trades", "Win rate", "Fees", "P&L after fees"]
    body, vals = [], []
    for k, ts in groups.items():
        s = summarize(ts)
        body.append([_safe(k), str(s["trades"]), f"{s['win_rate']:.1f}%", _money(-s["fees"], True), _money(s["pnl"], True)])
        vals.append(s["pnl"])
    w = [width - 4 * 28 * mm] + [28 * mm] * 4
    t = _style(Table([head] + body, colWidths=w, repeatRows=1, hAlign="LEFT"), right_from=1, zebra=True)
    _pnl_colors(t, vals, 4)
    return t


def build_pdf(trades, title="Closed option trades", filters="", sort=""):
    """trades: dicts {closed_at, opened_at, strategy, trade, coin, side, mode, details, note, pnl, fees} in the order to
    list them. Returns the PDF's bytes."""
    rows = []
    for t in trades:
        rows.append({**t, "closed": parse_time(t["closed_at"]),
                     "opened": parse_time(t["opened_at"]) if t.get("opened_at") else None,
                     "pnl": float(t["pnl"]), "fees": abs(float(t.get("fees") or 0))})
    now = datetime.now(IST)

    ss = getSampleStyleSheet()
    H1 = ParagraphStyle("h1", parent=ss["Title"], fontSize=18, leading=22, spaceAfter=2, alignment=0,
                        textColor=colors.HexColor(TEXT))
    H2 = ParagraphStyle("h2", parent=ss["Heading2"], fontSize=12, spaceBefore=10, spaceAfter=5, keepWithNext=1,
                        textColor=colors.HexColor(TEXT))
    P = ParagraphStyle("p", parent=ss["BodyText"], fontSize=8.8, leading=12, textColor=colors.HexColor(TEXT))
    SUB = ParagraphStyle("sub", parent=P, textColor=colors.HexColor(MUTED))
    width = PAGE[0] - 2 * MARGIN

    story = [_p(title or "Closed option trades", H1),
             Paragraph(escape(f"Generated {now.strftime('%d %b %Y %H:%M')} IST · times in IST · P&L after fees"), SUB)]
    if filters:
        story.append(_p(f"Selection: {filters}", SUB))
    if sort:
        story.append(_p(f"Order: {sort}", SUB))
    story.append(Spacer(1, 8))

    if not rows:
        story.append(_p("No closed trades in this selection.", P))
    else:
        s = summarize(rows)
        first, last = min(r["closed"] for r in rows), max(r["closed"] for r in rows)
        kv = [("Closed trades", f"{s['trades']} ({s['wins']} won, {s['losses']} lost)"),
              ("Win rate", f"{s['win_rate']:.1f}%"),
              ("P&L after fees", _money(s["pnl"], True)),
              ("Fees", _money(-s["fees"], True)),
              ("P&L before fees", _money(s["pnl"] + s["fees"], True)),
              ("Average per trade", _money(s["avg"], True)),
              ("Average win / loss", f"{_money(s['avg_win'], True)} / {_money(s['avg_loss'], True)}"),
              ("Profit factor", f"{s['profit_factor']:.2f}" if s["profit_factor"] is not None else "-"),
              ("Best trade", _money(s["best"], True)),
              ("Worst trade", _money(s["worst"], True)),
              ("Worst drop", _money(s["worst_drop"], True)),
              ("Closed between", f"{_ist(first, '%d %b %Y')} and {_ist(last, '%d %b %Y')}")]
        cells = [[kv[i][0], kv[i][1], kv[i + 1][0], kv[i + 1][1], kv[i + 2][0], kv[i + 2][1]]
                 for i in range(0, len(kv), 3)]
        cw = width / 3
        t = Table(cells, colWidths=[cw * 0.42, cw * 0.58] * 3, hAlign="LEFT")
        st = [("FONT", (0, 0), (-1, -1), "Helvetica", 8.5), ("LINEBELOW", (0, 0), (-1, -1), 0.25, LINE),
              ("TOPPADDING", (0, 0), (-1, -1), 4), ("BOTTOMPADDING", (0, 0), (-1, -1), 4)]
        for c in (0, 2, 4):
            st += [("TEXTCOLOR", (c, 0), (c, -1), colors.HexColor(MUTED)), ("FONT", (c + 1, 0), (c + 1, -1), "Helvetica-Bold", 9)]
        money_cells = {"P&L after fees": s["pnl"], "Average per trade": s["avg"], "Best trade": s["best"],
                       "Worst trade": s["worst"], "P&L before fees": s["pnl"] + s["fees"]}
        for ri, row in enumerate(cells):
            for c in (0, 2, 4):
                v = money_cells.get(row[c])
                if v:
                    st.append(("TEXTCOLOR", (c + 1, ri), (c + 1, ri), colors.HexColor(GAIN if v > 0 else LOSS)))
        t.setStyle(TableStyle(st))
        story += [t, Spacer(1, 4)]

        story += [_p("P&L over time", H2), Image(_equity_png(rows), width=width, height=width * 2.7 / 10.4)]

        totals = {}
        for r in rows:
            totals[r["strategy"] or "-"] = totals.get(r["strategy"] or "-", 0.0) + r["pnl"]
        by_strategy = _groups(sorted(rows, key=lambda r: -totals[r["strategy"] or "-"]), lambda r: r["strategy"] or "-")
        by_month = _groups(sorted(rows, key=lambda r: r["closed"], reverse=True),
                           lambda r: r["closed"].astimezone(IST).strftime("%b %Y"))
        story += [_p("By strategy", H2), _breakdown(by_strategy, "Strategy", width)]
        story += [_p("By month (IST, newest first)", H2), _breakdown(by_month, "Month", width)]

        head = ["Closed (IST)", "Opened (IST)", "Held", "Strategy", "Trade", "Mode", "Side", "Fees", "P&L", "Details"]
        w = [27 * mm, 27 * mm, 15 * mm, 25 * mm, 42 * mm, 13 * mm, 11 * mm, 18 * mm, 21 * mm]
        w.append(width - sum(w))
        pad = 6   # the cells' left + right padding
        body, vals = [], []
        for r in rows:
            details = " · ".join(x for x in (r.get("details"), r.get("note") and f"Note: {r['note']}") if x)
            coin = r.get("coin")
            trade = " ".join(x for x in (r.get("trade"), f"({coin})" if coin and coin not in (r.get("trade") or "") else None) if x)
            body.append([_ist(r["closed"]), _ist(r["opened"]), _held(r["opened"], r["closed"]), _lines(r.get("strategy"), w[3] - pad),
                         _lines(trade, w[4] - pad), _safe((r.get("mode") or "-").capitalize()), _safe((r.get("side") or "-").upper()),
                         _money(-r["fees"], True), _money(r["pnl"], True), _lines(details, w[9] - pad, most=400)])
            vals.append(r["pnl"])
        story.append(_p(f"Trades ({len(rows)})", H2))
        # Tables of CHUNK rows, each with the header: reportlab re-splits one long table on every page (slow for
        # thousands of trades); short ones split cheaply and still flow from page to page.
        for i in range(0, len(body), CHUNK):
            t = Table([head] + body[i:i + CHUNK], colWidths=w, repeatRows=1, hAlign="LEFT")
            _style(t, font=7.4, zebra=True)
            t.setStyle(TableStyle([("ALIGN", (7, 0), (8, -1), "RIGHT"), ("VALIGN", (0, 1), (-1, -1), "TOP"),
                                   ("FONT", (8, 1), (8, -1), "Helvetica-Bold", 7.4), ("LEADING", (0, 1), (-1, -1), 9),
                                   ("TEXTCOLOR", (9, 1), (9, -1), colors.HexColor(MUTED))]))
            _pnl_colors(t, vals[i:i + CHUNK], 8)
            story.append(t)

    def footer(canvas, doc):
        canvas.saveState()
        canvas.setFont("Helvetica", 7)
        canvas.setFillColor(colors.HexColor(MUTED))
        canvas.drawString(MARGIN, 7 * mm, _safe(f"{title or 'Closed option trades'} · {now.strftime('%d %b %Y %H:%M')} IST"))
        canvas.drawRightString(PAGE[0] - MARGIN, 7 * mm, f"Page {doc.page}")
        canvas.restoreState()

    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=PAGE, leftMargin=MARGIN, rightMargin=MARGIN, topMargin=MARGIN,
                            bottomMargin=14 * mm, title=_safe(title or "Closed option trades"), author="Delta trading")
    doc.build(story, onFirstPage=footer, onLaterPages=footer)
    return buf.getvalue()
