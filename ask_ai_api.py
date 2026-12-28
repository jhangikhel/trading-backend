"""Ask AI page: the AI's read of BTC, ETH and Gold options for the nearest expiry (ask_ai.py).

POST /ask-ai/run       {coins: {"BTC": "1h", "ETH": "4h", "XAUT": "1h"}, provider?, model?}  (admin: a write)
                       starts a background job: each coin gathered and asked at the same time -> {job_id}
GET  /ask-ai/jobs/{id} the job: per coin its stage (waiting / reading the market / asking the AI / done / error)
                       and, when done, its answer
GET  /ask-ai/last      the last finished run (any signed-in user): kept in app_settings "ask_ai_last"
Uses the AI saved on the AI settings page (trade_controls); one run at a time.

Take trade (ask_ai_trade.py) - mode=paper / live on each route (left out = the site's mode); live only while Manual
trades is Live (Strategies page), and it needs confirm + the phrase "TRADE LIVE":
GET  /ask-ai/trade/quote?coin=&lots=&sl_above=&sl_below=&tp_above=&tp_below=  the card's option trade priced now:
                       lots that risk the risk per trade, max profit / loss, the default stop and target (the AI's
                       T1: every leg closes there), and P&L if the coin reached T1 / T2 / T3 / the target / the stop now
POST /ask-ai/trade/open      {coin, lots, sl_above?, sl_below?, tp_above?, tp_below?, confirm?, phrase?}  (admin)
GET  /ask-ai/futures/quote?coin=&lots=   the futures trade in the AI's direction: P&L at each target / the stop
POST /ask-ai/futures/open    {coin, lots, confirm?, phrase?}  (admin): price_triggers.trade_now, source "ask_ai"
GET  /ask-ai/trades?status=open|closed|all   the option trades (Open trades page)
POST /ask-ai/trades/{id}/close   close every leg now (admin)
POST /ask-ai/trades/{id}/levels  {sl_above?, sl_below?, tp_above?, tp_below?}  (admin) change the coin-price stops /
                       target of an open trade: each one sent is replaced (null = removed), the others kept
"""
import threading
import time
import traceback
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from typing import Dict, Optional

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

import app_logger
import ask_ai as ai
import ask_ai_trade as at
import trade_controls as tc

router = APIRouter(prefix="/ask-ai", tags=["ask ai"])

LAST_KEY = "ask_ai_last"
JOB_HOURS = 6
_jobs, _lock = {}, threading.Lock()


class RunIn(BaseModel):
    coins: Dict[str, str]
    provider: Optional[str] = None
    model: Optional[str] = None


class OptionTradeIn(BaseModel):
    coin: str
    lots: int
    sl_above: Optional[str] = None     # "" = no stop above; left out = the default
    sl_below: Optional[str] = None
    tp_above: Optional[str] = None     # "" = no target above; left out = the default (the AI's T1 on its side)
    tp_below: Optional[str] = None
    mode: Optional[str] = None         # paper / live; left out = the site's (live only while the site is live)
    confirm: bool = False
    phrase: Optional[str] = None


class LevelsIn(BaseModel):
    sl_above: Optional[float] = None   # each one sent replaces the trade's (null = none); left out = kept
    sl_below: Optional[float] = None
    tp_above: Optional[float] = None
    tp_below: Optional[float] = None


class FuturesTradeIn(BaseModel):
    coin: str
    lots: int
    mode: Optional[str] = None         # as OptionTradeIn.mode
    confirm: bool = False
    phrase: Optional[str] = None


def _now():
    return datetime.now(timezone.utc)


def _set(job_id, coin, **kw):
    with _lock:
        _jobs[job_id]["coins"][coin].update(kw)


def _one(job_id, coin, tf, provider, key, model):
    t0 = time.time()
    try:
        _set(job_id, coin, stage="reading the market")
        g = ai.gather(coin, tf)
        _set(job_id, coin, stage="asking the AI", market=ai.public(g))
        text, used = tc.ask(provider, key, model, ai.SYSTEM, ai.prompt(g), ai.SCHEMA)
        ans = ai.check(ai.parse(text), g)
        _set(job_id, coin, stage="done", answer=ans, model=used, seconds=round(time.time() - t0, 1))
    except Exception as e:
        msg = str(e) if isinstance(e, tc.ControlError) else f"{type(e).__name__}: {e}"
        if not isinstance(e, tc.ControlError):
            app_logger.log_error("ask_ai", f"Ask AI failed on {coin}: {e}", {"traceback": traceback.format_exc()})
        _set(job_id, coin, stage="error", error=msg, seconds=round(time.time() - t0, 1))


def _run(job_id, coins, provider, key, model):
    with ThreadPoolExecutor(max_workers=len(coins)) as ex:
        for f in [ex.submit(_one, job_id, c, tf, provider, key, model) for c, tf in coins.items()]:
            f.result()
    with _lock:
        j = _jobs[job_id]
        j.update(status="done", finished=_now().isoformat())
        snap = {k: v for k, v in j.items() if k != "started_ts"}
    if any(c.get("stage") == "done" for c in snap["coins"].values()):
        try:
            tc._store_setting(LAST_KEY, snap, {})
        except Exception as e:
            app_logger.log_error("ask_ai", f"Could not save the Ask AI answer: {e}")


@router.post("/run", summary="Ask the AI about BTC / ETH / Gold options for the nearest expiry (background job)")
def run(body: RunIn, request: Request):
    coins = {}
    for c, tf in body.coins.items():
        u = c.upper()
        if u not in ai.COINS:
            raise HTTPException(400, f"coin must be one of {list(ai.COINS)}")
        if tf not in ai.TIMEFRAMES:
            raise HTTPException(400, f"timeframe must be one of {list(ai.TIMEFRAMES)}")
        coins[u] = tf
    if not coins:
        raise HTTPException(400, "Pick at least one coin.")
    try:
        provider, key, model = tc._key_and_model(body.provider, body.model)
    except tc.ControlError as e:
        raise HTTPException(400, str(e))
    now = _now()
    with _lock:
        for k in [k for k, j in _jobs.items() if j["started_ts"] < now - timedelta(hours=JOB_HOURS)]:
            _jobs.pop(k, None)
        if any(j["status"] == "running" for j in _jobs.values()):
            raise HTTPException(409, "Ask AI is already running - wait for its answer.")
        job_id = uuid.uuid4().hex[:12]
        user = getattr(request.state, "user", None) or {}
        _jobs[job_id] = {"id": job_id, "status": "running", "started": now.isoformat(), "started_ts": now,
                         "by": user.get("username"), "provider": provider, "provider_name": tc.provider_name(provider),
                         "model": model,
                         "coins": {c: {"timeframe": tf, "stage": "waiting"} for c, tf in coins.items()}}
    threading.Thread(target=_run, daemon=True, args=(job_id, coins, provider, key, model)).start()
    return {"job_id": job_id}


@router.get("/jobs/{job_id}", summary="An Ask AI run: progress per coin, then the answers")
def job(job_id: str):
    with _lock:
        j = _jobs.get(job_id)
        if j is None:
            raise HTTPException(404, "Unknown or expired Ask AI run.")
        return {k: v for k, v in j.items() if k != "started_ts"}


@router.get("/last", summary="The last finished Ask AI run (null if none)")
def last():
    value, _ = tc._load_setting(LAST_KEY)
    with _lock:
        running = next(({"id": j["id"], "started": j["started"]} for j in _jobs.values()
                        if j["status"] == "running"), None)
    return {"last": value or None, "running": running}


# ---------------------------------------------------------------- Take trade
def _user(request):
    return (getattr(request.state, "user", None) or {}).get("username")


def _call(fn, *a, **kw):
    try:
        return fn(*a, **kw)
    except at.TradeError as e:
        raise HTTPException(400, str(e))
    except ai_errors() as e:
        raise HTTPException(502, f"Delta Exchange could not be read: {e}")


def ai_errors():
    import requests
    import options_market as om
    return (requests.RequestException, om.OptionsDataError)


@router.get("/trade/quote", summary="The card's option trade priced now, with P&L at the targets / stop")
def trade_quote(coin: str, lots: Optional[int] = None, sl_above: Optional[str] = None,
                sl_below: Optional[str] = None, tp_above: Optional[str] = None, tp_below: Optional[str] = None,
                mode: Optional[str] = None):
    return _call(at.quote_option, coin, lots, sl_above, sl_below, tp_above=tp_above, tp_below=tp_below, mode=mode)


@router.post("/trade/open", summary="Open the card's option trade now, paper or live")
def trade_open(body: OptionTradeIn, request: Request):
    return _call(at.open_option, body.coin, body.lots, body.sl_above, body.sl_below, body.confirm, body.phrase,
                 _user(request), tp_above=body.tp_above, tp_below=body.tp_below, mode=body.mode)


@router.get("/futures/quote", summary="The futures trade in the AI's direction, with P&L at each target / the stop")
def futures_quote(coin: str, lots: Optional[int] = None, mode: Optional[str] = None):
    return _call(at.quote_futures, coin, lots, mode)


@router.post("/futures/open", summary="Open the futures trade now, paper or live")
def futures_open(body: FuturesTradeIn, request: Request):
    return _call(at.open_futures, body.coin, body.lots, body.confirm, body.phrase, _user(request), mode=body.mode)


@router.get("/trades", summary="Ask AI option trades: open (default), closed or all")
def trades(status: str = "open", limit: int = 200):
    if status not in ("open", "closed", "all"):
        raise HTTPException(400, "status must be open, closed or all")
    return {"trades": at.list_trades(status, max(1, min(limit, 1000)))}


@router.post("/trades/{trade_id}/close", summary="Close an Ask AI option trade now")
def trade_close(trade_id: int):
    return _call(at.close_trade, trade_id, "manual")


@router.post("/trades/{trade_id}/levels", summary="Change the coin-price stops / target of an open Ask AI option trade")
def trade_levels(trade_id: int, body: LevelsIn, request: Request):
    levels = body.model_dump(exclude_unset=True)
    if not levels:
        raise HTTPException(400, "Send at least one of sl_above, sl_below, tp_above, tp_below.")
    return _call(at.set_levels, trade_id, levels, _user(request))
