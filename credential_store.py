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
  - Stored in a local file (`trading_data/credentials.enc`) outside the
    web-servable `reports/`/`charts/` directories.
  - The encryption key itself is stored in a separate local file
    (`trading_data/.keyfile`) - this is a convenience default for local/
    single-user deployment. For any multi-user or internet-exposed
    deployment, replace this with a proper secrets manager (e.g. a KMS,
    HashiCorp Vault, or at minimum an OS-keychain-backed store) and put
    the whole service behind authentication + HTTPS.
"""
import os
import json
from cryptography.fernet import Fernet, InvalidToken

TRADING_DATA_DIR = os.path.join(os.path.dirname(__file__), "trading_data")
os.makedirs(TRADING_DATA_DIR, exist_ok=True)

KEY_FILE = os.path.join(TRADING_DATA_DIR, ".keyfile")
CRED_FILE = os.path.join(TRADING_DATA_DIR, "credentials.enc")


def _get_or_create_key():
    if os.path.exists(KEY_FILE):
        with open(KEY_FILE, "rb") as f:
            return f.read()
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
    with open(CRED_FILE, "wb") as f:
        f.write(token)
    try:
        os.chmod(CRED_FILE, 0o600)
    except (OSError, NotImplementedError):
        pass


def load_credentials():
    """Returns dict {api_key, api_secret, environment} or None if not
    configured / cannot be decrypted (e.g. keyfile was rotated)."""
    if not os.path.exists(CRED_FILE):
        return None
    with open(CRED_FILE, "rb") as f:
        token = f.read()
    try:
        payload = _fernet().decrypt(token)
    except InvalidToken:
        return None
    return json.loads(payload.decode("utf-8"))


def clear_credentials():
    if os.path.exists(CRED_FILE):
        os.remove(CRED_FILE)


def credentials_status():
    """Safe-to-expose status: whether configured, which environment, and a
    masked preview of the key. NEVER includes the secret or the full key."""
    creds = load_credentials()
    if not creds:
        return {"configured": False, "environment": None, "api_key_preview": None}
    key = creds["api_key"]
    preview = f"{key[:4]}...{key[-4:]}" if len(key) > 8 else "****"
    return {"configured": True, "environment": creds["environment"], "api_key_preview": preview}
