"""
Daily Premium endpoints (daily_premium.py / daily_premium_bt.py)

  GET  /daily-premium/status                 settings, next entry, live stats
  PUT  /daily-premium/settings               change settings (body: fields + phrase for live)
  POST /daily-premium/settings/reset         back to the tested defaults (On/Off, Paper/Live kept)
  GET  /daily-premium/preview?underlying=BTC today's condor at live prices (no order)
  GET  /daily-premium/trades                 the strategy's trades (newest first)
  GET  /daily-premium/trades/page            the same, server-paged / sorted / filtered (MUI grid)
  POST /daily-premium/trades/{id}/close      buy the condor back now (body: confirm)
  POST /daily-premium/backtest               start a backtest job -> {job_id}
  GET  /daily-premium/backtest/{job_id}      progress, then the report
  GET  /daily-premium/backtest/{job_id}/pdf  that report as a PDF
"""
import threading
import traceback
import uuid
from datetime import date, datetime, timedelta, timezone
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import or_, select
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

import app_logger
import daily_premium as dp
import daily_premium_bt as bt
import daily_premium_overnight as ov
import daily_premium_pdf
import daily_premium_trend21 as t21
import delta_margin
import db
import risk_manager as rm
from db import dp_trades, option_positions
from listing import Col, GridParams, grid_params, period_start, query_table, time_range_bar

router = APIRouter(prefix="/daily-premium", tags=["daily premium"])
MAX_BACKTEST_DAYS = 800
_jobs = {}
_jobs_lock = threading.Lock()


class SettingsIn(BaseModel):
    enabled: Optional[bool] = None
    mode: Optional[str] = None
    underlyings: Optional[List[str]] = None
    entry_hour_utc: Optional[int] = None
    entry_hours_utc: Optional[List[int]] = None
    k: Optional[float] = None
    w: Optional[float] = None
    tp: Optional[float] = None
    strike_rule: Optional[str] = None
    short_premium: Optional[float] = None
    size_from_em_strikes: Optional[bool] = None
    risk_pct: Optional[float] = None
    capital_pct: Optional[float] = None
    capital_usd: Optional[float] = None   # the strategy's own capital; null or 0 = capital_pct of the account
    max_lots: Optional[int] = None
    em_source: Optional[str] = None
    max_credit_ratio: Optional[float] = None
    max_pre_move: Optional[float] = None
    min_iv_rv: Optional[float] = None
    max_iv_rv: Optional[float] = None
    pause_below_avg_days: Optional[int] = None
    skip_weekdays: Optional[List[int]] = None
    low_iv: Optional[float] = None
    low_iv_size: Optional[float] = None
    trend_hours: Optional[int] = None
    max_risk_usd: Optional[float] = None
    max_trades_per_day: Optional[int] = None
    default_sl_atr: Optional[float] = None   # default stop-loss: x ATR past the sold strike (0.5-5); null or 0 = off
    double_after_losses: Optional[bool] = None   # 2x after 3 losses (loss_double.py)
    phrase: Optional[str] = None


class PaperTradeIn(BaseModel):
    """DP Overnight / DP Trend 21:30 settings."""
    enabled: Optional[bool] = None
    risk_pct: Optional[float] = None
    max_loss_usd: Optional[float] = None   # null = no $ limit
    mode: Optional[str] = None             # paper / live (real Delta orders)
    phrase: Optional[str] = None           # "SELL OPTIONS": needed to switch it on in live mode
    double_after_losses: Optional[bool] = None   # 2x after 3 losses (loss_double)
    saturday_x: Optional[float] = None     # DP Trend 21:30: x the contracts on a Saturday expiry (1 = off)


class CloseIn(BaseModel):
    confirm: bool = False


class BacktestRulesIn(BaseModel):
    """The rules a backtest may change (the saved settings fill the rest). Also the Daily premium part
    of the combined backtest (combo_api)."""
    underlyings: Optional[List[str]] = None
    entry_hour_utc: Optional[int] = Field(None, ge=0, le=17)
    entry_hours_utc: Optional[List[int]] = None
    k: Optional[float] = Field(None, ge=0.25, le=3)
    w: Optional[float] = Field(None, ge=0.25, le=4)
    tp: Optional[float] = Field(None, ge=0, le=0.95)
    strike_rule: Optional[str] = Field(None, pattern="^(em|premium)$")
    short_premium: Optional[float] = Field(None, ge=0.03, le=0.5)
    size_from_em_strikes: Optional[bool] = None
    risk_pct: Optional[float] = Field(None, ge=0.5, le=50)
    em_source: Optional[str] = None
    max_credit_ratio: Optional[float] = None
    min_iv_rv: Optional[float] = Field(None, ge=0, le=3)
    max_iv_rv: Optional[float] = Field(None, ge=0, le=5)
    pause_below_avg_days: Optional[int] = Field(None, ge=0, le=30)
    skip_weekdays: Optional[List[int]] = None
    low_iv: Optional[float] = Field(None, ge=0, le=3)
    low_iv_size: Optional[float] = Field(None, ge=0, le=1)
    trend_hours: Optional[int] = Field(None, ge=2, le=66)
    max_risk_usd: Optional[float] = Field(None, gt=0)
    max_trades_per_day: Optional[int] = Field(None, ge=1, le=20)
    default_sl_atr: Optional[float] = Field(None, ge=0, le=5)   # null or 0 = no default stop-loss
    double_after_losses: Optional[bool] = None   # 2x after 3 losses (loss_double.py)


class BacktestIn(BacktestRulesIn):
    from_date: date
    to_date: date
    start_capital: Optional[float] = Field(None, gt=0)


@router.get("/status", summary="Daily Premium settings, next entry and results so far")
def get_status():
    return dp.status()


@router.put("/settings", summary="Change Daily Premium settings (switching live on needs the phrase)")
def put_settings(body: SettingsIn):
    data = body.model_dump(exclude_unset=True)
    phrase = data.pop("phrase", None)
    try:
        return dp.save_settings(data, phrase)
    except PermissionError as e:
        raise HTTPException(403, str(e))
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.post("/settings/reset", summary="All settings back to the tested defaults (On/Off and Paper/Live unchanged)")
def reset_settings():
    return dp.reset_to_defaults()


@router.get("/preview", summary="Today's trend-side credit spread at live prices (no order is placed)")
def preview(underlying: str = Query("BTC")):
    u = underlying.upper()
    if u not in bt.UNDERLYINGS:
        raise HTTPException(400, f"underlying must be one of {list(bt.UNDERLYINGS)}")
    try:
        return dp.plan(u)
    except Exception as e:
        raise HTTPException(502, f"Could not price today's spread: {e}")


@router.put("/overnight", summary="Overnight ETH call spread: on/off, paper or live, risk per trade (live needs "
                                  "phrase SELL OPTIONS)")
def put_overnight(body: PaperTradeIn):
    try:
        return ov.save_settings(body.model_dump(exclude_unset=True))
    except PermissionError as e:
        raise HTTPException(403, str(e))
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.get("/overnight/preview", summary="The next overnight ETH trade at live prices (nothing is placed)")
def overnight_preview():
    try:
        return ov.plan()
    except Exception as e:
        raise HTTPException(502, f"Could not price the overnight trade: {e}")


@router.put("/trend2130", summary="21:30 IST trend spreads on BTC and ETH: on/off, paper or live, risk per trade "
                                  "(live needs phrase SELL OPTIONS)")
def put_trend2130(body: PaperTradeIn):
    try:
        return t21.save_settings(body.model_dump(exclude_unset=True))
    except PermissionError as e:
        raise HTTPException(403, str(e))
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.get("/trend2130/preview", summary="The next 21:30 IST trend spread at live prices (nothing is placed)")
def trend2130_preview(underlying: str = Query("BTC")):
    try:
        return t21.plan(underlying.upper())
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        raise HTTPException(502, f"Could not price the 21:30 trade: {e}")


@router.get("/trades", summary="Daily Premium trades, newest first")
def get_trades(limit: int = Query(200, ge=1, le=2000)):
    return dp.trades(limit)


T = dp_trades
TRADE_COLUMNS = {
    "id": Col(T.c.id, "number"),
    "trade_day": Col(T.c.trade_day),
    "entry_hour": Col(T.c.entry_hour, "number"),
    "underlying": Col(T.c.underlying),
    "mode": Col(T.c.mode),
    "status": Col(T.c.status),
    "strategy": Col(T.c.strategy),
    "lots": Col(T.c.lots, "number"),
    "spot": Col(T.c.spot, "number"),
    "credit": Col(T.c.credit, "number"),
    "max_profit_usd": Col(T.c.max_profit_usd, "number"),
    "max_loss_usd": Col(T.c.max_loss_usd, "number"),
    "margin_usd": Col(T.c.margin_usd, "number"),
    "fees_usd": Col(T.c.fees_usd, "number"),
    "pnl_usd": Col(T.c.pnl_usd, "number"),
    "opened_at": Col(T.c.opened_at, "time"),
    "closed_at": Col(T.c.closed_at, "time"),
    "note": Col(T.c.note),
}


def _eq(expr):
    return lambda v: expr == v


def _page_row(r):
    d = dp._trade_view(r)
    legs = d.get("legs") or []
    d["side"] = ("put" if any("put" in l.get("leg", "") for l in legs) else "call") if legs else None
    short = next((l for l in legs if l.get("action") == "sell"), None)
    long_ = next((l for l in legs if l.get("action") == "buy"), None)
    d["short_leg"] = f"{short['strike']:g} @ {short['price']:g}" if short and short.get("price") is not None else (
        f"{short['strike']:g}" if short else None)
    d["long_leg"] = f"{long_['strike']:g} @ {long_['price']:g}" if long_ and long_.get("price") is not None else (
        f"{long_['strike']:g}" if long_ else None)
    d["pnl_before_fees"] = (d["pnl_usd"] + (d.get("fees_usd") or 0)) if d.get("pnl_usd") is not None else None
    return d


def _add_exits(items):
    """Each closed leg's exit price on the page's rows: the price it was bought back / sold at, or Delta's
    settlement value at expiry, per 1 coin - from the leg's option position, which the trade's P&L also comes
    from; a leg with no option position (trades that keep their fills on the legs) has its exit price written
    on the leg when it closes. Sets short_exit / long_exit, and short_leg / long_leg then read
    "strike @ entry \u2192 exit". A leg still open, or only partly closed, has none."""
    ids = {l["position_id"] for d in items for l in (d.get("legs") or []) if l.get("position_id")}
    px = {}
    if ids:
        with db.begin() as conn:
            px = {r.id: float(r.exit_price) for r in conn.execute(
                select(option_positions.c.id, option_positions.c.status, option_positions.c.exit_price)
                .where(option_positions.c.id.in_(ids))) if r.status != "open" and r.exit_price is not None}
    for d in items:
        legs = d.get("legs") or []
        for key, action in (("short", "sell"), ("long", "buy")):
            leg = next((l for l in legs if l.get("action") == action), None)
            x = None
            if leg and leg.get("position_id"):
                x = px.get(leg["position_id"])
            elif leg and leg.get("exit_price") is not None:
                x = float(leg["exit_price"])
            d[f"{key}_exit"] = x
            if x is not None and leg.get("price") is not None and d.get(f"{key}_leg"):
                d[f"{key}_leg"] = f"{d[f'{key}_leg']} \u2192 {round(x, 2):g}"
    return items


def _add_capital(items):
    """capital_usd (the strategy capital the trade was sized from) of same-day trades opened before it was
    stored with the trade (2026-12-23): the capital in the trade's DAILY_PREMIUM_OPENED log entry, whose plan
    carries it. The overnight and 21:30 trend trades logged none: theirs stays null. One query per page."""
    need = [d for d in items if d.get("capital_usd") is None and (d.get("lots") or 0) > 0
            and not d.get("strategy") and d.get("opened_at")]
    if not need:
        return items
    opened = [datetime.fromisoformat(d["opened_at"]) for d in need]
    D = db.decisions
    with db.begin() as conn:
        rows = conn.execute(select(D.c.details).where(
            D.c.action == "DAILY_PREMIUM_OPENED", D.c.ts >= min(opened) - timedelta(minutes=1),
            D.c.ts <= max(opened) + timedelta(days=1))).all()
    cap = {}
    for r in rows:
        d = r.details if isinstance(r.details, dict) else {}
        c = (d.get("plan") or {}).get("capital")
        if d.get("trade_id") is not None and c is not None:
            cap[d["trade_id"]] = float(c)
    for d in need:
        d["capital_usd"] = cap.get(d["id"])
    return items


def _csv(v):
    return [x.strip() for x in (v or "").split(",") if x.strip()]


CLOSED = ("take_profit", "stop_loss", "stop_hedge", "expired", "closed")   # closed with a result
# the Strategy chip: main = the same-day strategy (strategy null, the one the backtest models), and the
# overnight ETH trade and 21:30 IST trend spreads (paper or live) kept in the same table
STRATEGIES = {"main": None, "overnight": ov.STRATEGY, "trend2130": t21.STRATEGY}


def _chip_conds(coins, results, modes, entry_hours, period, strategies=None):
    """The Live trades chips (all but Status) as SQL conditions."""
    conds = []
    picked = _csv(strategies)
    if picked:
        if set(picked) - set(STRATEGIES):
            raise HTTPException(400, f"strategies must be among {list(STRATEGIES)}")
        named = [STRATEGIES[x] for x in picked if STRATEGIES[x]]
        parts = ([T.c.strategy.is_(None)] if "main" in picked else []) + ([T.c.strategy.in_(named)] if named else [])
        conds.append(or_(*parts))
    if _csv(coins):
        conds.append(T.c.underlying.in_(_csv(coins)))
    if _csv(modes):
        conds.append(T.c.mode.in_(_csv(modes)))
    if _csv(entry_hours):
        try:
            conds.append(T.c.entry_hour.in_([int(x) for x in _csv(entry_hours)]))
        except ValueError:
            raise HTTPException(400, "entry_hours must be whole UTC hours, e.g. 3,16")
    res = set(_csv(results))
    if res and res != {"win", "loss"}:
        conds.append(T.c.pnl_usd > 0 if "win" in res else T.c.pnl_usd < 0)
    if period:
        conds.append(T.c.opened_at >= period_start(period))   # midnight IST; 7d = today and the 6 days before
    return conds


@router.get("/trades/page", summary="Daily Premium trades: server-paged, sorted and filtered")
def trades_page(p: GridParams = Depends(grid_params),
                coins: Optional[str] = Query(None, description="comma list, e.g. BTC,ETH"),
                statuses: Optional[str] = Query(None, description="comma list, e.g. take_profit,expired"),
                results: Optional[str] = Query(None, description="win and/or loss"),
                modes: Optional[str] = Query(None, description="paper and/or live"),
                entry_hours: Optional[str] = Query(None, description="comma list of UTC entry hours"),
                period: Optional[str] = Query(None, description="today / 7d / 15d / 1m / 3m / 6m / 1y"),
                strategies: Optional[str] = Query(None, description="comma list: main (same day), overnight, "
                                                                   "trend2130; empty = all")):
    from sqlalchemy import and_
    conds = _chip_conds(coins, results, modes, entry_hours, period, strategies)
    if _csv(statuses):
        conds.append(T.c.status.in_(_csv(statuses)))
    base = and_(*conds) if conds else None
    bar = {
        "underlying": _eq(T.c.underlying), "mode": _eq(T.c.mode), "status": _eq(T.c.status),
        "entry_hour": lambda v: T.c.entry_hour == int(v),
        "result": lambda v: (T.c.pnl_usd > 0) if v == "win" else (T.c.pnl_usd < 0) if v == "loss" else None,
        **time_range_bar(T.c.opened_at),
    }
    out = query_table(T, p, TRADE_COLUMNS, search=("underlying", "status", "note", "trade_day"), bar=bar,
                      default_sort="id", base_where=base, row=_page_row,
                      sums=("pnl_usd", "fees_usd", "max_profit_usd", "max_loss_usd", "margin_usd"))
    _add_exits(out["items"])
    _add_capital(out["items"])
    delta_margin.fill_trades(T, out["items"])   # Capital used of trades opened before it was recorded
    return out


@router.get("/trades/breakdown", summary="Daily Premium live trades: summary, by month, by coin, by entry time")
def trades_breakdown(coins: Optional[str] = Query(None, description="comma list, e.g. BTC,ETH"),
                     statuses: Optional[str] = Query(None, description="Status chips; only closed statuses count"),
                     results: Optional[str] = Query(None, description="win and/or loss"),
                     modes: Optional[str] = Query(None, description="paper and/or live"),
                     entry_hours: Optional[str] = Query(None, description="comma list of UTC entry hours"),
                     period: Optional[str] = Query(None, description="today / 7d / 15d / 1m / 3m / 6m / 1y"),
                     strategies: Optional[str] = Query(None, description="comma list: main (same day), "
                                                                        "overnight, trend2130; empty = all")):
    """Closed trades with a result (take profit, stop-loss, stopped with the hedge
    held, expired, closed) that match the chips. Status chips that name no closed
    status (e.g. just Open) leave every closed status in."""
    import live_breakdown
    return live_breakdown.breakdown(T, _chip_conds(coins, results, modes, entry_hours, period, strategies),
                                    _csv(statuses), CLOSED, minute=True)


@router.post("/trades/{trade_id}/close", summary="Buy an open Daily Premium condor back now")
def close(trade_id: int, body: CloseIn):
    if not body.confirm:
        raise HTTPException(400, "Confirm the close first (confirm=true).")
    try:
        return dp.close_trade(trade_id, "manual close")
    except LookupError as e:
        raise HTTPException(404, str(e))
    except ValueError as e:
        raise HTTPException(409, str(e))


def _run_job(job_id, body, settings, capital):
    def progress(done, total):
        with _jobs_lock:
            _jobs[job_id].update(done=done, total=total)
    try:
        rep = bt.run_backtest(body.from_date.isoformat(), body.to_date.isoformat(), settings, capital, progress,
                              upto_now=True)
        with _jobs_lock:
            _jobs[job_id].update(status="done", report=rep)
    except Exception as e:
        app_logger.log_error("daily_premium", f"Daily Premium backtest failed: {e}", {"traceback": traceback.format_exc()})
        with _jobs_lock:
            _jobs[job_id].update(status="error", error=str(e))


def backtest_settings(body, s=None):
    """The saved settings s (default: read now) with the body's rules over them, and the live contracts cap
    (shared with the combined backtest). HTTPException 400 on bad entry hours."""
    if body.entry_hours_utc:
        try:
            body.entry_hours_utc = bt.check_entry_hours(body.entry_hours_utc)
        except (TypeError, ValueError) as e:
            raise HTTPException(400, str(e))
    s = s or dp.get_settings()
    over = body.model_dump(exclude_unset=True, exclude={"from_date", "to_date", "start_capital"})
    settings = {k: s[k] for k in bt.DEFAULTS if k in s}
    settings.update({k: v for k, v in over.items() if v is not None or k in ("max_credit_ratio", "max_risk_usd", "min_iv_rv", "max_iv_rv", "pause_below_avg_days", "skip_weekdays", "low_iv", "default_sl_atr")})
    settings["lots_cap"] = int(s["max_lots"])      # same size limit as real entries: the strategy's max contracts
    return settings


@router.post("/backtest", summary="Start a Daily Premium backtest (runs in the background)")
def start_backtest(body: BacktestIn):
    if body.to_date < body.from_date:
        raise HTTPException(400, "to_date must not be before from_date.")
    if body.to_date > bt.latest_to_date():        # today (IST) runs up to now
        raise HTTPException(400, "to_date cannot be in the future.")
    if (body.to_date - body.from_date).days > MAX_BACKTEST_DAYS:
        raise HTTPException(400, f"Max {MAX_BACKTEST_DAYS} days per backtest.")
    if body.from_date < date(2025, 1, 1):
        raise HTTPException(400, "Option history starts in 2025.")
    s = dp.get_settings()
    settings = backtest_settings(body, s)
    if body.start_capital:
        capital = body.start_capital
    else:
        cap, _ = dp.strategy_capital(s, "paper")   # the capital live sizes from
        capital = cap or 1000.0
    job_id = uuid.uuid4().hex[:12]
    with _jobs_lock:
        for k in [k for k, j in _jobs.items() if j["started"] < datetime.now(timezone.utc) - timedelta(hours=6)]:
            _jobs.pop(k, None)
        _jobs[job_id] = {"status": "running", "done": 0, "total": 0, "started": datetime.now(timezone.utc),
                         "settings": settings, "start_capital": capital}
    threading.Thread(target=_run_job, args=(job_id, body, settings, capital), daemon=True).start()
    return {"job_id": job_id}


@router.get("/backtest/{job_id}", summary="Backtest progress, then the report")
def get_backtest(job_id: str):
    with _jobs_lock:
        j = _jobs.get(job_id)
        if j is None:
            raise HTTPException(404, "Unknown or expired backtest job.")
        return {k: (v.isoformat() if isinstance(v, datetime) else v) for k, v in j.items()}


@router.get("/backtest/{job_id}/pdf", summary="The finished backtest as a PDF report")
def backtest_pdf(job_id: str):
    with _jobs_lock:
        j = _jobs.get(job_id)
        rep = j.get("report") if j else None
    if j is None:
        raise HTTPException(404, "Unknown or expired backtest job - run the backtest again.")
    if rep is None:
        raise HTTPException(409, "The backtest has not finished yet.")
    try:
        path = daily_premium_pdf.build_pdf(rep)
    except Exception as e:
        app_logger.log_error("daily_premium", f"Daily Premium PDF failed: {e}", {"traceback": traceback.format_exc()})
        raise HTTPException(500, f"Could not build the PDF: {e}")
    s = rep["summary"]
    return FileResponse(path, media_type="application/pdf",
                        filename=f"Daily_Premium_Backtest_{s['from_date']}_{s['to_date']}.pdf")
