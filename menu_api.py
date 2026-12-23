"""
Menu settings (Settings -> Menu on the frontend): which sidebar sections and pages are hidden or tagged
"In progress". One setup for every user.

  GET /menu   {sections: {id: state}, pages: {path: state}, updated_at, updated_by}   - any signed-in user
  PUT /menu   replace them (body: sections, pages)                                    - admin (auth middleware)

state is "hidden" or "progress"; a section or page shown as usual is left out. The section ids and page
paths are the frontend's own menu (Layout NAV_GROUPS): the server only stores them, so a new page needs no
backend change. What "hidden" means is the frontend's too: regular users don't see it in the menu and its
link takes them to a page they can see; admins still see it, faded. Stored in app_settings (name "menu").
"""
from typing import Dict, Literal

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import insert, select, update

import app_logger
import auth
import db
from db import app_settings

router = APIRouter(prefix="/menu", tags=["menu"])

NAME = "menu"
STATES = ("hidden", "progress")
State = Literal["hidden", "progress"]
MAX_ENTRIES = 300          # per kind; the menu has ~11 sections and ~45 pages
MAX_KEY = 120


class MenuIn(BaseModel):
    sections: Dict[str, State] = Field(default_factory=dict)
    pages: Dict[str, State] = Field(default_factory=dict)

    @field_validator("sections", "pages")
    @classmethod
    def _check_keys(cls, v):
        if len(v) > MAX_ENTRIES:
            raise ValueError(f"at most {MAX_ENTRIES} entries")
        for key in v:
            if not key.strip() or len(key) > MAX_KEY:
                raise ValueError(f"each id / page path must be 1 to {MAX_KEY} characters")
        return v


def _clean(d):
    """Only string keys with a known state (a hand-edited or older row can't break the menu)."""
    return {str(k): s for k, s in (d or {}).items() if s in STATES and str(k).strip()} if isinstance(d, dict) else {}


def get_menu():
    with db.begin() as conn:
        r = conn.execute(select(app_settings).where(app_settings.c.name == NAME)).first()
    v = dict(r.value or {}) if r is not None else {}
    return {"sections": _clean(v.get("sections")), "pages": _clean(v.get("pages")),
            "updated_at": r.updated_at if r is not None else None, "updated_by": v.get("by")}


def save_menu(sections, pages, by=None):
    value = {"sections": _clean(sections), "pages": _clean(pages), "by": by}
    with db.begin() as conn:
        n = conn.execute(update(app_settings).where(app_settings.c.name == NAME).values(
            value=value, updated_at=db.now_utc())).rowcount
        if not n:
            conn.execute(insert(app_settings).values(name=NAME, value=value, updated_at=db.now_utc()))
    return get_menu()


@router.get("", summary="Hidden and In progress menu sections / pages (any signed-in user)")
def read_menu():
    return get_menu()


@router.put("", summary="Replace the hidden and In progress menu sections / pages (admin)")
def write_menu(body: MenuIn, user: dict = Depends(auth.current_user)):
    out = save_menu(body.sections, body.pages, by=user.get("username"))
    both = list(out["sections"].values()) + list(out["pages"].values())
    app_logger.log_info("menu", f"User '{user.get('username')}' changed the menu: "
                                f"{both.count('hidden')} hidden, {both.count('progress')} in progress")
    return out
