"""
User management API (admin only - enforced by auth.authorize: /users is in
ADMIN_GET_PREFIXES and every write already needs the admin role).

    GET    /users                         list users
    POST   /users                         create {username, password, role}
    PATCH  /users/{id}                    change {role?, is_active?}
    POST   /users/{id}/reset-password     set {new_password}
    POST   /users/{id}/unlock             clear a failed-login lockout
    DELETE /users/{id}                    delete

Guard rails: an admin can't disable, demote or delete their own account,
and the last active admin can't be removed in any way - so the dashboard
can never lock itself out. Disabling, demoting, deleting or resetting a
password bumps the user's token_version, which signs them out everywhere
immediately.
"""
import re
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, Field
from sqlalchemy import func, select

import app_logger
import auth
import listing
import db
from db import users

router = APIRouter(prefix="/users", tags=["users (admin)"])

USERNAME_RE = re.compile(r"^[A-Za-z0-9._-]{3,64}$")


class UserCreate(BaseModel):
    username: str = Field(..., min_length=3, max_length=64)
    password: str = Field(..., min_length=8, max_length=200)
    role: Literal["admin", "viewer"] = "viewer"


class UserUpdate(BaseModel):
    role: Optional[Literal["admin", "viewer"]] = None
    is_active: Optional[bool] = None


class PasswordReset(BaseModel):
    new_password: str = Field(..., min_length=8, max_length=200)


def _out(r):
    now = db.now_utc()
    return {
        "id": r.id, "username": r.username, "role": r.role, "is_active": bool(r.is_active),
        "locked": bool(r.locked_until and r.locked_until > now), "locked_until": db.iso(r.locked_until),
        "failed_login_count": r.failed_login_count or 0,
        "last_login_at": db.iso(r.last_login_at), "created_at": db.iso(r.created_at),
        "updated_at": db.iso(r.updated_at),
    }


def _get(conn, user_id, lock=False):
    q = select(users).where(users.c.id == user_id)
    row = conn.execute(q.with_for_update() if lock else q).first()
    if row is None:
        raise HTTPException(status_code=404, detail="User not found.")
    return row


def _other_active_admins(conn, user_id):
    return conn.execute(select(func.count()).select_from(users).where(
        users.c.role == "admin", users.c.is_active.is_(True), users.c.id != user_id)).scalar_one()


@router.get("", summary="List users")
def list_users():
    with db.begin() as conn:
        rows = conn.execute(select(users).order_by(users.c.id)).all()
    return {"items": [_out(r) for r in rows]}


@router.get("/page", summary="List users (paged, sorted, filtered on the server)")
def users_page(p: listing.GridParams = Depends(listing.grid_params)):
    columns = {
        "id": listing.Col(users.c.id, "number"),
        "username": listing.Col(users.c.username),
        "role": listing.Col(users.c.role),
        "is_active": listing.Col(users.c.is_active, "bool"),
        "failed_login_count": listing.Col(users.c.failed_login_count, "number"),
        "last_login_at": listing.Col(users.c.last_login_at, "time"),
        "created_at": listing.Col(users.c.created_at, "time"),
    }
    bar = {"role": lambda v: users.c.role == v,
           "status": lambda v: users.c.is_active.is_(v == "active")}
    if not p.sort:
        p.sort, p.order = "id", "asc"
    return listing.query_table(users, p, columns, search=("username",), bar=bar, default_sort="id", row=_out)


@router.post("", status_code=201, summary="Create a user")
def create_user(body: UserCreate, me: dict = Depends(auth.current_user)):
    username = body.username.strip()
    if not USERNAME_RE.match(username):
        raise HTTPException(status_code=400, detail="Username: 3-64 characters, letters, digits, '.', '_' or '-'.")
    try:
        auth.create_user(username, body.password, body.role)
    except ValueError as e:
        status = 409 if "already exists" in str(e) else 400
        raise HTTPException(status_code=status, detail=str(e)) from e
    app_logger.log_info("users", f"{me['username']} created user '{username}' ({body.role})")
    with db.begin() as conn:
        return _out(conn.execute(select(users).where(users.c.username == username)).first())


@router.patch("/{user_id}", summary="Change a user's role and/or enabled status")
def update_user(user_id: int, body: UserUpdate, me: dict = Depends(auth.current_user)):
    if body.role is None and body.is_active is None:
        raise HTTPException(status_code=400, detail="Nothing to change.")
    with db.begin() as conn:
        row = _get(conn, user_id, lock=True)
        removes_admin = row.role == "admin" and row.is_active and (
            body.role == "viewer" or body.is_active is False)
        if row.id == me["id"] and removes_admin:
            raise HTTPException(status_code=400, detail="You can't disable or demote your own account.")
        if removes_admin and _other_active_admins(conn, row.id) == 0:
            raise HTTPException(status_code=400, detail="This is the last active admin - keep at least one.")
        values = {"updated_at": db.now_utc()}
        if body.role is not None and body.role != row.role:
            values["role"] = body.role
        if body.is_active is not None and body.is_active != bool(row.is_active):
            values["is_active"] = body.is_active
        if len(values) > 1:
            values["token_version"] = users.c.token_version + 1  # new role/status applies immediately
            conn.execute(users.update().where(users.c.id == row.id).values(**values))
        out = _out(_get(conn, row.id))
    changes = {k: v for k, v in body.model_dump().items() if v is not None}
    app_logger.log_info("users", f"{me['username']} updated user '{row.username}': {changes}")
    return out


@router.post("/{user_id}/reset-password", summary="Set a new password for a user (signs them out)")
def reset_password(user_id: int, body: PasswordReset, me: dict = Depends(auth.current_user)):
    with db.begin() as conn:
        row = _get(conn, user_id)
    if row.id == me["id"]:
        raise HTTPException(status_code=400, detail="Use Change password for your own account.")
    try:
        auth.set_password(row.username, body.new_password)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    app_logger.log_info("users", f"{me['username']} reset the password of '{row.username}'")
    with db.begin() as conn:
        return _out(_get(conn, row.id))


@router.post("/{user_id}/unlock", summary="Clear a failed-login lockout")
def unlock_user(user_id: int, me: dict = Depends(auth.current_user)):
    with db.begin() as conn:
        row = _get(conn, user_id)
        conn.execute(users.update().where(users.c.id == row.id).values(
            failed_login_count=0, locked_until=None, updated_at=db.now_utc()))
        out = _out(_get(conn, row.id))
    app_logger.log_info("users", f"{me['username']} unlocked '{row.username}'")
    return out


@router.delete("/{user_id}", status_code=204, summary="Delete a user")
def delete_user(user_id: int, me: dict = Depends(auth.current_user)):
    with db.begin() as conn:
        row = _get(conn, user_id, lock=True)
        if row.id == me["id"]:
            raise HTTPException(status_code=400, detail="You can't delete your own account.")
        if row.role == "admin" and row.is_active and _other_active_admins(conn, row.id) == 0:
            raise HTTPException(status_code=400, detail="This is the last active admin - keep at least one.")
        conn.execute(users.delete().where(users.c.id == row.id))
    app_logger.log_warning("users", f"{me['username']} deleted user '{row.username}'")
    return Response(status_code=204)
