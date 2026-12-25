"""
Authentication & authorization
==============================
Authentication: OAuth2 password flow. POST /auth/login takes form fields
`username` + `password`, checks the bcrypt hash in the users table and
returns a signed JWT access token:

    {"access_token": "<jwt>", "token_type": "bearer", "expires_in": 28800, "user": {...}}

Every other API call sends it as  Authorization: Bearer <jwt>.

JWT: HS256, signed with JWT_SECRET (env). Claims: sub (user id), username,
role, ver (users.token_version), iss, aud, iat, nbf, exp, jti. A token is
accepted only if the signature, issuer, audience and expiry check out AND
the user still exists, is active, and its token_version still matches -
changing the password (or bumping token_version) revokes every older token.

Authorization (applied to every route by api.py):
  - public:          GET /health, POST /auth/login, API docs
  - any signed-in user (role viewer or admin): all GET endpoints,
                     GET /auth/me, POST /auth/change-password, and every
                     /journal/ call (each user's own, private trading journal)
  - admin only:      every other POST/PUT/PATCH/DELETE, GET /logs and GET /users

Brute-force protection: 5 wrong passwords lock the account for 15 minutes
(nginx additionally rate-limits /auth/login per IP).
"""
import logging
import os
import secrets
import uuid
from datetime import timedelta

import bcrypt
import jwt
from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.security import OAuth2PasswordBearer, OAuth2PasswordRequestForm
from pydantic import BaseModel, Field
from sqlalchemy import select

import app_logger
import db
from db import users

log = logging.getLogger("auth")

JWT_ALGORITHM = "HS256"
JWT_ISSUER = "trading-api"
JWT_AUDIENCE = "trading-dashboard"
JWT_EXPIRE_MINUTES = int(os.environ.get("JWT_EXPIRE_MINUTES", "480"))  # 8 hours
MAX_FAILED_LOGINS = 5
LOCKOUT_MINUTES = 15
ROLES = ("admin", "viewer")

_secret = os.environ.get("JWT_SECRET", "").strip()
JWT_SECRET_IS_EPHEMERAL = not _secret
if JWT_SECRET_IS_EPHEMERAL:
    # Local development only: tokens die with the process. api.py logs a
    # warning at startup; production sets JWT_SECRET in /etc/trading-api.env.
    _secret = secrets.token_urlsafe(48)
JWT_SECRET = _secret

PUBLIC_PATHS = {"/health", "/auth/login", "/docs", "/docs/oauth2-redirect", "/redoc", "/openapi.json", "/"}
# non-GET, but allowed for any signed-in user (/reports/closed-trades/pdf only renders the rows it is sent)
SELF_SERVICE_PATHS = {"/auth/change-password", "/reports/closed-trades/pdf"}
SELF_SERVICE_PREFIXES = ("/journal/",)            # the same: journal.py only ever touches the caller's own rows
ADMIN_GET_PREFIXES = ("/logs", "/users", "/ai/", "/alerts/")
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="auth/login", auto_error=False)

# Used to spend the same bcrypt time when the username doesn't exist, so the
# response time doesn't reveal which usernames are valid.
_DUMMY_HASH = bcrypt.hashpw(b"not-a-real-password", bcrypt.gensalt())


# ---------------------------------------------------------------- passwords
def validate_password_strength(password):
    """At least 8 characters with upper- and lower-case letters, a digit and a
    symbol; at most 72 bytes (bcrypt's input limit)."""
    problems = []
    if len(password) < 8:
        problems.append("at least 8 characters")
    if len(password.encode("utf-8")) > 72:
        problems.append("at most 72 bytes")
    if not any(c.islower() for c in password):
        problems.append("a lower-case letter")
    if not any(c.isupper() for c in password):
        problems.append("an upper-case letter")
    if not any(c.isdigit() for c in password):
        problems.append("a digit")
    if not any(not c.isalnum() for c in password):
        problems.append("a symbol")
    if problems:
        raise ValueError("Password needs " + ", ".join(problems) + ".")


def hash_password(password):
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt(rounds=12)).decode("ascii")


def verify_password(password, password_hash):
    try:
        return bcrypt.checkpw(password.encode("utf-8")[:72], password_hash.encode("ascii"))
    except ValueError:
        return False


# ---------------------------------------------------------------- users
def _public_user(row):
    return {"id": row.id, "username": row.username, "role": row.role}


def get_user_by_username(username):
    with db.begin() as conn:
        return conn.execute(select(users).where(users.c.username == username)).first()


def create_user(username, password, role="viewer"):
    if role not in ROLES:
        raise ValueError(f"role must be one of {ROLES}")
    username = username.strip()
    if not username or len(username) > 64:
        raise ValueError("username must be 1-64 characters")
    validate_password_strength(password)
    with db.begin() as conn:
        if conn.execute(select(users.c.id).where(users.c.username == username)).first():
            raise ValueError(f"user {username!r} already exists")
        conn.execute(users.insert().values(username=username, password_hash=hash_password(password),
                                           role=role, is_active=True, token_version=0))


def set_password(username, new_password):
    """Sets a new password and revokes every token issued before."""
    validate_password_strength(new_password)
    with db.begin() as conn:
        done = conn.execute(users.update().where(users.c.username == username).values(
            password_hash=hash_password(new_password), token_version=users.c.token_version + 1,
            failed_login_count=0, locked_until=None, updated_at=db.now_utc())).rowcount
    if not done:
        raise ValueError(f"user {username!r} not found")


def set_active(username, active):
    with db.begin() as conn:
        done = conn.execute(users.update().where(users.c.username == username).values(
            is_active=bool(active), token_version=users.c.token_version + 1, updated_at=db.now_utc())).rowcount
    if not done:
        raise ValueError(f"user {username!r} not found")


def list_users():
    with db.begin() as conn:
        rows = conn.execute(select(users).order_by(users.c.id)).all()
    return [{"id": r.id, "username": r.username, "role": r.role, "is_active": bool(r.is_active),
             "last_login_at": db.iso(r.last_login_at), "created_at": db.iso(r.created_at)} for r in rows]


def authenticate(username, password):
    """Returns the user row, or raises HTTPException 401/423."""
    row = get_user_by_username(username)
    now = db.now_utc()
    if row is None:
        bcrypt.checkpw(password.encode("utf-8")[:72], _DUMMY_HASH)
        raise _bad_credentials()
    if row.locked_until and row.locked_until > now:
        raise HTTPException(status_code=423, detail="Too many failed attempts. Try again later.")
    if not verify_password(password, row.password_hash) or not row.is_active:
        failed = (row.failed_login_count or 0) + 1
        values = {"failed_login_count": failed}
        if failed >= MAX_FAILED_LOGINS:
            values = {"failed_login_count": 0, "locked_until": now + timedelta(minutes=LOCKOUT_MINUTES)}
            app_logger.log_warning("auth", f"Account '{username}' locked after {MAX_FAILED_LOGINS} failed logins")
        with db.begin() as conn:
            conn.execute(users.update().where(users.c.id == row.id).values(**values))
        raise _bad_credentials()
    with db.begin() as conn:
        conn.execute(users.update().where(users.c.id == row.id).values(
            failed_login_count=0, locked_until=None, last_login_at=now))
    return row


def _bad_credentials():
    return HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Incorrect username or password.",
                         headers={"WWW-Authenticate": "Bearer"})


# ---------------------------------------------------------------- tokens
def create_access_token(row):
    now = db.now_utc()
    claims = {
        "sub": str(row.id), "username": row.username, "role": row.role, "ver": row.token_version,
        "iss": JWT_ISSUER, "aud": JWT_AUDIENCE, "iat": now, "nbf": now,
        "exp": now + timedelta(minutes=JWT_EXPIRE_MINUTES), "jti": uuid.uuid4().hex,
    }
    return jwt.encode(claims, JWT_SECRET, algorithm=JWT_ALGORITHM)


def _unauthorized(detail="Not authenticated. Please sign in."):
    return HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=detail,
                         headers={"WWW-Authenticate": "Bearer"})


def user_from_token(token):
    """Validates the JWT and the user behind it; returns the public user dict."""
    if not token:
        raise _unauthorized()
    try:
        claims = jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGORITHM], audience=JWT_AUDIENCE,
                            issuer=JWT_ISSUER, options={"require": ["exp", "iat", "sub", "ver"]})
    except jwt.ExpiredSignatureError:
        raise _unauthorized("Session expired. Please sign in again.")
    except jwt.InvalidTokenError:
        raise _unauthorized("Invalid token. Please sign in again.")
    with db.begin() as conn:
        row = conn.execute(select(users).where(users.c.id == int(claims["sub"]))).first()
    if row is None or not row.is_active or row.token_version != claims.get("ver"):
        raise _unauthorized("Session is no longer valid. Please sign in again.")
    return _public_user(row)


# ---------------------------------------------------------------- FastAPI glue
async def authorize(request: Request, token: str = Depends(oauth2_scheme)):
    """App-wide dependency (see api.py): enforces the access rules above."""
    path = request.url.path
    if request.method == "OPTIONS" or path in PUBLIC_PATHS:
        return None
    user = user_from_token(token)
    needs_admin = (
        (request.method not in SAFE_METHODS and path not in SELF_SERVICE_PATHS
         and not path.startswith(SELF_SERVICE_PREFIXES))
        or (request.method == "GET" and path.startswith(ADMIN_GET_PREFIXES))
    )
    if needs_admin and user["role"] != "admin":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Admin role required for this action.")
    request.state.user = user
    return user


def current_user(request: Request):
    return request.state.user


router = APIRouter(prefix="/auth", tags=["auth"])


class TokenOut(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_in: int
    user: dict


class ChangePasswordIn(BaseModel):
    current_password: str = Field(..., min_length=1, max_length=200)
    new_password: str = Field(..., min_length=8, max_length=200)


@router.post("/login", response_model=TokenOut, summary="Sign in (OAuth2 password flow) and get a JWT")
def login(form: OAuth2PasswordRequestForm = Depends()):
    row = authenticate(form.username.strip(), form.password)
    app_logger.log_info("auth", f"User '{row.username}' signed in")
    return {"access_token": create_access_token(row), "token_type": "bearer",
            "expires_in": JWT_EXPIRE_MINUTES * 60, "user": _public_user(row)}


@router.get("/me", summary="The signed-in user")
def me(user: dict = Depends(current_user)):
    return user


@router.post("/change-password", response_model=TokenOut,
             summary="Change your password (signs out every other session; returns a fresh token)")
def change_password(body: ChangePasswordIn, user: dict = Depends(current_user)):
    row = get_user_by_username(user["username"])
    if row is None or not verify_password(body.current_password, row.password_hash):
        raise HTTPException(status_code=400, detail="Current password is incorrect.")
    try:
        set_password(row.username, body.new_password)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    app_logger.log_info("auth", f"User '{row.username}' changed their password")
    row = get_user_by_username(row.username)
    return {"access_token": create_access_token(row), "token_type": "bearer",
            "expires_in": JWT_EXPIRE_MINUTES * 60, "user": _public_user(row)}
