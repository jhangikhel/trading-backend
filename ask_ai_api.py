"""Ask AI page: the AI's read of BTC, ETH and Gold options for the nearest expiry (ask_ai.py).

POST /ask-ai/run       {coins: {"BTC": "1h", "ETH": "4h", "XAUT": "1h"}, provider?, model?}  (admin: a write)
                       starts a background job: each coin gathered and asked at the same time -> {job_id}
GET  /ask-ai/jobs/{id} the job: per coin its stage (waiting / reading the market / asking the AI / done / error)
                       and, when done, its answer
GET  /ask-ai/last      the last finished run (any signed-in user): kept in app_settings "ask_ai_last"
Uses the AI saved on the AI settings page (trade_controls); one run at a time.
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
import trade_controls as tc

router = APIRouter(prefix="/ask-ai", tags=["ask ai"])

LAST_KEY = "ask_ai_last"
JOB_HOURS = 6
_jobs, _lock = {}, threading.Lock()


class RunIn(BaseModel):
    coins: Dict[str, str]
    provider: Optional[str] = None
    model: Optional[str] = None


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
