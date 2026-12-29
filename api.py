"""
FastAPI service exposing the Price-Action Trade Plan generator and the
MTF-TASR Strategy Backtester as two simple, parameter-light HTTP endpoints.

Run locally with:
    uvicorn api:app --reload --port 8000

Interactive API docs (Swagger UI):  http://127.0.0.1:8000/docs
Alternative docs (ReDoc):           http://127.0.0.1:8000/redoc
OpenAPI schema (JSON):              http://127.0.0.1:8000/openapi.json
"""
import json
import os
import time
import traceback
from datetime import datetime, timezone, date

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response

import analysis_store
import app_logger
import auth
import db
import users_api
import smc_api
import breakout_api
import buildup_api
import portfolio_api
import combo_api
import daily_premium
import delta_margin
import daily_premium_api
import gold_condor_api
import gold_condor_paper
import iron_condor_api
import iron_condor_paper
import liq_guard
import options_api
import options_tables_api
import condor_manager_api
import options_dashboard_api
import options_trading
import fetch_data
import analyze
import chart_gen
import options_fetch
import options_summary
import iron_condor
import condor_chart
import build_pdf
import backtest
import strategy_core
import backtest_jobs
import build_backtest_pdf
import news
import trading_scheduler
import listing
import tables_api
import trade_logs_api
import condor_trade_api
import chart_analysis_api
import price_triggers
import trade_controls
import trade_controls_api
import journal_api
import menu_api
import paper_reset
import pa_levels_api
import upcoming_api
import ask_ai_api
import ask_ai_trade
import closed_trades_api
import twin_spreads
import twin_spreads_api
import ladder_spreads
import ladder_spreads_api
import pattern_trades
import pattern_trades_api
from trading_api import router as trading_router

app = FastAPI(
    title="Price Action Trade Plan & Backtest API",
    description=(
        "Live multi-timeframe (4H/1H/15M) price-action trade plans, Iron Condor option "
        "structures, and a walk-forward strategy backtester for BTC, ETH, Gold, Silver, "
        "and SOL on Delta Exchange.\n\n"
        "- **GET /report/latest** - no parameters. Regenerates and returns the latest "
        "live PDF trade plan.\n"
        "- **GET /backtest** - pass `from_date` and `to_date` (YYYY-MM-DD). Runs the "
        "MTF-TASR strategy backtest over that period ($1,000 starting capital, 5% risk "
        "per trade) and returns a PDF report.\n\n"
        "Every call writes a uniquely-named PDF into its own dated/timestamped subfolder "
        "under `reports/live/` or `reports/backtest/` - files are never overwritten.\n\n"
        "**Authentication:** every endpoint except `GET /health` and `POST /auth/login` needs "
        "`Authorization: Bearer <JWT>`. Get a token from `POST /auth/login` (or use the "
        "**Authorize** button above). Changing anything needs the `admin` role."
    ),
    version="1.0.0",
    # Every route goes through auth.authorize (JWT; see auth.py for the rules).
    dependencies=[Depends(auth.authorize)],
)

# Allows the React dashboard to call this API directly from the browser.
# Defaults to the local Vite dev server origins; for a production
# deployment (e.g. GCP), set CORS_ALLOWED_ORIGINS to a comma-separated
# list of the real frontend origin(s), e.g.:
#   CORS_ALLOWED_ORIGINS=https://trading.yourdomain.com,http://34.12.34.56
_default_origins = "http://localhost:5173,http://127.0.0.1:5173"
_allowed_origins = [o.strip() for o in os.environ.get("CORS_ALLOWED_ORIGINS", _default_origins).split(",") if o.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_allowed_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    # Content-Disposition isn't in the CORS safelist by default, so without
    # this the browser silently hides it from JS - the frontend needs it to
    # name downloaded PDFs correctly (see TradingAPI.generateLiveReport()).
    expose_headers=["Content-Disposition"],
)


# --- Failed-request logging -------------------------------------------------
# Registered last, so it is the OUTERMOST middleware: it sees the final
# status of every request, including 401s from the admin guard, 400s from
# CORS preflight rejections, 422 validation errors and every HTTPException.
# Only failures (status >= 400) are logged; successful calls are not, to
# keep the log readable. 4xx -> WARNING, 5xx -> ERROR, source "http".
# Unhandled exceptions are logged (with traceback) by the exception handler
# below instead, so they are not double-logged here.
def _client_ip(request: Request) -> str:
    fwd = request.headers.get("x-forwarded-for", "")
    if fwd:
        return fwd.split(",")[0].strip()
    return request.headers.get("x-real-ip") or (request.client.host if request.client else "")


def _error_text(body: bytes) -> str:
    """Pulls FastAPI's `detail` out of a JSON error body (a string for
    HTTPException, a list of field errors for 422s); falls back to raw text."""
    try:
        detail = json.loads(body).get("detail", body.decode(errors="replace"))
    except Exception:
        return body.decode(errors="replace")[:1000]
    if isinstance(detail, list):  # 422 validation errors
        return "; ".join(
            f"{'.'.join(str(p) for p in d.get('loc', []))}: {d.get('msg')}" if isinstance(d, dict) else str(d)
            for d in detail
        )
    return str(detail)


# Request fields that are never written to the log (masked instead).
_SECRET_FIELDS = {"password", "new_password", "current_password", "old_password", "api_secret", "secret",
                  "token", "access_token", "refresh_token", "client_secret"}
_MAX_LOGGED_BODY = 64 * 1024
_SAFE_REQUEST_HEADERS = ("content-type", "content-length", "user-agent", "referer", "origin", "accept")
_STATUS_HELP = {
    400: "Bad request - the server rejected the input (see the error text).",
    401: "Not signed in, or the session token expired / was revoked - sign in again.",
    403: "Signed in, but this account's role isn't allowed to do this.",
    404: "Not found - the item or page doesn't exist (or was deleted).",
    405: "Wrong HTTP method for this URL.",
    409: "Conflict - the action clashes with the current state (e.g. live mode on, position already open).",
    413: "The request body is too large.",
    422: "Validation failed - a field is missing or has the wrong type/range (see the error text).",
    429: "Too many requests - rate limited; wait a minute and retry.",
    500: "Internal server error - a bug or unexpected data; see the traceback.",
    502: "An upstream service (Delta Exchange, market data, database) failed - see the error text.",
    503: "Service unavailable - the server is starting up or overloaded.",
    504: "Upstream timeout - a call to Delta / market data took too long.",
}


def _mask(value):
    """Masks secrets anywhere in a parsed JSON / form body."""
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            lk = str(k).lower()
            if lk in _SECRET_FIELDS or "password" in lk or lk.endswith("_secret"):
                out[k] = "***"
            elif lk == "api_key" and isinstance(v, str):
                out[k] = f"{v[:4]}...{v[-4:]}" if len(v) > 8 else "***"
            else:
                out[k] = _mask(v)
        return out
    if isinstance(value, list):
        return [_mask(v) for v in value]
    return value


def _request_body(raw: bytes, content_type: str):
    if not raw:
        return None
    text = raw.decode(errors="replace")
    try:
        if "json" in content_type:
            return _mask(json.loads(text))
        if "x-www-form-urlencoded" in content_type:
            from urllib.parse import parse_qsl
            return _mask(dict(parse_qsl(text, keep_blank_values=True)))
    except ValueError:
        pass
    if "multipart" in content_type:
        return f"<multipart body, {len(raw)} bytes - not logged>"
    return text[:4000]


def _token_user(request: Request):
    """Username from the bearer token, for the log only (not verified here -
    the auth dependency does that)."""
    authz = request.headers.get("authorization", "")
    if not authz.lower().startswith("bearer "):
        return None
    try:
        import jwt
        return jwt.decode(authz[7:], options={"verify_signature": False}).get("username")
    except Exception:
        return "<unreadable token>"


async def _capture_request(request: Request):
    """The request as it will be logged if it fails (secrets masked)."""
    raw = b""
    if request.method in ("POST", "PUT", "PATCH", "DELETE"):
        try:
            if int(request.headers.get("content-length") or 0) <= _MAX_LOGGED_BODY:
                raw = await request.body()   # cached by Starlette; the endpoint still gets it
        except (ValueError, RuntimeError):
            raw = b""
    return {
        "method": request.method,
        "url": str(request.url.path) + (f"?{request.url.query}" if request.url.query else ""),
        "query": dict(request.query_params) or None,
        "headers": {h: request.headers[h] for h in _SAFE_REQUEST_HEADERS if h in request.headers},
        "body": _request_body(raw, request.headers.get("content-type", "")),
        "user": _token_user(request),
        "client_ip": _client_ip(request),
    }


def _response_body(body: bytes, content_type: str):
    if "json" in (content_type or ""):
        try:
            return json.loads(body)
        except ValueError:
            pass
    return body.decode(errors="replace")[:4000]


@app.middleware("http")
async def _log_failed_requests(request: Request, call_next):
    started = time.perf_counter()
    captured = await _capture_request(request)
    request.state.log_request = captured           # for the unhandled-exception handler below
    response = await call_next(request)
    status = response.status_code
    # A 404 for a path that matches no route at all is almost always an
    # internet scanner (/wp-admin, /.env, ...) - skip it so it can't bury
    # real errors. 404s raised by real endpoints are still logged.
    if status < 400 or (status == 404 and "endpoint" not in request.scope):
        return response

    # Read the error body so the message can be logged, then rebuild the
    # response (the original body stream can only be consumed once).
    body = b"".join([chunk async for chunk in response.body_iterator])
    error = _error_text(body)
    path = request.url.path
    app_logger.log_event(
        "ERROR" if status >= 500 else "WARNING",
        "http",
        f"{request.method} {path} -> {status}: {error}",
        {
            "method": request.method,
            "path": path,
            "query": str(request.url.query) or None,
            "status_code": status,
            "error": error,
            "explanation": _STATUS_HELP.get(status),
            "duration_ms": round((time.perf_counter() - started) * 1000, 1),
            "client_ip": captured["client_ip"],
            "origin": request.headers.get("origin"),
            "user": captured["user"],
            "request": captured,
            "response": {
                "status_code": status,
                "headers": {k: v for k, v in response.headers.items()
                            if k.lower() in ("content-type", "retry-after", "www-authenticate")},
                "body": _response_body(body, response.headers.get("content-type")),
            },
        },
    )
    return Response(content=body, status_code=status, headers=dict(response.headers),
                    media_type=response.media_type, background=response.background)


app.include_router(auth.router)
app.include_router(users_api.router)
app.include_router(condor_manager_api.router)  # /options/condors - before options_api's /options/{...}
app.include_router(options_tables_api.router)  # paged option grids, before /options/{...} routes
app.include_router(options_dashboard_api.router)  # Dashboard option grids (SL/T1-T3), before /options/{...} routes
app.include_router(condor_trade_api.router)  # /options/condor/... (Charts page condor button)
app.include_router(options_api.router)
app.include_router(smc_api.router)
app.include_router(breakout_api.router)  # /breakout/levels (Breakouts chart)
app.include_router(buildup_api.router)  # /buildup/levels (Build-up break chart, 4H)
app.include_router(portfolio_api.router)
app.include_router(backtest_jobs.router)  # /backtest-jobs: long backtests in the background
app.include_router(daily_premium_api.router)
app.include_router(iron_condor_api.router)  # /iron-condor (paper condors / butterflies)
app.include_router(gold_condor_api.router)  # /gold-condor (the same, Gold only)
app.include_router(combo_api.router)  # /combo (Iron condor + Daily premium + Gold condor from one pot)
app.include_router(trade_controls_api.router)  # /trade-controls, /ai, /alerts (close one side, levels, AI, loss e-mail)
app.include_router(journal_api.router)  # /journal (each user's own trading journal + AI review)
app.include_router(menu_api.router)  # /menu (Settings -> Menu: hidden / In progress menu sections and pages)
app.include_router(paper_reset.router)  # /trading/paper-reset (Settings -> Risk management: delete paper trades, start at $1,000)
app.include_router(tables_api.router)  # paged grids: before the routers whose paths it extends
app.include_router(trade_logs_api.router)  # /trading/trade-log/page (any signed-in user)
app.include_router(chart_analysis_api.router)  # /trading/analysis/{symbol} (Charts page text)
app.include_router(pa_levels_api.router)  # /trading/pa-levels (top bar: Price Action levels on 4H / 1H / 15m)
app.include_router(upcoming_api.router)  # /trading/upcoming-trades (Open trades: next entries of DP, condors, Gold)
app.include_router(ask_ai_api.router)  # /ask-ai (Ask AI page: the AI's read of BTC / ETH / Gold options, nearest expiry)
app.include_router(closed_trades_api.router)  # /reports/closed-trades/pdf (Overview -> Closed option trades: PDF)
app.include_router(twin_spreads_api.router)  # /twin-spreads (paper or live: two same-day spreads at 10:00 UTC)
app.include_router(ladder_spreads_api.router)  # /ladder-spreads (paper or live: same-day spreads from 10:00 to 11:00 UTC)
app.include_router(pattern_trades_api.router)  # /pattern-trades (paper only: 4H chart pattern breakouts on futures)
app.include_router(trading_router)


# Annotated candlestick PNGs written by chart_gen.py (e.g. charts/BTCUSD_1h.png),
# served through a normal route (not a static mount) so they need a JWT too.
@app.get("/static/charts/{filename}", tags=["charts"], summary="One chart image (PNG)",
         response_class=FileResponse)
def chart_image(filename: str):
    if "/" in filename or "\\" in filename or not filename.endswith(".png") or filename.startswith("."):
        raise HTTPException(status_code=404, detail="Chart not found.")
    path = os.path.join(chart_gen.CHART_DIR, filename)
    if not os.path.isfile(path):
        raise HTTPException(status_code=404, detail="Chart not found.")
    return FileResponse(path, media_type="image/png", headers={"Cache-Control": "private, max-age=60"})


@app.exception_handler(Exception)
async def _log_unhandled_exceptions(request: Request, exc: Exception):
    """Catches anything not already turned into an HTTPException by an
    endpoint, so a bug anywhere in the app is guaranteed to show up in the
    Logs page with a full traceback - not just silently fail or only show
    up in the server's own stdout, which nobody is watching once this runs
    as a background/deployed service."""
    tb = traceback.format_exc()
    detail = {"detail": f"Internal error: {exc}"}
    app_logger.log_error(
        "unhandled_exception",
        f"{request.method} {request.url.path} -> 500: {exc}",
        {"method": request.method, "path": str(request.url.path), "status_code": 500,
         "error": f"{type(exc).__name__}: {exc}", "explanation": _STATUS_HELP[500],
         "request": getattr(request.state, "log_request", None),
         "response": {"status_code": 500, "body": detail}, "traceback": tb},
    )
    return JSONResponse(status_code=500, content=detail)


@app.get(
    "/logs",
    tags=["meta"],
    summary="Application error/info log, with optional filters",
    description=(
        "Returns structured JSON log entries (newest first) covering report/backtest/"
        "chart generation, scheduler lifecycle, credential/mode changes, and any "
        "unhandled exception anywhere in the API. All filters are optional and combine "
        "with AND."
    ),
)
def get_logs(
    limit: int = Query(200, ge=1, le=2000),
    level: str = Query(None, description="INFO, WARNING, ERROR, or omit/ALL for all levels"),
    source: str = Query(None, description="e.g. report, backtest, charts, scheduler, credentials - omit/ALL for all"),
    search: str = Query(None, description="Case-insensitive substring match across the whole entry"),
):
    return {"items": app_logger.get_logs(limit=limit, level=level, source=source, search=search)}


@app.delete("/logs", tags=["meta"], summary="Clear the application log")
def delete_logs():
    app_logger.clear_logs()
    return {"cleared": True}


@app.on_event("startup")
def _resume_trading_scheduler():
    """Creates the schema if needed, then - if the scheduler was running when
    the process last stopped (scheduler_state table) - restarts it so an
    unattended backend restart doesn't silently stop live/paper trading."""
    db.get_engine()
    if auth.JWT_SECRET_IS_EPHEMERAL:
        app_logger.log_warning(
            "security",
            "JWT_SECRET is not set - using a random per-process secret (sessions end on restart). "
            "Fine for local development, never for a public deployment.",
        )
    if not db.DATABASE_URL:
        app_logger.log_warning("database", "DATABASE_URL is not set - using local SQLite (development only).")
    trading_scheduler.restore_scheduler_if_needed()
    # Price triggers ("if price goes above/below X, buy/sell") are watched
    # whenever the API is up, independent of the strategy scheduler.
    price_triggers.recover_interrupted()
    options_trading.recover_interrupted()
    if options_trading.monitor_pass not in price_triggers.EXTRA_PASSES:
        price_triggers.EXTRA_PASSES.append(options_trading.monitor_pass)
    # Daily Premium (option credit spreads) runs in the same price loop.
    daily_premium.recover_interrupted()
    if daily_premium.monitor_pass not in price_triggers.EXTRA_PASSES:
        price_triggers.EXTRA_PASSES.append(daily_premium.monitor_pass)
    # Iron condor and Gold condor sections (paper condors / butterflies), same loop.
    for extra in (iron_condor_paper.monitor_pass, gold_condor_paper.monitor_pass):
        if extra not in price_triggers.EXTRA_PASSES:
            price_triggers.EXTRA_PASSES.append(extra)
    # Coin-price levels and the loss e-mail of DP / IC trades (trade_controls.py), same loop.
    if trade_controls.monitor_pass not in price_triggers.EXTRA_PASSES:
        price_triggers.EXTRA_PASSES.append(trade_controls.monitor_pass)
    # Ask AI option trades (ask_ai_trade.py): the coin-price stop and the expiry settlement, same loop.
    ask_ai_trade.recover_interrupted()
    if ask_ai_trade.monitor_pass not in price_triggers.EXTRA_PASSES:
        price_triggers.EXTRA_PASSES.append(ask_ai_trade.monitor_pass)
    # Liquidation guard (liq_guard.py): live positions' distance to liquidation, missing
    # stop orders, stops that did not fill, short option legs - same loop.
    if liq_guard.monitor_pass not in price_triggers.EXTRA_PASSES:
        price_triggers.EXTRA_PASSES.append(liq_guard.monitor_pass)
    price_triggers.ensure_monitor_running()
    # Capital used of Daily premium / condor trades from before it was recorded (delta_margin.py),
    # worked out in the background from Delta's margin rates.
    delta_margin.start_backfill()
    # Twin spreads (paper or live): its own background thread, apart from the price loop above.
    try:
        twin_spreads.start()
    except Exception as e:
        app_logger.log_error("twin_spreads", f"Twin spreads did not start: {e!r}")
    # Ladder spreads (paper or live): the same, its own background thread.
    try:
        ladder_spreads.start()
    except Exception as e:
        app_logger.log_error("ladder_spreads", f"Ladder spreads did not start: {e!r}")
    # Price Action patterns (paper only): the same, its own background thread.
    try:
        pattern_trades.start()
    except Exception as e:
        app_logger.log_error("pattern_trades", f"Price Action patterns did not start: {e!r}")


@app.get("/", include_in_schema=False)
def root():
    """Redirect the bare root URL to the interactive Swagger UI docs."""
    return RedirectResponse(url="/docs")


@app.get("/health", tags=["meta"], summary="Health check (public)")
def health():
    return {"status": "ok", "time_utc": datetime.now(timezone.utc).isoformat()}


@app.get(
    "/news/latest",
    tags=["meta"],
    summary="Latest crypto/market news headlines (for the dashboard header ticker)",
    description=(
        "Returns the latest headlines from a public, keyless crypto news feed "
        "(CoinDesk RSS). Cached server-side for ~2 minutes to avoid excessive "
        "upstream requests."
    ),
)
def news_latest(limit: int = Query(15, ge=1, le=30)):
    return {"items": news.fetch_crypto_news(limit=limit)}


@app.get(
    "/charts/list",
    tags=["charts"],
    summary="List available annotated candlestick chart images (symbol x timeframe)",
    description=(
        "Returns every chart currently on disk under charts/ (written by chart_gen.py), "
        "with its URL (served via /static/charts/...) and last-modified time, so the "
        "frontend's Charts page can show how fresh the current images are."
    ),
)
def charts_list():
    items = []
    if os.path.isdir(chart_gen.CHART_DIR):
        for fname in sorted(os.listdir(chart_gen.CHART_DIR)):
            if not fname.endswith(".png"):
                continue
            symbol, _, rest = fname.partition("_")
            resolution = rest.replace(".png", "")
            full_path = os.path.join(chart_gen.CHART_DIR, fname)
            items.append({
                "symbol": symbol,
                "resolution": resolution,
                "filename": fname,
                "url": f"/static/charts/{fname}",
                "updated_at": datetime.fromtimestamp(os.path.getmtime(full_path), tz=timezone.utc).isoformat(),
            })
    return {"items": items}


@app.post(
    "/charts/regenerate",
    tags=["charts"],
    summary="Pull fresh data and regenerate all annotated candlestick charts (4H/1H/15M x 5 symbols)",
    description=(
        "Runs fetch_data -> analyze -> chart_gen for all 5 symbols. Takes roughly "
        "20-60 seconds. Returns the refreshed chart listing on success."
    ),
)
def charts_regenerate():
    try:
        fetch_data.main()
        analyze.run_live_analysis()
        chart_gen.run_chart_gen()
    except Exception as e:
        traceback.print_exc()
        app_logger.log_error("charts", f"Chart regeneration failed: {e}", {"traceback": traceback.format_exc()})
        raise HTTPException(status_code=502, detail=f"Chart regeneration failed: {e}") from e
    app_logger.log_info("charts", "Charts regenerated from fresh data")
    return charts_list()


@app.get(
    "/report/latest",
    tags=["live report"],
    summary="Get the latest live price-action trade plan PDF (no parameters required)",
    description=(
        "Pulls fresh 4H/1H/15M data from Delta Exchange for BTC, ETH, Gold, Silver, and SOL, "
        "re-runs the full MTF-TASR price-action analysis, options strategy, and Iron Condor "
        "construction, and returns the brand-new PDF report. Takes roughly 30-90 seconds to "
        "run. No query parameters are needed or accepted - just call the endpoint."
    ),
    response_class=FileResponse,
)
def get_latest_report():
    try:
        fetch_data.main()
        analyze.run_live_analysis()
        chart_gen.run_chart_gen()
        options_fetch.main()
        options_summary.main()
        iron_condor.main()
        condor_chart.run_condor_charts()
        out_pdf = build_pdf.main()
    except Exception as e:
        app_logger.log_error("report", f"Failed to generate live report: {e}", {"traceback": traceback.format_exc()})
        raise HTTPException(status_code=502, detail=f"Failed to generate live report: {e}") from e

    if not out_pdf or not os.path.exists(out_pdf):
        app_logger.log_error("report", "Report generation finished but the output PDF was not found.")
        raise HTTPException(status_code=500, detail="Report generation finished but the output PDF was not found.")

    app_logger.log_info("report", "Live report generated", {"file": os.path.basename(out_pdf)})
    return FileResponse(
        path=out_pdf,
        media_type="application/pdf",
        filename=os.path.basename(out_pdf),
    )


@app.get(
    "/backtest",
    tags=["backtest"],
    summary="Run the MTF-TASR strategy backtest over a date range and get a PDF report",
    description=(
        "Replays the exact live-report trading rules (4H trend + 1H structure/entry, with "
        "candle-close + RSI confirmation filters) bar-by-bar with no lookahead bias across "
        "BTC, ETH, Gold, Silver, and SOL for the requested date range. Assumes a $1,000 "
        "starting account risking 5% of current equity per trade (compounding). Returns a "
        "PDF with summary stats, a by-instrument and by-confluence-tier breakdown, an "
        "equity curve chart, and the full trade log."
    ),
    response_class=FileResponse,
)
def get_backtest(
    from_date: date = Query(..., description="Start date, inclusive, format YYYY-MM-DD"),
    to_date: date = Query(..., description="End date, inclusive, format YYYY-MM-DD"),
    timeframe: str = Query("1h", pattern="^(15m|1h|4h)$", description="Entry timeframe: 15m (+1H trend), 1h (+4H, live), 4h (+1D)"),
    run_id: str | None = Query(None, pattern=r"^(15m_|4h_)?\d{4}-\d\d-\d\d_[0-9\-_]{1,60}$",
                               description="A price-action run already computed - reused instead of running it again"),
):
    backtest_jobs.check_dates(from_date, to_date, timeframe)

    try:
        if run_id:
            try:
                summary = analysis_store.load_backtest(run_id)[0]
            except analysis_store.NoDataError as e:
                raise HTTPException(status_code=404, detail=str(e)) from e
        else:
            summary = backtest.run_backtest(str(from_date), str(to_date), timeframe=timeframe)[0]
        out_pdf = build_backtest_pdf.main(summary["run_id"])
    except HTTPException:
        raise
    except Exception as e:
        traceback.print_exc()
        app_logger.log_error("backtest", f"Backtest failed: {e}",
                              {"from_date": str(from_date), "to_date": str(to_date), "traceback": traceback.format_exc()})
        raise HTTPException(status_code=502, detail=f"Backtest failed: {e}") from e

    if not out_pdf or not os.path.exists(out_pdf):
        app_logger.log_error("backtest", "Backtest finished but the output PDF was not found.")
        raise HTTPException(status_code=500, detail="Backtest finished but the output PDF was not found.")

    app_logger.log_info("backtest", "Backtest PDF generated",
                         {"from_date": str(from_date), "to_date": str(to_date), "total_trades": summary["total_trades"]})
    return FileResponse(
        path=out_pdf,
        media_type="application/pdf",
        filename=os.path.basename(out_pdf),
    )


@app.get(
    "/backtest/data",
    tags=["backtest"],
    summary="Run the MTF-TASR strategy backtest over a date range and get the raw JSON results",
    description=(
        "Same backtest engine as GET /backtest, but returns structured JSON (summary stats, "
        "by-symbol/by-confluence-tier breakdown, the full trade log, and equity curve points) "
        "instead of a PDF - built for the dashboard's Backtest page. Faster than /backtest "
        "since it skips PDF/chart rendering."
    ),
)
def get_backtest_data(
    from_date: date = Query(..., description="Start date, inclusive, format YYYY-MM-DD"),
    to_date: date = Query(..., description="End date, inclusive, format YYYY-MM-DD"),
    timeframe: str = Query("1h", pattern="^(15m|1h|4h)$", description="Entry timeframe: 15m (+1H trend), 1h (+4H, live), 4h (+1D)"),
):
    backtest_jobs.check_dates(from_date, to_date, timeframe)

    try:
        summary, trades, equity_curve, data_dir = backtest.run_backtest(str(from_date), str(to_date), timeframe=timeframe)
    except Exception as e:
        traceback.print_exc()
        app_logger.log_error("backtest", f"Backtest failed: {e}",
                              {"from_date": str(from_date), "to_date": str(to_date), "traceback": traceback.format_exc()})
        raise HTTPException(status_code=502, detail=f"Backtest failed: {e}") from e

    app_logger.log_info("backtest", "Backtest data computed",
                         {"from_date": str(from_date), "to_date": str(to_date), "total_trades": summary["total_trades"]})
    return {"summary": summary, "trades": trades, "equity_curve": equity_curve}
