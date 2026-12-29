"""
Trading journal endpoints (journal.py) - every signed-in user, viewers too, and only ever their own journal
(auth.SELF_SERVICE_PREFIXES lets non-admins write under /journal/; every query here is scoped to the caller's id).

  GET    /journal/meta                              sections, mistake tags (default + the user's own), emotions, today
  GET    /journal/{section}/day/{day}               the day: journal entry, trades (with their notes), events, numbers
  PUT    /journal/{section}/day/{day}               save the day's entry (plan, discipline, emotions, mistakes, texts)
  POST   /journal/{section}/day/{day}/analyse       AI analysis of the day (saved on the entry)
  PUT    /journal/trade-note                        note + mistake tags on one trade (empty = removed)
  GET    /journal/{section}/summary?days=30         mistakes, emotions, plan, discipline and exits vs P&L, per day
  POST   /journal/{section}/review                  AI review of the last 7 / 30 / 90 / 365 days (kept, last 30)
  DELETE /journal/reviews/{id}                      delete one of the user's reviews
section = dp / ic / gc / ts / ls / pp / zones / all; day = an IST date YYYY-MM-DD.
"""
from typing import List, Literal, Optional

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

import app_logger
import journal as jr
import trade_controls as tc

router = APIRouter(prefix="/journal", tags=["journal"])
Section = Literal["dp", "ic", "gc", "ts", "ls", "pp", "zones", "all"]
Provider = Optional[Literal["anthropic", "openai", "custom"]]


def _user(request: Request):
    user = getattr(request.state, "user", None)
    if not user or user.get("id") is None:
        raise HTTPException(401, "Sign in first")
    return int(user["id"])


def _run(fn, *args, **kw):
    try:
        return fn(*args, **kw)
    except jr.NotFound as e:
        raise HTTPException(404, str(e))
    except (jr.JournalError, tc.ControlError) as e:     # bad input, no AI key / model, the AI's own error
        raise HTTPException(400, str(e))
    except HTTPException:
        raise
    except Exception as e:
        app_logger.log_error("journal", f"{fn.__name__} failed: {e!r}")
        raise HTTPException(500, f"{fn.__name__.replace('_', ' ')} failed: {e!r}")


class EntryIn(BaseModel):
    followed_plan: Optional[Literal["yes", "partly", "no"]] = None
    discipline: Optional[int] = Field(None, ge=1, le=5)
    emotions: List[str] = Field(default_factory=list, max_length=20)
    mistakes: List[str] = Field(default_factory=list, max_length=20)
    went_well: Optional[str] = Field(None, max_length=jr.MAX_TEXT)
    went_wrong: Optional[str] = Field(None, max_length=jr.MAX_TEXT)
    lessons: Optional[str] = Field(None, max_length=jr.MAX_TEXT)
    notes: Optional[str] = Field(None, max_length=jr.MAX_TEXT)


class TradeNoteIn(BaseModel):
    key: str = Field(..., max_length=80)
    section: Literal["dp", "ic", "gc", "ts", "ls", "pp", "zones", "futures"]
    day: str = Field(..., max_length=10)
    note: Optional[str] = Field(None, max_length=jr.MAX_NOTE)
    mistakes: List[str] = Field(default_factory=list, max_length=20)


class AiIn(BaseModel):
    provider: Provider = None
    model: Optional[str] = Field(None, max_length=120)


class ReviewIn(AiIn):
    days: Literal[7, 30, 90, 365] = 30


@router.get("/meta")
def get_meta(request: Request):
    return _run(jr.meta, _user(request))


@router.put("/trade-note")
def put_trade_note(request: Request, body: TradeNoteIn):
    note = _run(jr.save_trade_note, _user(request), body.key, body.section, body.day, body.note, body.mistakes)
    return {"key": body.key, "journal": note}


@router.delete("/reviews/{review_id}")
def delete_review(request: Request, review_id: int):
    return _run(jr.delete_review, _user(request), review_id)


@router.get("/{section}/day/{day}")
def get_day(request: Request, section: Section, day: str):
    return _run(jr.day_view, _user(request), section, day)


@router.put("/{section}/day/{day}")
def put_day(request: Request, section: Section, day: str, body: EntryIn):
    return _run(jr.save_entry, _user(request), section, day, body.model_dump())


@router.post("/{section}/day/{day}/analyse")
def analyse_day(request: Request, section: Section, day: str, body: AiIn = AiIn()):
    return _run(jr.analyse_day, _user(request), section, day, body.provider, body.model)


@router.get("/{section}/summary")
def get_summary(request: Request, section: Section, days: int = 30):     # 7 / 30 / 90 / 365 (checked in journal)
    return _run(jr.summary, _user(request), section, days)


@router.post("/{section}/review")
def post_review(request: Request, section: Section, body: ReviewIn = ReviewIn()):
    return _run(jr.review, _user(request), section, body.days, body.provider, body.model)
