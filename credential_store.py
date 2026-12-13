"""
Encrypted Credential Store
===========================
Stores the user's Delta Exchange API key + secret ENCRYPTED AT REST using a
locally-generated Fernet symmetric key (cryptography.fernet). Credentials
are:
  - Never logged (the API layer never prints/returns the secret or key).
  - Never returned in full via any API response - status endpoints only
    ever reveal whether credentials are configured, plus a masked preview
    of the key (first 4 + last 4 characters) for the user to visually
    confirm they saved the right key.
  - Stored in the broker_credentials table (db.py), as a Fernet token.
  - The encryption key is NOT in the database: it comes from the
    CREDENTIALS_KEY environment variable (root-only /etc/trading-api.env on
    the server). A database dump alone therefore can't reveal the secret.
    Without CREDENTIALS_KEY (local development) a key file
    trading_data/.keyfile is generated and used instead.
"""
import json
import os

from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import select

import db
from db import broker_credentials

KEY_FILE = os.path.join(db.TRADING_DATA_DIR, ".keyfile")


def _get_or_create_key():
    env_key = os.environ.get("CREDENTIALS_KEY", "").strip()
    if env_key:
        return env_key.encode()
    os.makedirs(db.TRADING_DATA_DIR, exist_ok=True)
    if os.path.exists(KEY_FILE):
        with open(KEY_FILE, "rb") as f:
            return f.read().strip()
    key = Fernet.generate_key()
    with open(KEY_FILE, "wb") as f:
        f.write(key)
    try:
        os.chmod(KEY_FILE, 0o600)  # restrict to owner read/write where the OS supports it
    except (OSError, NotImplementedError):
        pass  # best-effort on platforms (e.g. some Windows configs) without POSIX chmod semantics
    return key


def _fernet():
    return Fernet(_get_or_create_key())


def save_credentials(api_key, api_secret, environment="testnet"):
    """environment: 'testnet' or 'production'. Defaults the caller is
    expected to pass explicitly; this module does not itself default to
    production to avoid silently pointing a stray call at real money."""
    if environment not in ("testnet", "production"):
        raise ValueError("environment must be 'testnet' or 'production'")
    if not api_key or not api_secret:
        raise ValueError("api_key and api_secret must both be non-empty")

    payload = json.dumps({
        "api_key": api_key,
        "api_secret": api_secret,
        "environment": environment,
    }).encode("utf-8")
    token = _fernet().encrypt(payload)
    with db.begin() as conn:
        done = conn.execute(broker_credentials.update().where(broker_credentials.c.id == 1)
                            .values(environment=environment, ciphertext=token, updated_at=db.now_utc())).rowcount
        if not done:
            conn.execute(broker_credentials.insert().values(id=1, environment=environment, ciphertext=token))


def load_credentials():
    """Returns dict {api_key, api_secret, environment} or None if not
    configured / cannot be decrypted (e.g. the key was rotated)."""
    with db.begin() as conn:
        token = conn.execute(select(broker_credentials.c.ciphertext)
                             .where(broker_credentials.c.id == 1)).scalar()
    if not token:
        return None
    try:
        payload = _fernet().decrypt(bytes(token))
    except InvalidToken:
        return None
    return json.loads(payload.decode("utf-8"))


def clear_credentials():
    with db.begin() as conn:
        conn.execute(broker_credentials.delete())


def credentials_status():
    """Safe-to-expose status: whether configured, which environment, and a
    masked preview of the key. NEVER includes the secret or the full key."""
    creds = load_credentials()
    if not creds:
        return {"configured": False, "environment": None, "api_key_preview": None}
    key = creds["api_key"]
    preview = f"{key[:4]}...{key[-4:]}" if len(key) > 8 else "****"
    return {"configured": True, "environment": creds["environment"], "api_key_preview": preview}
