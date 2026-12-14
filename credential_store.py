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
  - Stored in the broker_credentials table (db.py), as ONE Fernet token
    holding a separate key per Delta environment plus which one is active:
        {"active": "testnet", "keys": {"testnet": {"api_key", "api_secret"},
                                      "production": {"api_key", "api_secret"}}}
    Saving a key for one environment never touches the other; switching the
    active environment (set_active_environment) uses the key saved for it.
    The row's `environment` column mirrors the active environment.
    The old single-key payload {"api_key","api_secret","environment"} is
    still read (as that environment's key, active).
  - The encryption key is NOT in the database: it comes from the
    CREDENTIALS_KEY environment variable (root-only /etc/trading-api.env on
    the server). A database dump alone therefore can't reveal the secret.
    Without CREDENTIALS_KEY (local development) a key file
    trading_data/.keyfile is generated and used instead.
  - Key rotation: CREDENTIALS_KEY may hold several comma-separated keys,
    newest first ("new,old"). Encryption always uses the first; any of them
    can decrypt. `python credential_store.py rotate` re-encrypts the stored
    credentials with the first key, after which the old key can be removed.
  - Fernet = AES-128-CBC + HMAC-SHA256 (authenticated: any tampering with
    the stored ciphertext makes decryption fail instead of returning junk).
"""
import json
import os

import sys

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from sqlalchemy import select

import db
from db import broker_credentials

KEY_FILE = os.path.join(db.TRADING_DATA_DIR, ".keyfile")


def _get_keys():
    env_keys = [k.strip() for k in os.environ.get("CREDENTIALS_KEY", "").split(",") if k.strip()]
    if env_keys:
        return [k.encode() for k in env_keys]
    return [_get_or_create_key()]


def _get_or_create_key():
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
    return MultiFernet([Fernet(k) for k in _get_keys()])


ENVIRONMENTS = ("testnet", "production")


def _check_env(environment):
    if environment not in ENVIRONMENTS:
        raise ValueError("environment must be 'testnet' or 'production'")


def _decode(token):
    """Stored token -> {"active", "keys"}; None if it can't be decrypted."""
    try:
        data = json.loads(_fernet().decrypt(bytes(token)).decode("utf-8"))
    except InvalidToken:
        return None
    if "keys" not in data:       # pre-2026-12-14 single-key payload
        env = data.get("environment") or "testnet"
        data = {"active": env, "keys": {env: {"api_key": data["api_key"], "api_secret": data["api_secret"]}}}
    return data


def _read_store(conn, lock=False):
    q = select(broker_credentials.c.ciphertext).where(broker_credentials.c.id == 1)
    token = conn.execute(q.with_for_update() if lock else q).scalar()
    return _decode(token) if token else None


def _write_store(conn, store):
    if not store["keys"]:
        conn.execute(broker_credentials.delete())
        return
    token = _fernet().encrypt(json.dumps(store).encode("utf-8"))
    values = {"environment": store["active"], "ciphertext": token, "updated_at": db.now_utc()}
    if not conn.execute(broker_credentials.update().where(broker_credentials.c.id == 1).values(**values)).rowcount:
        conn.execute(broker_credentials.insert().values(id=1, **values))


def _load_store():
    with db.begin() as conn:
        return _read_store(conn)


def save_credentials(api_key, api_secret, environment="testnet", activate=None):
    """Saves the key for ONE environment ('testnet' or 'production'); the
    other environment's key is kept. activate: True/False, or None = only if
    no environment is active yet (so saving a key never silently moves live
    trading to the other exchange). Returns the active environment."""
    _check_env(environment)
    if not api_key or not api_secret:
        raise ValueError("api_key and api_secret must both be non-empty")
    with db.begin() as conn:
        store = _read_store(conn, lock=True) or {"active": None, "keys": {}}
        store["keys"][environment] = {"api_key": api_key, "api_secret": api_secret}
        if activate or (activate is None and store.get("active") not in store["keys"]):
            store["active"] = environment
        _write_store(conn, store)
        return store["active"]


def set_active_environment(environment):
    """Makes the key saved for `environment` the one every broker call uses."""
    _check_env(environment)
    with db.begin() as conn:
        store = _read_store(conn, lock=True)
        if not store or environment not in store["keys"]:
            raise ValueError(f"No {environment} key is saved - save one first.")
        store["active"] = environment
        _write_store(conn, store)


def load_credentials():
    """The ACTIVE environment's {api_key, api_secret, environment}, or None
    if none is saved / it cannot be decrypted (e.g. the key was rotated)."""
    store = _load_store()
    if not store or store.get("active") not in store["keys"]:
        return None
    env = store["active"]
    return {**store["keys"][env], "environment": env}


def clear_credentials(environment=None):
    """Erases one environment's key (environment given) or all keys. The
    active environment stays where it is, so erasing its key leaves no key
    in use rather than switching exchanges."""
    with db.begin() as conn:
        if environment is None:
            conn.execute(broker_credentials.delete())
            return
        _check_env(environment)
        store = _read_store(conn, lock=True)
        if store and store["keys"].pop(environment, None) is not None:
            _write_store(conn, store)


def _preview(key):
    return f"{key[:4]}...{key[-4:]}" if len(key) > 8 else "****"


def credentials_status():
    """Safe-to-expose status: the active environment, whether it has a key,
    a masked preview of each saved key. NEVER includes a secret or full key."""
    store = _load_store() or {"active": None, "keys": {}}
    active = store.get("active")
    envs = {env: {"configured": env in store["keys"],
                  "api_key_preview": _preview(store["keys"][env]["api_key"]) if env in store["keys"] else None}
            for env in ENVIRONMENTS}
    on = envs.get(active) or {"configured": False, "api_key_preview": None}
    return {"configured": on["configured"], "environment": active,
            "api_key_preview": on["api_key_preview"], "environments": envs}


def rotate():
    """Re-encrypts the stored credentials with the newest key. Returns True
    if there was something to rotate."""
    with db.begin() as conn:
        token = conn.execute(select(broker_credentials.c.ciphertext).where(broker_credentials.c.id == 1)
                             .with_for_update()).scalar()
        if not token:
            return False
        new_token = _fernet().rotate(bytes(token))
        conn.execute(broker_credentials.update().where(broker_credentials.c.id == 1)
                     .values(ciphertext=new_token, updated_at=db.now_utc()))
    return True


if __name__ == "__main__":
    if sys.argv[1:] == ["rotate"]:
        print("Re-encrypted with the newest key." if rotate() else "No stored credentials.")
    elif sys.argv[1:] == ["newkey"]:
        print(Fernet.generate_key().decode())
    else:
        print("usage: python credential_store.py rotate | newkey")
