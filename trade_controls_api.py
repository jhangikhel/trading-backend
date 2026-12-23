"""
Trade controls, AI settings and loss e-mail endpoints (trade_controls.py)

  GET  /trade-controls/{kind}/{id}            levels, last AI suggestion, alert state (kind = dp / ic / gc)
  PUT  /trade-controls/{kind}/{id}/rules      set the coin-price levels (stop-loss, target, trailing stop)
  POST /trade-controls/{kind}/{id}/close      close the sold legs, the bought legs or all (body: which, confirm)
  GET  /trade-controls/{kind}/{id}/leg-levels  option-premium stop-loss / target per leg (with marks)
  PUT  /trade-controls/{kind}/{id}/leg-levels  set them (live Daily Premium legs: reduce-only orders on Delta)
  POST /trade-controls/{kind}/{id}/ai-suggest ask the AI for levels from a timeframe's candles (nothing applied)
  GET  /trade-controls/{kind}/{id}/ai-prompt?timeframe=  the prompt Ask AI would send (no AI call)
  GET  /trade-controls/{kind}/{id}/chain-levels  coin-price stop-loss / target from the option chain of the
                                              trade's expiry: OI walls, expected move, max pain (nothing applied)
  GET  /ai/settings                           provider, models, keys (masked)          - admin
  PUT  /ai/settings                           change them (blank key = keep)
  GET  /ai/models?provider=                   model ids for the picker                  - admin
  POST /ai/test                               send a short test message to a model (optional key: test it unsaved)
  GET  /alerts/email                          loss e-mail settings (password masked)    - admin
  PUT  /alerts/email                          change them
  POST /alerts/email/test                     send a test e-mail
Writes need the admin role (auth middleware); /ai and /alerts reads are admin-only too (ADMIN_GET_PREFIXES).
"""
from typing import Dict, List, Literal, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

import app_logger
import option_chain_levels as ocl
import trade_controls as tc

router = APIRouter(tags=["trade controls"])
Kind = Literal["dp", "ic", "gc"]


def _run(fn, *args, **kw):
    try:
        return fn(*args, **kw)
    except LookupError as e:
        raise HTTPException(404, str(e))
    except tc.ControlError as e:
        raise HTTPException(400, str(e))
    except ValueError as e:            # trade closed / no seller / expired
        raise HTTPException(409, str(e))
    except HTTPException:
        raise
    except Exception as e:
        app_logger.log_error("trade_controls", f"{fn.__name__} failed: {e}")
        raise HTTPException(502, f"{fn.__name__.replace('_', ' ')} failed: {e}")


class RulesIn(BaseModel):
    sl_above: Optional[float] = None
    sl_below: Optional[float] = None
    tp_above: Optional[float] = None
    tp_below: Optional[float] = None
    trail_usd: Optional[float] = Field(None, ge=0)
    trail_dir: Optional[Literal["above", "below"]] = None


class CloseIn(BaseModel):
    which: Literal["sell", "buy", "all"]
    confirm: bool = False


class LegLevelIn(BaseModel):
    sl: Optional[float] = Field(None, ge=0)
    tp: Optional[float] = Field(None, ge=0)


class LegLevelsIn(BaseModel):
    legs: Dict[str, LegLevelIn]                     # {leg name: {sl, tp}}; null / 0 = off


class SuggestIn(BaseModel):
    timeframe: Literal["15m", "1h", "4h", "1d"] = "1h"
    provider: Optional[Literal["anthropic", "openai"]] = None
    model: Optional[str] = None


class AiSettingsIn(BaseModel):
    provider: Optional[Literal["anthropic", "openai"]] = None
    models: Optional[Dict[str, str]] = None
    keys: Optional[Dict[str, str]] = None           # new keys; blank = keep the saved one
    clear: Optional[List[Literal["anthropic", "openai"]]] = None


class AiTestIn(BaseModel):
    provider: Optional[Literal["anthropic", "openai"]] = None
    model: Optional[str] = None
    key: Optional[str] = Field(None, max_length=400)   # test this key without saving it; blank = the saved key


class EmailIn(BaseModel):
    enabled: Optional[bool] = None
    gmail: Optional[str] = None
    to: Optional[str] = None
    threshold_usd: Optional[float] = Field(None, gt=0)
    app_password: Optional[str] = None             # blank = keep the saved one
    clear_password: bool = False


@router.get("/trade-controls/{kind}/{trade_id}")
def get_controls(kind: Kind, trade_id: int):
    return _run(tc.get_controls, kind, trade_id)


@router.put("/trade-controls/{kind}/{trade_id}/rules")
def put_rules(kind: Kind, trade_id: int, body: RulesIn):
    return _run(tc.set_rules, kind, trade_id, body.model_dump())


@router.post("/trade-controls/{kind}/{trade_id}/close")
def close(kind: Kind, trade_id: int, body: CloseIn):
    if not body.confirm:
        raise HTTPException(400, "Confirm the close first (confirm=true).")
    return _run(tc.close_side, kind, trade_id, body.which)


@router.get("/trade-controls/{kind}/{trade_id}/leg-levels")
def get_leg_levels(kind: Kind, trade_id: int):
    return _run(tc.get_leg_levels, kind, trade_id)


@router.put("/trade-controls/{kind}/{trade_id}/leg-levels")
def put_leg_levels(kind: Kind, trade_id: int, body: LegLevelsIn):
    return _run(tc.set_leg_levels, kind, trade_id, {k: v.model_dump() for k, v in body.legs.items()})


@router.post("/trade-controls/{kind}/{trade_id}/ai-suggest")
def ai_suggest(kind: Kind, trade_id: int, body: SuggestIn):
    return _run(tc.suggest_levels, kind, trade_id, body.timeframe, body.provider, body.model)


@router.get("/trade-controls/{kind}/{trade_id}/ai-prompt")
def ai_prompt(kind: Kind, trade_id: int, timeframe: Literal["15m", "1h", "4h", "1d"] = "1h",
              provider: Optional[Literal["anthropic", "openai"]] = None, model: Optional[str] = None):
    return _run(tc.levels_prompt, kind, trade_id, timeframe, provider, model)


@router.get("/trade-controls/{kind}/{trade_id}/chain-levels")
def chain_levels(kind: Kind, trade_id: int):
    return _run(ocl.chain_levels, kind, trade_id)


@router.get("/ai/settings")
def get_ai_settings():
    return tc.ai_settings()


@router.put("/ai/settings")
def put_ai_settings(body: AiSettingsIn):
    return _run(tc.save_ai_settings, body.provider, body.models, body.keys, body.clear)


@router.get("/ai/models")
def ai_models(provider: Literal["anthropic", "openai"]):
    return _run(tc.list_models, provider)


@router.post("/ai/test")
def ai_test(body: AiTestIn):
    return _run(tc.test_ai, body.provider, body.model, body.key)


@router.get("/alerts/email")
def get_email():
    return tc.email_settings()


@router.put("/alerts/email")
def put_email(body: EmailIn):
    return _run(tc.save_email_settings, body.model_dump())


@router.post("/alerts/email/test")
def email_test():
    return _run(tc.test_email)
