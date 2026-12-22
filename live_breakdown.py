"""Summary / by month / by coin / by entry time for the live (paper or real)
trades of an options strategy - the same breakdowns its backtest report shows.

Only closed trades with a result count: open, skipped and failed trades have
no P&L yet. When the caller's Status chips name closed statuses, only those
count; chips that name none (e.g. just "Open") leave every closed status in.
"""
from collections import OrderedDict

from sqlalchemy import and_, func, select

import db


def _pf(gain, loss):
    return round(gain / -loss, 2) if loss < 0 else None


def _stats(rows):
    pnl = [r["pnl_usd"] for r in rows]
    wins = sum(1 for v in pnl if v > 0)
    gain = sum(v for v in pnl if v > 0)
    loss = sum(v for v in pnl if v < 0)
    return {
        "trades": len(rows),
        "wins": wins,
        "losses": sum(1 for v in pnl if v < 0),
        "win_rate": round(wins / len(rows) * 100, 2) if rows else None,
        "profit_factor": _pf(gain, loss),
        "fees": round(sum(r["fees_usd"] or 0 for r in rows), 2),
        "pnl": round(sum(pnl), 2),
    }


def _groups(rows, key):
    out = OrderedDict()
    for r in rows:
        out.setdefault(key(r), []).append(r)
    return out


def breakdown(table, conds, statuses, closed, minute=False):
    """`conds`: the chip filters minus status. `statuses`: the Status chips.
    `closed`: the statuses that mean closed with a result."""
    chosen = [s for s in statuses if s in closed] or list(closed)
    c = table.c
    cols = [c.id, c.underlying, c.trade_day, c.entry_hour, c.status, c.pnl_usd, c.fees_usd, c.opened_at, c.closed_at]
    if minute:
        cols.append(c.entry_minute)
    where = and_(*conds, c.status.in_(chosen), c.pnl_usd.isnot(None))
    with db.connect() as conn:
        rows = [dict(r) for r in conn.execute(select(*cols).where(where).order_by(func.coalesce(c.closed_at, c.opened_at), c.id)).mappings()]

    # Summary and equity curve, in the order the trades closed (a stop_hedge
    # trade, still holding part of its hedge, has no close time yet: its open time).
    s = _stats(rows)
    equity, peak, max_dd, points = 0.0, 0.0, 0.0, []
    for r in rows:
        equity += r["pnl_usd"]
        peak = max(peak, equity)
        max_dd = max(max_dd, peak - equity)
        at = r["closed_at"] or r["opened_at"]
        points.append({"time": at.isoformat() if at else None, "equity": round(equity, 2)})
    pnl = [r["pnl_usd"] for r in rows]
    summary = {
        **s,
        "total_pnl": s["pnl"],
        "pnl_before_fees": round(s["pnl"] + s["fees"], 2),
        "avg_trade": round(s["pnl"] / len(rows), 2) if rows else None,
        "best_trade": round(max(pnl), 2) if rows else None,
        "worst_trade": round(min(pnl), 2) if rows else None,
        "max_drawdown": round(max_dd, 2),
        "take_profit": sum(1 for r in rows if r["status"] == "take_profit"),
        "stop_loss": sum(1 for r in rows if r["status"] in ("stop_loss", "stop_hedge")),
        "expired": sum(1 for r in rows if r["status"] == "expired"),
        "first_day": min((r["trade_day"] for r in rows), default=None),
        "last_day": max((r["trade_day"] for r in rows), default=None),
        "statuses": chosen,
    }

    by_month, cum = [], 0.0
    for month, grp in sorted(_groups(rows, lambda r: (r["trade_day"] or "")[:7]).items()):
        g = _stats(grp)
        cum += g["pnl"]
        by_month.append({"id": month, "month": month, **g, "cum_pnl": round(cum, 2)})

    by_coin = []
    for coin, grp in sorted(_groups(rows, lambda r: r["underlying"]).items()):
        by_coin.append({"id": coin, "coin": coin, **_stats(grp),
                        "take_profit": sum(1 for r in grp if r["status"] == "take_profit"),
                        "stop_loss": sum(1 for r in grp if r["status"] in ("stop_loss", "stop_hedge"))})

    by_entry = []
    key = (lambda r: (r["entry_hour"], r.get("entry_minute") or 0))
    for (h, m), grp in sorted(_groups(rows, key).items(), key=lambda kv: ((kv[0][0] or 0) * 60 + 330 + kv[0][1]) % 1440):
        by_entry.append({"id": f"{h}:{m:02d}", "entry_hour": h, "entry_minute": m, **_stats(grp)})

    return {"summary": summary, "equity_curve": points, "by_month": by_month, "by_coin": by_coin, "by_entry": by_entry}
