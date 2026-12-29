"""
Trade controls for Daily Premium (dp_trades), Iron Condor (ic_trades), Gold condor (gc_trades), Twin spreads
(ts_trades) and Ladder spreads (ls_trades, paper only) trades
===============================================================================================================
  - Close part of a trade: the sold legs, the bought legs, or all of it. After a one-side close the trade
    stays open with the other legs; its P&L counts what was closed plus what is still open.
  - Levels on the coin price (perp mark): stop-loss / target above or below, and a trailing stop that follows
    the price by a $ distance. Checked every few seconds; the whole trade is closed when one is hit.
  - Daily Premium default stop-loss (every DP strategy, setting default_sl_atr): the farther of the option chain's
    stop and the sold strike +/- 1 x ATR(14) of 1-hour candles (Overnight 4 x, 21:30 trend 2 x; dp_stop), worked
    out at every 5-minute bar and kept as rules["default_sl"]; the trade's own stop-loss on that side replaces it. Twin spreads
    and Ladder spreads trades have the same stop, with their own default_sl_atr setting (not Ladder's late spreads:
    those are held to settlement).
  - AI suggestion of those levels from the candles of a timeframe (Claude, OpenAI or a custom OpenAI-compatible
    API set up from a pasted curl command, picked on the AI page).
    The AI only suggests: the levels are used once the user applies them.
  - One e-mail per trade the first time its open loss reaches the threshold (Gmail SMTP, app password).

Secrets (AI keys, the Gmail app password) are Fernet-encrypted with the credential_store key and never
returned: the API shows them masked (first 4 + last 4 characters).
"""
import json
import re
import shlex
import smtplib
import threading
import time
import traceback
from datetime import datetime, timezone
from email.message import EmailMessage
from urllib.parse import urlsplit, urlunsplit

import requests
from sqlalchemy import insert, select, update

import app_logger
import credential_store as cs
import daily_premium as dp
import daily_premium_bt as bt
import daily_premium_overnight as ov
import daily_premium_trend21 as t21
import db
import dp_stop
import gold_condor_paper as gcp
import iron_condor_paper as icp
import live_options as lopt
import options_market as om
import options_trading as ot
import risk_manager as rm
import ladder_spreads as ls
import ladder_spreads_bt as lsbt
import twin_spreads as ts
import twin_spreads_bt as tsbt
from delta_broker import DeltaBrokerError
from db import app_settings, dp_trades, ls_trades, option_positions, trade_controls, ts_trades

KINDS = ("dp", "ic", "gc", "ts", "ls")
SPREADS = {"ts": (ts, tsbt, ts_trades, "Twin spreads"),      # the same-day credit spread sections: module, rules, table
           "ls": (ls, lsbt, ls_trades, "Ladder spreads")}
# The condor kinds: one paper section each (same engine, own trades table).
CONDORS = {"ic": icp.SECTION, "gc": gcp.SECTION}
SIDES = ("sell", "buy", "all")
TIMEFRAMES = tuple(om.CANDLE_RES)            # 15m 1h 4h 1d
LEVEL_KEYS = ("sl_above", "sl_below", "tp_above", "tp_below")
RULES_SECONDS = 5                            # how often the levels are checked
LOSS_SECONDS = 30                            # how often the open loss is checked for the e-mail
EMAIL_RETRY_SECONDS = 600                    # after a failed e-mail, try that trade again this much later

PROVIDERS = ("anthropic", "openai", "custom")
DEFAULT_MODELS = {"anthropic": "claude-opus-5-5", "openai": "", "custom": ""}
# Every Claude model the API serves, newest first in each family. The picker always shows all of them (a model
# the key may not use answers the test with an error); models the account lists that are not here are added.
# Mythos models are open to verified organizations only; claude-opus-4-5 retires on 2027-01-22.
ANTHROPIC_MODELS = [
    "claude-fable-5-2", "claude-fable-5-1", "claude-fable-5",
    "claude-opus-5-5", "claude-opus-5", "claude-opus-4-8", "claude-opus-4-7", "claude-opus-4-6", "claude-opus-4-5",
    "claude-sonnet-5-5", "claude-sonnet-5", "claude-sonnet-4-6",
    "claude-haiku-5-5", "claude-haiku-4-5",
    "claude-mythos-5-2", "claude-mythos-5-1", "claude-mythos-5",
]
# Server-side refusal fallback (beta) is offered on these models only.
FALLBACK_MODELS = {"claude-fable-5-2", "claude-fable-5-1", "claude-opus-5-5", "claude-opus-5", "claude-sonnet-5-5"}
EMAIL_DEFAULTS = {"enabled": False, "gmail": "", "to": "", "threshold_usd": 50.0}


class ControlError(ValueError):
    """Bad request: the API returns its message as a 400 / 409."""


# ---------------------------------------------------------------- settings store (app_settings)
def _now():
    return datetime.now(timezone.utc)


def _load_setting(name):
    """(value dict, secrets dict) - secrets decrypted."""
    with db.begin() as conn:
        r = conn.execute(select(app_settings).where(app_settings.c.name == name)).first()
    if r is None:
        return {}, {}
    secrets = {}
    if r.secret:
        try:
            secrets = json.loads(cs._fernet().decrypt(r.secret.encode()).decode())
        except Exception:
            app_logger.log_error("trade_controls", f"Saved secrets of '{name}' cannot be decrypted (key changed?)")
    return dict(r.value or {}), secrets


def _store_setting(name, value, secrets):
    token = cs._fernet().encrypt(json.dumps(secrets).encode()).decode() if secrets else None
    with db.begin() as conn:
        n = conn.execute(update(app_settings).where(app_settings.c.name == name).values(
            value=value, secret=token, updated_at=db.now_utc())).rowcount
        if not n:
            conn.execute(insert(app_settings).values(name=name, value=value, secret=token, updated_at=db.now_utc()))


def _mask(secret):
    return {"set": bool(secret), "preview": cs._preview(secret) if secret else None}


# ---------------------------------------------------------------- AI settings
def ai_settings(with_keys=False):
    v, sec = _load_setting("ai")
    models = {**DEFAULT_MODELS, **(v.get("models") or {})}
    cfg = v.get("custom")
    out = {"provider": v.get("provider") if v.get("provider") in PROVIDERS else "anthropic", "models": models,
           "keys": {p: _mask(sec.get(p)) for p in PROVIDERS},
           # The custom provider read from the pasted curl (its extra header values stay with the secrets).
           "custom": {**cfg, "headers": sorted((sec.get("custom_headers") or {}).keys())} if cfg else None}
    if with_keys:
        out["_secrets"] = sec
    return out


def save_ai_settings(provider=None, models=None, keys=None, clear=None, curl=None):
    v, sec = _load_setting("ai")
    if (curl or "").strip():
        # A new curl replaces the custom provider: endpoint, headers, extra body fields; its model and a key
        # written in it are taken too, unless a key is typed in the key box of the same request.
        cfg, ckey = parse_curl(curl)
        sec["custom_headers"] = cfg.pop("headers")
        v["custom"] = cfg
        if ckey and not ((keys or {}).get("custom") or "").strip():
            sec["custom"] = ckey
        if cfg["model"]:
            models = {**(models or {}), "custom": cfg["model"]}
    if provider is not None:
        if provider not in PROVIDERS:
            raise ControlError(f"provider must be one of {list(PROVIDERS)}")
        if provider == "custom" and not v.get("custom"):
            raise ControlError("Paste the custom provider's curl command first.")
        v["provider"] = provider
    if models:
        cur = {**DEFAULT_MODELS, **(v.get("models") or {})}
        for p, m in models.items():
            if p not in PROVIDERS:
                raise ControlError(f"Unknown provider '{p}'")
            cur[p] = (m or "").strip()[:80]
        v["models"] = cur
    for p, k in (keys or {}).items():
        if p not in PROVIDERS:
            raise ControlError(f"Unknown provider '{p}'")
        k = (k or "").strip()
        if k:
            if len(k) < (8 if p == "custom" else 20) or any(c.isspace() for c in k):
                raise ControlError(f"That does not look like a {p} API key.")
            sec[p] = k
    for p in clear or []:
        sec.pop(p, None)
    _store_setting("ai", v, sec)
    return ai_settings()


def _key_and_model(provider=None, model=None, key=None):
    """Provider, key and model to call: the saved ones unless given. A key given here is used once, never stored."""
    s = ai_settings(with_keys=True)
    provider = provider or s["provider"]
    if provider not in PROVIDERS:
        raise ControlError(f"provider must be one of {list(PROVIDERS)}")
    key = (key or "").strip() or s["_secrets"].get(provider)
    if not key:
        raise ControlError(f"No {provider} API key saved - add it on the AI settings page.")
    model = (model or s["models"].get(provider) or "").strip()
    if not model:
        raise ControlError(f"Pick a {provider} model on the AI settings page.")
    return provider, key, model


def list_models(provider):
    """Model ids for the picker: live from the provider when a key is saved, else a short default list."""
    if provider not in PROVIDERS:
        raise ControlError(f"provider must be one of {list(PROVIDERS)}")
    key = ai_settings(with_keys=True)["_secrets"].get(provider)
    if provider == "anthropic":
        if not key:
            return {"models": ANTHROPIC_MODELS, "live": False, "account": []}
        client = _anthropic_client(key, timeout=30)
        try:
            ids = [m.id for m in client.models.list()]
        except Exception as e:
            # The full list still shows, so a model can be picked and tested; the error says why the account list failed.
            return {"models": ANTHROPIC_MODELS, "live": False, "account": [], "error": _anthropic_error(e)}
        return {"models": ANTHROPIC_MODELS + [m for m in ids if m not in ANTHROPIC_MODELS], "live": True, "account": ids}
    if provider == "custom":
        return _custom_models(key)
    if not key:
        return {"models": [], "live": False}
    r = requests.get("https://api.openai.com/v1/models", headers={"Authorization": f"Bearer {key}"}, timeout=30)
    if r.status_code != 200:
        raise ControlError(_openai_error(r))
    ids = sorted((m["id"] for m in r.json().get("data") or []
                  if m["id"].startswith(("gpt-", "o1", "o3", "o4", "chatgpt-"))
                  and not any(x in m["id"] for x in ("audio", "realtime", "transcribe", "tts", "image", "search"))),
                 reverse=True)
    return {"models": ids, "live": True}


# ---------------------------------------------------------------- custom provider (pasted curl)
# Any OpenAI-compatible chat-completions API (FreeModel, OpenRouter, Groq, a self-hosted server...): the admin
# pastes the curl the provider documents and the endpoint, model, auth header and extra headers are read from it.
# A key written in the curl is taken out and stored encrypted with the other keys; a placeholder such as
# $FREEMODEL_API_KEY means the key comes from the key box.
_CURL_VALUE_FLAGS = {
    "-H", "--header", "-d", "--data", "--data-raw", "--data-binary", "--data-ascii", "--json", "-X", "--request",
    "--url", "-u", "--user", "-o", "--output", "-m", "--max-time", "--connect-timeout", "-A", "--user-agent",
    "-e", "--referer", "-x", "--proxy", "-b", "--cookie", "-w", "--write-out", "--retry",
}
_CURL_BODY_FLAGS = {"-d", "--data", "--data-raw", "--data-binary", "--data-ascii", "--json"}
_AUTH_HEADERS = {"authorization", "x-api-key", "api-key"}
_SKIP_HEADERS = {"content-type", "accept", "content-length", "host", "user-agent"}
# Body fields of the pasted curl that each call sets itself; other plain values (temperature, max_tokens...) are kept.
_SKIP_BODY = {"model", "messages", "stream", "stream_options", "response_format", "tools", "tool_choice", "n"}
_BLOCKED_HOSTS = {"169.254.169.254", "metadata.google.internal", "metadata"}   # cloud instance metadata


def _placeholder(v):
    """True for '$FREEMODEL_API_KEY', '<your key>', 'YOUR_API_KEY', 'sk-...': not a real value."""
    v = v.strip()
    return (not v or v[0] in "$%<{[" or v.endswith((">", "}")) or "..." in v or "…" in v
            or re.search(r"api[_-]?key|your[_ -]|^x+$|^\*+$", v, re.I) is not None)


def parse_curl(text):
    """(config, key or None) from a pasted curl command. Config: url (the chat-completions endpoint), host,
    model, auth_header, auth_prefix, headers (extra headers), body (extra body fields)."""
    text = (text or "").strip()
    if not text:
        raise ControlError("Paste the curl command.")
    if len(text) > 20000:
        raise ControlError("That curl command is too long.")
    text = re.sub(r"[\\`^]\r?\n", " ", text)        # line continuations: bash \, PowerShell `, cmd ^
    try:
        tokens = shlex.split(text, posix=True)
    except ValueError as e:
        raise ControlError(f"Could not read the curl command ({e}) - check its quotes.")
    if not tokens or tokens[0].lower() not in ("curl", "curl.exe"):
        raise ControlError("That is not a curl command: it should start with curl.")
    url, headers, body, i = None, [], None, 1
    while i < len(tokens):
        t, val = tokens[i], None
        if t.startswith("--") and "=" in t:          # --header=..., --data=...
            t, val = t.split("=", 1)
        if t in _CURL_VALUE_FLAGS:
            if val is None:
                i += 1
                if i >= len(tokens):
                    raise ControlError(f"{t} has no value in the curl command.")
                val = tokens[i]
            if t in ("-H", "--header"):
                headers.append(val)
            elif t in _CURL_BODY_FLAGS:
                body = val
            elif t == "--url":
                url = val
        elif not t.startswith("-") and url is None:
            url = t
        i += 1

    if not url:
        raise ControlError("No URL found in the curl command.")
    p = urlsplit(url)
    if p.scheme not in ("http", "https") or not p.hostname:
        raise ControlError("The curl URL must start with https:// (or http://).")
    if p.username or p.password or p.hostname.lower() in _BLOCKED_HOSTS:
        raise ControlError("That URL cannot be used.")
    path = p.path.rstrip("/")
    if not path.endswith("/chat/completions"):
        if path and not re.search(r"/(v\d+[a-z]*|openai|api)$", path):
            raise ControlError("This works with OpenAI-compatible APIs: paste the provider's chat-completions curl "
                               "(its URL ends in /chat/completions).")
        path += "/chat/completions"

    auth, key, extra = None, None, {}
    for h in headers:
        name, _, v = h.partition(":")
        name, v, low = name.strip(), v.strip(), name.strip().lower()
        if not name or low in _SKIP_HEADERS:
            continue
        if low in _AUTH_HEADERS:
            prefix = ""
            if low == "authorization" and " " in v:
                scheme, v = v.split(None, 1)
                prefix = scheme + " "
            auth = {"header": name, "prefix": prefix}
            if not _placeholder(v):
                key = v
        elif not _placeholder(v):
            extra[name] = v[:500]
    if len(extra) > 10:
        raise ControlError("The curl command has too many headers.")
    auth = auth or {"header": "Authorization", "prefix": "Bearer "}

    model, extra_body = "", {}
    if body:
        if body.startswith("@"):
            raise ControlError("This curl reads its body from a file (-d @file): paste one with the JSON written out.")
        try:
            b = json.loads(body)
        except ValueError:
            raise ControlError("The curl's JSON body (-d) cannot be read - check its quotes.")
        if not isinstance(b, dict):
            raise ControlError("The curl's JSON body (-d) should be an object {...}.")
        model = str(b.get("model") or "").strip()[:80]
        extra_body = {k: v for k, v in b.items()
                      if k not in _SKIP_BODY and isinstance(v, (int, float, str, bool))}
    cfg = {"url": urlunsplit((p.scheme, p.netloc, path, p.query, "")), "host": p.hostname, "model": model,
           "auth_header": auth["header"], "auth_prefix": auth["prefix"], "headers": extra, "body": extra_body}
    return cfg, key


def curl_preview(curl):
    """What saving this curl would set up (nothing saved): endpoint, model, header names, key found or not."""
    cfg, key = parse_curl(curl)
    return {**cfg, "headers": sorted(cfg["headers"]), "key_in_curl": bool(key),
            "key_preview": cs._preview(key) if key else None}


def _custom_config():
    """The saved custom provider, with its extra headers."""
    v, sec = _load_setting("ai")
    cfg = v.get("custom")
    if not cfg:
        raise ControlError("No custom provider yet: paste its curl command on the AI settings page.")
    return {**cfg, "headers": sec.get("custom_headers") or {}}


def _custom_headers(cfg, key):
    h = dict(cfg.get("headers") or {})
    if key:
        h[cfg["auth_header"]] = cfg["auth_prefix"] + key
    return h


def _custom_error(r, host):
    try:
        e = r.json().get("error")
        msg = e.get("message") if isinstance(e, dict) else e
    except Exception:
        msg = r.text
    msg = " ".join(str(msg or "").split())[:300]
    if r.status_code == 401:
        return f"{host} rejected the API key{': ' + msg if msg else ''}"
    if r.status_code == 404:
        return f"{host}: {msg or 'not found - check the URL and the model id'}"
    if r.status_code == 429:
        return f"{host} rate limit or quota reached{': ' + msg if msg else ''}"
    return f"{host} API error {r.status_code}{': ' + msg if msg else ''}"


def _custom_models(key):
    """Chat models from the provider's /models list (next to /chat/completions), in its own order."""
    v, sec = _load_setting("ai")
    cfg = v.get("custom")
    if not cfg:
        return {"models": [], "live": False}
    cfg = {**cfg, "headers": sec.get("custom_headers") or {}}
    url = cfg["url"].rsplit("/chat/completions", 1)[0] + "/models"
    try:
        r = requests.get(url, headers=_custom_headers(cfg, key), timeout=30)
        if r.status_code != 200:
            return {"models": [], "live": False, "error": _custom_error(r, cfg["host"])}
        data = r.json().get("data") or []
    except (requests.RequestException, ValueError, AttributeError) as e:
        return {"models": [], "live": False, "error": f"Could not read the model list of {cfg['host']}: {e}"}
    ids, names = [], {}
    for m in data:
        mid = isinstance(m, dict) and m.get("id")
        if not mid or "embedding" in mid or str(m.get("type") or "chat").lower() in (
                "embedding", "embeddings", "image", "audio", "tts", "moderation", "rerank"):
            continue
        ids.append(mid)
        nm = m.get("display_name") or m.get("name")
        if nm and nm != mid:
            names[mid] = nm
    return {"models": ids, "names": names, "live": True}


def provider_name(provider):
    """'Claude', 'OpenAI' or the custom provider's host (freemodel.in...) - shown next to AI answers."""
    if provider == "custom":
        return (_load_setting("ai")[0].get("custom") or {}).get("host") or "Custom AI"
    return {"anthropic": "Claude", "openai": "OpenAI"}.get(provider, provider)


# ---------------------------------------------------------------- AI calls
def _anthropic_client(key, timeout=120):
    import anthropic
    return anthropic.Anthropic(api_key=key, timeout=timeout, max_retries=1)


def _anthropic_error(e):
    import anthropic
    if isinstance(e, anthropic.AuthenticationError):
        return "Claude rejected the API key."
    if isinstance(e, anthropic.PermissionDeniedError):
        return "This Claude API key may not use that model."
    if isinstance(e, anthropic.NotFoundError):
        return "Claude does not know that model id."
    if isinstance(e, anthropic.RateLimitError):
        return "Claude rate limit reached - try again in a minute."
    if isinstance(e, anthropic.APIStatusError):
        return f"Claude API error {e.status_code}: {e.message}"
    if isinstance(e, anthropic.APIConnectionError):
        return "Could not reach the Claude API."
    return f"Claude call failed: {e}"


def _openai_error(r):
    try:
        msg = (r.json().get("error") or {}).get("message")
    except Exception:
        msg = None
    if r.status_code == 401:
        return "OpenAI rejected the API key."
    if r.status_code == 404:
        return f"OpenAI: {msg or 'unknown model'}"
    if r.status_code == 429:
        return f"OpenAI rate limit or quota reached{': ' + msg if msg else ''}."
    return f"OpenAI API error {r.status_code}{': ' + msg if msg else ''}"


def _ask_anthropic(key, model, system, prompt, schema=None, max_tokens=16000):
    client = _anthropic_client(key)
    kwargs = {"model": model, "max_tokens": max_tokens, "system": system,
              "messages": [{"role": "user", "content": prompt}]}
    if schema:
        kwargs["output_config"] = {"format": {"type": "json_schema", "schema": schema}}
    try:
        if model in FALLBACK_MODELS:
            resp = client.beta.messages.create(betas=["server-side-fallback-2026-07-01"], fallbacks="default", **kwargs)
        else:
            resp = client.messages.create(**kwargs)
    except Exception as e:
        raise ControlError(_anthropic_error(e))
    if resp.stop_reason == "refusal":
        raise ControlError("Claude declined this request.")
    if resp.stop_reason == "max_tokens":
        raise ControlError("Claude's answer was cut off (max tokens).")
    text = "".join(b.text for b in resp.content if b.type == "text")
    return text, resp.model


def _ask_openai(key, model, system, prompt, schema=None):
    body = {"model": model, "messages": [{"role": "system", "content": system}, {"role": "user", "content": prompt}]}
    if schema:
        body["response_format"] = {"type": "json_schema", "json_schema": {"name": "levels", "strict": True, "schema": schema}}
    r = requests.post("https://api.openai.com/v1/chat/completions", json=body,
                      headers={"Authorization": f"Bearer {key}"}, timeout=120)
    if r.status_code != 200:
        raise ControlError(_openai_error(r))
    d = r.json()
    ch = (d.get("choices") or [{}])[0]
    msg = ch.get("message") or {}
    if msg.get("refusal"):
        raise ControlError(f"OpenAI declined: {msg['refusal']}")
    return msg.get("content") or "", d.get("model") or model


def _ask_custom(cfg, key, model, system, prompt, schema=None):
    """An OpenAI-compatible chat-completions call. With a schema, tries strict JSON schema output, then JSON
    mode, then plain text with the schema in the instructions: providers and models support different ones,
    and a 400 / 422 moves on to the next."""
    host = cfg["host"]
    modes = ["json_schema", "json_object", "text"] if schema else ["text"]
    for i, mode in enumerate(modes):
        sys_text = system
        if schema and mode != "json_schema":
            sys_text += ("\n\nAnswer with a single JSON object and nothing else (no code fences), matching this "
                         f"JSON schema:\n{json.dumps(schema)}")
        body = {**(cfg.get("body") or {}), "model": model,
                "messages": [{"role": "system", "content": sys_text}, {"role": "user", "content": prompt}]}
        if mode == "json_schema":
            body["response_format"] = {"type": "json_schema", "json_schema": {"name": "answer", "strict": True, "schema": schema}}
        elif mode == "json_object":
            body["response_format"] = {"type": "json_object"}
        try:
            r = requests.post(cfg["url"], json=body, headers=_custom_headers(cfg, key), timeout=180)
        except requests.RequestException as e:
            raise ControlError(f"Could not reach {host}: {e}")
        if r.status_code in (400, 422) and i < len(modes) - 1:
            continue
        if r.status_code != 200:
            raise ControlError(_custom_error(r, host))
        break
    try:
        d = r.json()
        ch = (d.get("choices") or [None])[0]
    except (ValueError, AttributeError):
        raise ControlError(f"{host} did not answer with JSON: {' '.join(r.text.split())[:200]}")
    if not isinstance(ch, dict):
        err = d.get("error")
        raise ControlError(f"{host} sent no answer{': ' + str(err.get('message') if isinstance(err, dict) else err) if err else ''}")
    msg = ch.get("message") or {}
    if msg.get("refusal"):
        raise ControlError(f"{host} declined: {msg['refusal']}")
    content = msg.get("content") or ""
    if isinstance(content, list):                    # content parts
        content = "".join(c.get("text", "") for c in content if isinstance(c, dict))
    content = re.sub(r"<think>.*?</think>", "", content, flags=re.S).strip()   # reasoning models' thinking
    if not content and ch.get("finish_reason") == "length":
        raise ControlError(f"The answer from {host} was cut off (max tokens).")
    return content, d.get("model") or model


def ask(provider, key, model, system, prompt, schema=None, custom=None):
    """(text, model used). custom: the custom provider's config, else the saved one."""
    if provider == "anthropic":
        return _ask_anthropic(key, model, system, prompt, schema)
    if provider == "custom":
        return _ask_custom(custom or _custom_config(), key, model, system, prompt, schema)
    return _ask_openai(key, model, system, prompt, schema)


def test_ai(provider=None, model=None, key=None, curl=None):
    """Short test message. With key, tests that key (not saved) instead of the saved one; with curl, tests the
    custom provider that curl sets up (not saved), with the key given, else one written in the curl, else the
    saved custom key."""
    cfg = None
    if (curl or "").strip():
        cfg, ckey = parse_curl(curl)
        provider, key = "custom", (key or "").strip() or ckey
        model = (model or "").strip() or cfg["model"]
    provider, key, model = _key_and_model(provider, model, key)
    t0 = time.time()
    text, used = ask(provider, key, model, "You are a connection test. Answer in one short sentence.",
                     "Reply with the word OK and the name of your model.", custom=cfg)
    return {"ok": True, "provider": provider, "provider_name": cfg["host"] if cfg else provider_name(provider),
            "model": used, "reply": text.strip()[:300], "seconds": round(time.time() - t0, 2)}


_NUM = {"type": ["number", "null"]}
LEVELS_SCHEMA = {
    "type": "object",
    "properties": {
        "sl_above": _NUM, "sl_below": _NUM, "tp_above": _NUM, "tp_below": _NUM, "trail_usd": _NUM,
        "trail_dir": {"type": "string", "enum": ["above", "below", "none"]},
        "reason": {"type": "string"},
    },
    "required": ["sl_above", "sl_below", "tp_above", "tp_below", "trail_usd", "trail_dir", "reason"],
    "additionalProperties": False,
}

AI_SYSTEM = (
    "You are a derivatives risk analyst. You set exit levels on the underlying coin price for an open option "
    "trade that sold premium (a credit spread, iron condor or iron butterfly). You answer with JSON only.\n"
    "Meaning of the fields (all are coin prices in USD, or null when not used):\n"
    "- sl_above: close the whole trade if the price rises to or above this (must be above the current price).\n"
    "- sl_below: close the whole trade if the price falls to or below this (must be below the current price).\n"
    "- tp_above / tp_below: close the whole trade to take the profit when the price reaches this level "
    "(above / below the current price). Use them only when a move that way helps the trade.\n"
    "- trail_usd and trail_dir: a trailing stop that keeps trail_usd dollars away from the best price seen. "
    "trail_dir 'above' = the stop sits above the price and moves down with it (for trades hurt by a rise); "
    "'below' = it sits below the price and moves up with it (for trades hurt by a fall); 'none' = no trailing "
    "stop, with trail_usd null.\n"
    "Base the levels on the candles given: recent swing highs and lows, support and resistance, and the "
    "typical range (ATR) of that timeframe, keeping in mind where the sold strikes are and the time left "
    "to expiry. Explain the levels in 'reason' in two to four short sentences."
)


def _name(kind, t):
    """'Iron condor' / 'Gold condor' / 'Twin spreads <spread>' / 'Ladder spreads <spread>' / 'Daily Premium <strategy>' - in messages."""
    if kind in SPREADS:
        _, b, _, title = SPREADS[kind]
        return f"{title} {b.RULE_NAMES.get(t.rule, t.rule)}"
    return CONDORS[kind].title if kind in CONDORS else f"Daily Premium {t.strategy or 'same-day'}"


def _title(kind):
    """'Daily Premium' / 'Twin spreads' / 'Ladder spreads' / the condor section's title."""
    return {"dp": "Daily Premium", "ts": "Twin spreads", "ls": "Ladder spreads"}.get(kind) or CONDORS[kind].title


def _strategy(kind):
    """Decision-log strategy of a kind."""
    if kind in SPREADS:
        return SPREADS[kind][0].STRATEGY
    return CONDORS[kind].key if kind in CONDORS else "daily_premium"


def _close_all(kind, tid, why):
    if kind == "dp":
        return dp.close_trade(tid, why)
    if kind in SPREADS:
        return SPREADS[kind][0].close_trade(tid, why)
    return CONDORS[kind].close_trade(tid, why if why.endswith(".") else why + ".")


def _trade_brief(kind, t):
    legs = [{k: l.get(k) for k in ("leg", "action", "strike", "price", "exit_price")} for l in t.legs or []]
    exp = t.expiry
    left_h = round((_utc(exp) - _now()).total_seconds() / 3600, 1) if exp else None
    strategy = (f"{CONDORS[kind].title} section" if kind in CONDORS else
                f"{SPREADS[kind][3]} ({SPREADS[kind][1].RULE_NAMES.get(t.rule, t.rule)}, {t.mode or 'paper'})"
                if kind in SPREADS else
                f"Daily Premium ({t.strategy or 'same-day'})")
    return {"strategy": strategy,
            "coin": t.underlying, "structure": getattr(t, "structure", None) or _spread_type(t),
            "entry_coin_price": t.spot, "credit_per_coin": t.credit, "contracts": t.lots,
            "expiry_utc": _utc(exp).isoformat() if exp else None, "hours_to_expiry": left_h,
            "legs (price = premium per coin; exit_price = leg already closed)": legs}


def _atr(rows, n=14):
    trs = []
    for i in range(1, len(rows)):
        h, l, pc = rows[i]["h"], rows[i]["l"], rows[i - 1]["c"]
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    return sum(trs[-n:]) / min(n, len(trs)) if trs else None


def _levels_prompt(kind, tid, timeframe):
    """(spot, atr, prompt) for the AI levels of an open trade: the trade, the price, ATR and the candles."""
    if timeframe not in TIMEFRAMES:
        raise ControlError(f"timeframe must be one of {list(TIMEFRAMES)}")
    t = _trade(kind, tid)
    _require_live(kind, t)
    u = t.underlying
    rows = om.candles(u, timeframe, bars=150)
    spot = om.spot(u)
    atr = _atr(rows)
    table = "\n".join(f"{datetime.fromtimestamp(r['t'], timezone.utc):%Y-%m-%d %H:%M},{r['o']:g},{r['h']:g},{r['l']:g},{r['c']:g}"
                      for r in rows)
    prompt = (f"Open trade:\n{json.dumps(_trade_brief(kind, t), default=str, indent=1)}\n\n"
              f"Current {u} price: {spot:g}\nATR(14) on {timeframe}: {atr:.2f}\n\n"
              f"{u} {timeframe} candles (UTC time,open,high,low,close), oldest first:\n{table}\n\n"
              "Suggest the stop-loss, target and trailing-stop levels for this trade.")
    return spot, atr, prompt


def levels_prompt(kind, tid, timeframe, provider=None, model=None):
    """What Ask AI would send, without calling the AI: the system text, the prompt, the provider and model."""
    spot, atr, prompt = _levels_prompt(kind, tid, timeframe)
    s = ai_settings()
    provider = provider or s["provider"]
    return {"provider": provider, "provider_name": provider_name(provider),
            "model": (model or s["models"].get(provider) or "").strip(), "timeframe": timeframe,
            "spot": spot, "atr": atr, "system": AI_SYSTEM, "prompt": prompt, "schema": LEVELS_SCHEMA,
            "key_set": bool(s["keys"].get(provider, {}).get("set"))}


def suggest_levels(kind, tid, timeframe, provider=None, model=None):
    provider, key, model = _key_and_model(provider, model)
    spot, atr, prompt = _levels_prompt(kind, tid, timeframe)
    text, used = ask(provider, key, model, AI_SYSTEM, prompt, LEVELS_SCHEMA)
    try:
        d = json.loads(text[text.find("{"): text.rfind("}") + 1])
    except ValueError:
        raise ControlError("The AI answer was not valid JSON - try again.")
    levels, dropped = {}, []
    for k in LEVEL_KEYS:
        v = d.get(k)
        if v is None:
            continue
        v = float(v)
        if (v > spot) if k.endswith("above") else (v < spot):
            levels[k] = round(v, 2)
        else:
            dropped.append(k)
    if d.get("trail_dir") in ("above", "below") and d.get("trail_usd") and float(d["trail_usd"]) > 0:
        levels["trail_usd"], levels["trail_dir"] = round(float(d["trail_usd"]), 2), d["trail_dir"]
    out = {"provider": provider, "provider_name": provider_name(provider), "model": used, "timeframe": timeframe, "spot": spot, "atr": atr, "levels": levels,
           "reason": (d.get("reason") or "").strip(), "dropped": dropped, "at": _now().isoformat()}
    _upsert(kind, tid, ai=out)
    return out


# ---------------------------------------------------------------- trades
def _utc(d):
    return d.replace(tzinfo=timezone.utc) if d.tzinfo is None else d


def _expired(t):
    """The trade's options have expired: they settle by themselves at Delta's settlement price
    (options_trading.settle_expired) and can no longer be closed."""
    exp = getattr(t, "expiry", None)
    return exp is not None and _utc(exp) <= _now()


def _table(kind):
    if kind not in KINDS:
        raise ControlError(f"kind must be one of {list(KINDS)}")
    if kind in SPREADS:
        return SPREADS[kind][2]
    return dp_trades if kind == "dp" else CONDORS[kind].trades_t


def _trade(kind, tid):
    T = _table(kind)
    with db.begin() as conn:
        t = conn.execute(select(T).where(T.c.id == tid)).first()
    if t is None:
        raise LookupError(f"Trade #{tid} not found")
    return t


def _live(kind, t):
    if kind == "dp" and t.strategy == "trend2130":
        return t.status in t21.LIVE
    return t.status == "open"


def _require_live(kind, t):
    if not _live(kind, t):
        raise ControlError(f"Trade #{t.id} is {t.status}")


def _spread_type(t):
    names = " ".join(l.get("leg", "") for l in t.legs or [])
    has_c, has_p = "call" in names, "put" in names
    return "iron condor" if has_c and has_p else "call spread" if has_c else "put spread" if has_p else None


def default_trail_dir(kind, t):
    """Call spread: hurt by a rise, so the stop sits above the price. Put spread: below. Condors: above."""
    return "below" if _spread_type(t) == "put spread" else "above"


# ---------------------------------------------------------------- close one side / all
def close_side(kind, tid, which, why="Closed by hand"):
    if which not in SIDES:
        raise ControlError(f"which must be one of {list(SIDES)}")
    t = _trade(kind, tid)
    _require_live(kind, t)
    try:
        return _close_side(kind, t, which, why)
    finally:
        _tidy_leg_orders(kind, tid)


def _close_side(kind, t, which, why):
    tid = t.id
    if which == "all":
        r = _close_all(kind, tid, "manual close" if kind == "dp" else "Closed by hand.")
        _upsert(kind, tid, triggered="closed by hand")
        return r
    label = "sold" if which == "sell" else "bought"
    if kind in CONDORS:
        return _close_condor(kind, t, which, label, why)
    if kind in SPREADS:
        return _close_ts(kind, t, which, label, why)
    if t.strategy == "overnight":
        names = {l["leg"] for l in t.legs if l["action"] == which and l.get("exit_price") is None}
        if not names:
            raise ControlError(f"The {label} leg is already closed.")
        r = ov.close_legs(t, names, f"{why} ({label} leg)")
        t2 = _trade(kind, tid)
        if all(l.get("exit_price") is not None for l in t2.legs):      # nothing left: book the trade
            return ov.close_trade(t2, why)
        return r
    if t.strategy == "trend2130":
        return _close_t21(t, which, label, why)
    return _close_dp_sameday(t, which, label, why)


def _close_dp_sameday(t, which, label, why, names=None):
    pos = {p.id: p for p in dp._leg_positions(t)}
    legs = []
    for l in t.legs or []:
        p = pos.get(l.get("position_id"))
        if (l["leg"] in names if names else l["action"] == which) and p is not None and p.status == "open" and p.contracts > 0:
            legs.append({**l, "contracts": p.contracts})
    if not legs:
        raise ControlError(f"No open {label} leg left in trade #{t.id}.")
    done, errs = dp._close_legs(legs, t.mode, f"{why} ({label} leg)")
    text = (f"Daily Premium {t.underlying} #{t.id}: closed {len(done)} {label} leg(s)"
            + (f"; errors: {'; '.join(errs)}" if errs else ""))
    rm.log_decision(t.underlying, "DAILY_PREMIUM_CLOSE", text, {"trade_id": t.id, "which": which},
                    strategy="daily_premium")
    dp._finish_if_done(t.id)
    return {"ok": not errs, "message": text}


def _close_t21(t, which, label, why):
    keep = {l["leg"]: t21._left(l, t.lots) for l in t.legs if l["action"] != which}
    if not any(t21._left(l, t.lots) > 0 for l in t.legs if l["action"] == which):
        raise ControlError(f"The {label} leg is already closed.")
    try:
        exits = t21._exits_now(t, f"{why} ({label} leg)", keep)     # live: real orders
    except ValueError as e:
        raise ControlError(str(e))
    status = "stop_hedge" if any(keep.values()) else "closed"
    note = ((t.note + " ") if t.note else "") + f"{why}: {label} leg closed" + (", the other leg held." if keep else ".")
    pnl = t21._finish(t, status, om.spot(t.underlying) or t.spot, exits, note, keep=keep)
    return {"ok": True, "message": f"21:30 {t.underlying} trend spread #{t.id}: {label} leg closed ({t.mode or 'paper'})"
                                   + ("" if status == "stop_hedge" else f", trade closed: P&L {pnl:.2f} USD")}


def _close_condor(kind, t, which, label, why, names=None):
    sec = CONDORS[kind]
    open_legs = icp._open_legs(t)
    names = {l["leg"] for l in open_legs if (l["leg"] in names if names else l["action"] == which)}
    if not names:
        raise ControlError(f"No open {label} leg left in trade #{t.id}.")
    if names == {l["leg"] for l in open_legs}:
        return sec.close_trade(t.id, f"{why} ({label} legs).")
    spot = om.spot(t.underlying) or t.spot
    try:
        prices = sec.exits(t, names, spot, f"{why} ({label} legs)")     # live: real orders
    except ValueError as e:
        raise ControlError(str(e))
    legs, _, fees = icp._book(t, prices, spot)
    if t.mode == "live":
        fees = lopt.totals(legs)[1]
    note = ((t.note + " ") if t.note else "") + f"{why}: {label} legs closed at {t.underlying} {spot:,.2f}."
    with db.begin() as conn:
        T = sec.trades_t
        n = conn.execute(update(T).where(T.c.id == t.id, T.c.status == "open").values(
            legs=legs, fees_usd=fees, note=note)).rowcount
    if n:
        rm.log_decision(t.underlying, f"{sec.act}_ADJUST", f"{sec.title} {t.underlying} #{t.id}: {note}",
                        {"trade_id": t.id, "which": which}, strategy=sec.key)
    return {"ok": bool(n), "message": f"{sec.title} {t.underlying} #{t.id}: {label} legs closed ({t.mode or 'paper'})"}


def _close_ts(kind, t, which, label, why, names=None):
    """Twin spreads / Ladder spreads: close its sold or bought leg (or the legs named) at the live bid/ask; the trade stays open
    with the other leg, and closing the last open leg closes the trade."""
    mod = SPREADS[kind][0]
    open_legs = mod.open_legs(t)
    names = {l["leg"] for l in open_legs if (l["leg"] in names if names else l["action"] == which)}
    if not names:
        raise ControlError(f"No open {label} leg left in trade #{t.id}.")
    try:
        return mod.close_legs(t.id, names, f"{why} ({label} leg)")
    except ValueError as e:
        raise ControlError(str(e))


# ---------------------------------------------------------------- live P&L of one trade (USD)
def _paper_pnl(t, marks, spot):
    """Paper trades (overnight, 21:30 trend, iron condor): closed parts at their exits, the rest at the mark
    after half the spread, fees of entry and exits."""
    u, lots = t.underlying, t.lots
    cv = bt.CONTRACT_VALUE[u]
    pnl = 0.0
    for l in t.legs:
        sell = l["action"] == "sell"
        pnl -= bt.fee(t.spot, l["price"], u) * cv * lots
        parts = [tuple(x) for x in l.get("exits") or []]
        if not parts and l.get("exit_price") is not None:
            parts = [(lots, l["exit_price"], l.get("exit_spot") or spot)]
        left = lots - sum(k for k, _, _ in parts)
        if left > 0:
            m = marks.get(l["symbol"])
            if m is None:
                return None
            h = bt.half_spread(u, m)
            parts.append((left, m + h if sell else max(m - h, 0.0), spot))
        for k, x, s in parts:
            pnl += ((l["price"] - x) if sell else (x - l["price"])) * cv * k - bt.fee(s, x, u) * cv * k
    return pnl


def live_pnl(kind, t):
    """Open P&L in USD. Live trades (Daily Premium same-day, and every strategy trade placed in live mode): from
    their option positions - realized less fees, the open contracts at the mark. Paper: _paper_pnl."""
    q = om.tickers(t.underlying)
    marks = {s: (x or {}).get("mark") for s, x in q.items()}
    if (kind == "dp" and not t.strategy) or getattr(t, "mode", None) == "live":
        total = 0.0
        for p in dp._leg_positions(t):
            total += (p.realized_pnl or 0) - (p.fees or 0)
            if p.status == "open" and p.contracts > 0:
                m = marks.get(p.product_symbol)
                if m is None:
                    return None
                total += (m - p.entry_price) * p.contracts * p.contract_value * (1 if p.side == "long" else -1)
        return total
    return _paper_pnl(t, marks, om.spot(t.underlying) or t.spot)


# ---------------------------------------------------------------- controls rows
def _row(kind, tid):
    with db.begin() as conn:
        return conn.execute(select(trade_controls).where(trade_controls.c.kind == kind,
                                                         trade_controls.c.trade_id == tid)).first()


def _upsert(kind, tid, **values):
    values["updated_at"] = db.now_utc()
    with db.begin() as conn:
        n = conn.execute(update(trade_controls).where(trade_controls.c.kind == kind,
                                                      trade_controls.c.trade_id == tid).values(**values)).rowcount
        if not n:
            conn.execute(insert(trade_controls).values(kind=kind, trade_id=tid, **values))


def get_controls(kind, tid):
    t = _trade(kind, tid)
    r = _row(kind, tid)
    try:
        spot = om.spot(t.underlying)
    except Exception:
        spot = None
    return {"kind": kind, "trade_id": tid, "underlying": t.underlying, "status": t.status, "live": _live(kind, t),
            "spot": spot, "spread": _spread_type(t), "default_trail_dir": default_trail_dir(kind, t),
            "rules": (r.rules if r else None) or {}, "ai": r.ai if r else None,
            "loss_alert_at": r.loss_alert_at.isoformat() if r and r.loss_alert_at else None,
            "triggered": r.triggered if r else None, "timeframes": list(TIMEFRAMES)}


def set_rules(kind, tid, rules):
    """rules: {sl_above, sl_below, tp_above, tp_below, trail_usd, trail_dir}; null / 0 = off. Empty = clear all."""
    t = _trade(kind, tid)
    _require_live(kind, t)
    spot = om.spot(t.underlying)
    if not spot:
        raise ControlError(f"No {t.underlying} price right now - try again in a moment.")
    out = {}
    for k in LEVEL_KEYS:
        v = rules.get(k)
        if v in (None, "", 0):
            continue
        v = float(v)
        if k.endswith("above") and v <= spot:
            raise ControlError(f"{k.replace('_', ' ')} must be above the current price {spot:,.2f}.")
        if k.endswith("below") and v >= spot:
            raise ControlError(f"{k.replace('_', ' ')} must be below the current price {spot:,.2f}.")
        out[k] = v
    trail = float(rules.get("trail_usd") or 0)
    if trail < 0:
        raise ControlError("The trailing distance must be positive.")
    if trail:
        d = rules.get("trail_dir") or default_trail_dir(kind, t)
        if d not in ("above", "below"):
            raise ControlError("trail_dir must be 'above' or 'below'.")
        old = (_row(kind, tid) or None)
        old = (old.rules or {}) if old else {}
        same = old.get("trail_usd") == trail and old.get("trail_dir") == d and old.get("trail_best")
        best = old["trail_best"] if same else spot           # keep the trail's progress when it is unchanged
        out.update(trail_usd=trail, trail_dir=d, trail_best=best,
                   trail_level=best + trail if d == "above" else best - trail)
    with _rules_lock:
        old = _row(kind, tid)
        keep = ((old.rules if old else None) or {}).get(DEFAULT_SL)
        if keep:
            out[DEFAULT_SL] = keep          # the default stop-loss stays (the user's own stop on its side replaces it)
        _upsert(kind, tid, rules=out or None, triggered=None)
    return get_controls(kind, tid)


# ---------------------------------------------------------------- the monitor (price_triggers loop)
_state = {"rules_at": 0.0, "loss_at": 0.0, "errors": {}, "mail_failed": {}}
_lock = threading.Lock()


def monitor_pass(mark_prices=None):
    now = time.time()
    if not _lock.acquire(blocking=False):
        return
    try:
        if now - _state["rules_at"] >= RULES_SECONDS:
            _state["rules_at"] = now
            default_stop_pass()
            _check_rules()
            _check_leg_levels()
        if now - _state["loss_at"] >= LOSS_SECONDS:
            _state["loss_at"] = now
            _check_losses()
    finally:
        _lock.release()


def _check_rules():
    with db.begin() as conn:
        rows = conn.execute(select(trade_controls).where(trade_controls.c.rules.isnot(None),
                                                         trade_controls.c.triggered.is_(None))).all()
    spots = {}
    for r in rows:
        try:
            rules = r.rules or {}
            if not rules:
                continue
            t = _trade(r.kind, r.trade_id)
            if not _live(r.kind, t):
                _upsert(r.kind, r.trade_id, triggered=f"trade {t.status}")
                continue
            if _expired(t):
                continue                 # settles by itself at Delta's settlement price
            u = t.underlying
            if u not in spots:
                spots[u] = om.spot(u)
            px = spots[u]
            if not px:
                continue
            hit = _hit(rules, px, u)
            if hit is None and rules.get("trail_usd"):
                hit = _trail(r, rules, px, u)
            if hit:
                _fire(r.kind, t, hit)
        except Exception as e:
            key = (r.kind, r.trade_id)
            if time.time() - _state["errors"].get(key, 0) > 300:       # one log line per trade per 5 minutes
                _state["errors"][key] = time.time()
                app_logger.log_error("trade_controls", f"Level check of {r.kind} #{r.trade_id} failed: {e}",
                                     {"traceback": traceback.format_exc()})


def _hit(rules, px, u):
    for k, word in (("sl_above", "Stop-loss"), ("sl_below", "Stop-loss"), ("tp_above", "Target"), ("tp_below", "Target")):
        v = rules.get(k)
        if v and (px >= v if k.endswith("above") else px <= v):
            return f"{word}: {u} {px:,.2f} {'≥' if k.endswith('above') else '≤'} {v:,.2f}"
    d = rules.get(DEFAULT_SL)
    if isinstance(d, dict) and d.get("level"):
        above, v = d.get("side") == "above", float(d["level"])
        if not rules.get("sl_above" if above else "sl_below") and (px >= v if above else px <= v):
            return f"Default stop-loss: {u} {px:,.2f} {'≥' if above else '≤'} {v:,.2f} ({_dsl_text(d)})"
    return None


def _trail(r, rules, px, u):
    d, dist = rules.get("trail_dir"), float(rules["trail_usd"])
    best = rules.get("trail_best") or px
    level = best + dist if d == "above" else best - dist
    if (d == "above" and px >= level) or (d == "below" and px <= level):
        return f"Trailing stop: {u} {px:,.2f} reached {level:,.2f} ({dist:,.2f} from the best {best:,.2f})"
    nb = min(best, px) if d == "above" else max(best, px)
    if nb != best:
        nl = nb + dist if d == "above" else nb - dist
        _upsert(r.kind, r.trade_id, rules={**rules, "trail_best": nb, "trail_level": nl})
    return None


def _fire(kind, t, why):
    _upsert(kind, t.id, triggered=why[:200])
    try:
        r = _close_all(kind, t.id, why)
    except Exception:
        _upsert(kind, t.id, triggered=None)              # not closed (no seller...): try again on the next pass
        raise
    rm.log_decision(t.underlying, "TRADE_CONTROL", f"{_title(kind)} "
                    f"#{t.id} closed - {why}. {r.get('message', '')}", {"trade_id": t.id, "kind": kind},
                    strategy=_strategy(kind))


# ---------------------------------------------------------------- Daily Premium default stop-loss (dp_stop)
# Every Daily Premium trade (same-day, also the 0-lot tracking ones, Overnight, 21:30 trend) whose sold leg is still
# open has a stop-loss on the coin price: the farther of the option chain's stop (option_chain_levels' rule) and the
# sold strike +/- default_sl_atr (Overnight 4, 21:30 trend 2) x ATR(14) of the perp's 1-hour candles - the backtest's
# rule (dp_stop). It is worked
# out again at the start of every 5-minute bar (ATR of the candles complete by then, the chain and the price then)
# and kept in the trade's controls as rules["default_sl"]; _check_rules checks it with the other levels (the perp
# mark at / past it closes the whole trade). The trade's own stop-loss on that side (sl_above for a call spread,
# sl_below for a put spread) replaces it. Tracking trades (0 lots, no positions) keep their level here in memory
# and end as tracked when the price reaches it, as the backtest ends them. Setting default_sl_atr off (null / 0)
# removes the levels on the next pass.
DEFAULT_SL = "default_sl"
_dsl = {"atr": {}, "chain": {}, "tracking": {}, "errors": {}}
_rules_lock = threading.RLock()       # read-modify-write of a controls row's rules (set_rules / the default stop)


def _dsl_text(d):
    """How a default stop-loss level was found, for messages."""
    sign = "+" if d.get("side") == "above" else "-"
    parts = []
    if d.get("atr_level") is not None:
        parts.append(f"sold strike {d.get('sold_strike', 0):,.0f} {sign} {d.get('x', 0):g} x ATR {d.get('atr') or 0:,.2f} "
                     f"= {d['atr_level']:,.2f}")
    if d.get("chain_level") is not None:
        parts.append(f"option chain stop {d['chain_level']:,.2f}")
    return ("the farther of " + " and ".join(parts)) if len(parts) == 2 else (parts[0] if parts else "default")


def _sold_leg(kind, t):
    """(q, sold strike) of a one-sided Daily Premium, Twin or Ladder spreads trade whose sold leg is still open (q +1 call
    spread, -1 put spread), else None."""
    if kind != "dp" and kind not in SPREADS:
        return None
    sells = [l for l in t.legs or [] if l.get("action") == "sell" and l.get("strike") is not None]
    if len(sells) != 1:
        return None
    l = sells[0]
    if t.status != "tracking" and l.get("leg") not in {x["leg"] for x in _open_legs_now(kind, t)}:
        return None
    put = "put" in (l.get("leg") or "") or str(l.get("symbol") or "").startswith("P-")
    return (-1 if put else 1), float(l["strike"])


def _atr_at(u, bar):
    """ATR(14) of the perp's 1-hour candles complete at `bar` (cached per bar)."""
    key = (u, bar)
    if key not in _dsl["atr"]:
        rows = om.candles(u, "1h", 40)
        cs = [(int(c["t"]), c["o"], c["h"], c["l"], c["c"]) for c in rows
              if None not in (c.get("o"), c.get("h"), c.get("l"), c.get("c"))]
        _dsl["atr"] = {k: v for k, v in _dsl["atr"].items() if k[1] >= bar}
        _dsl["atr"][key] = dp_stop.atr(cs, bar)
    return _dsl["atr"][key]


def _chain_at(u, expiry, bar):
    """([(strike, call OI, put OI)], {strike: (call mark, put mark)}, coin price) of an expiry's chain, read once
    per bar."""
    import option_chain_levels as ocl     # local: it imports this module
    key = (u, expiry, bar)
    if key not in _dsl["chain"]:
        ch = om.chain(u, expiry)
        rows, marks = [], {}
        for r in ch["rows"]:
            c, p = r.get("call"), r.get("put")
            k = float(r["strike"])
            rows.append((k, (c or {}).get("oi"), (p or {}).get("oi")))
            marks[k] = (ocl._px(c), ocl._px(p))
        _dsl["chain"] = {k: v for k, v in _dsl["chain"].items() if k[2] >= bar}
        _dsl["chain"][key] = (rows, marks, ch.get("spot"))
    return _dsl["chain"][key]


def default_level(t, q, ks, x, bar):
    """The default stop-loss of a trade for the 5-minute bar starting at `bar` (dp_stop). Raises when the candles
    or the chain can't be read (the next pass tries again; the level before stays in force)."""
    import option_chain_levels as ocl
    u = t.underlying
    a = _atr_at(u, bar)
    la = dp_stop.atr_level(q, ks, a, x)
    rows, marks, spot = _chain_at(u, ocl._expiry_key(t), bar)
    spot = spot or om.spot(u)
    lc = dp_stop.chain_level(rows, spot, q, ks, float(t.credit or 0.0), lambda k: marks.get(k, (None, None)))
    lvl = dp_stop.farther(q, [la, lc])
    r2 = lambda v: round(v, 2) if v is not None else None
    return {"level": r2(lvl), "side": "above" if q > 0 else "below", "x": x, "sold_strike": ks, "atr": r2(a),
            "atr_level": r2(la), "chain_level": r2(lc), "spot": r2(spot), "bar": bar,
            "at": datetime.fromtimestamp(bar, timezone.utc).isoformat()}


def default_stop_pass():
    """Each pass (monitor_pass, before _check_rules): the default stop-loss of every open Daily Premium, Twin and
    Ladder spreads trade, worked out again at a new 5-minute bar; removed where it no longer applies; a tracking trade
    whose level the price reached is ended."""
    bar = int(time.time()) // bt.BAR * bt.BAR
    _default_stop_dp(bar)
    _default_stop_ts(bar, "ts")
    _default_stop_ts(bar, "ls")


def _default_stop_dp(bar):
    """The default stop-loss of every open Daily Premium trade (Daily premium's default_sl_atr setting; Overnight and
    21:30 trend their own multiple, dp_stop.x_for)."""
    try:
        base = float(dp.get_settings().get("default_sl_atr") or 0)
        with db.begin() as conn:
            rows = conn.execute(select(dp_trades).where(dp_trades.c.status.in_(("open", "tracking", "stop_hedge")))).all()
    except Exception as e:
        _dsl_error(0, e)
        return
    spots, tracking = {}, set()
    for t in rows:
        try:
            x = dp_stop.x_for(t.strategy, base)
            if t.status == "tracking":
                tracking.add(t.id)
                _default_tracking(t, x, bar, spots)
            else:
                _default_rules(t, x, bar)
        except Exception as e:
            _dsl_error(t.id, e)
    for tid in [k for k in _dsl["tracking"] if k not in tracking]:
        _dsl["tracking"].pop(tid, None)


def _default_stop_ts(bar, kind):
    """The default stop-loss of every open Twin / Ladder spreads trade (the section's own default_sl_atr setting).
    Ladder's late spreads have none: they are held to settlement."""
    mod, _, T, _ = SPREADS[kind]
    try:
        x = float(mod.get_settings().get("default_sl_atr") or 0)
        with db.begin() as conn:
            rows = conn.execute(select(T).where(T.c.status.in_(mod.LIVE))).all()
    except Exception as e:
        _dsl_error(0, e, kind)
        return
    for t in rows:
        if t.rule == "late":
            continue
        try:
            _default_rules(t, x, bar, kind)
        except Exception as e:
            _dsl_error(t.id, e, kind)


def _default_rules(t, x, bar, kind="dp"):
    """A trade with positions (or a Twin / Ladder spreads paper trade): its default stop-loss in its controls' rules
    (checked by _check_rules)."""
    sold = _sold_leg(kind, t) if x > 0 and not _expired(t) else None
    with _rules_lock:
        r = _row(kind, t.id)
        if r is not None and r.triggered:
            return                          # closing (a level was hit) or closed by hand: left as it is
        rules = dict((r.rules if r else None) or {})
        cur = rules.get(DEFAULT_SL)
        if sold is None:
            if cur is not None:
                rules.pop(DEFAULT_SL)
                _upsert(kind, t.id, rules=rules or None)
            return
        if cur and cur.get("bar") == bar and cur.get("x") == x and cur.get("sold_strike") == sold[1]:
            return
    new = default_level(t, *sold, x, bar)   # exchange reads outside the lock
    with _rules_lock:
        r = _row(kind, t.id)
        if r is not None and r.triggered:
            return
        rules = dict((r.rules if r else None) or {})
        rules[DEFAULT_SL] = new
        _upsert(kind, t.id, rules=rules)
    if cur is None:
        rm.log_decision(t.underlying, "TRADE_CONTROL", f"{_title(kind)} #{t.id}: default stop-loss "
                        f"{t.underlying} {'≥' if new['side'] == 'above' else '≤'} "
                        f"{new['level'] if new['level'] is not None else '-'} ({_dsl_text(new)}), worked out again "
                        f"every 5 minutes", {"trade_id": t.id, "kind": kind, DEFAULT_SL: new}, strategy=_strategy(kind))


def _default_tracking(t, x, bar, spots):
    """A tracking trade (0 lots): its level kept in memory; ended as tracked once the price reaches it."""
    sold = _sold_leg("dp", t) if x > 0 and not _expired(t) else None
    if sold is None:
        _dsl["tracking"].pop(t.id, None)
        return
    cur = _dsl["tracking"].get(t.id)
    if not cur or cur.get("bar") != bar or cur.get("x") != x:
        cur = _dsl["tracking"][t.id] = default_level(t, *sold, x, bar)
    lvl = cur.get("level")
    if not lvl:
        return
    u = t.underlying
    if u not in spots:
        spots[u] = om.spot(u)
    px = spots[u]
    above = cur["side"] == "above"
    if px and (px >= lvl if above else px <= lvl):
        why = f"would have hit the default stop-loss ({u} {px:,.2f} {'≥' if above else '≤'} {lvl:,.2f})"
        if dp.end_tracking(t, why):
            rm.log_decision(u, "TRADE_CONTROL", f"Daily Premium #{t.id} (tracking, 0 lots) ended - {why}; "
                            f"{_dsl_text(cur)}", {"trade_id": t.id, "kind": "dp", DEFAULT_SL: cur}, strategy="daily_premium")
        _dsl["tracking"].pop(t.id, None)


def tracking_default_stop(tid):
    """The default stop-loss level of a tracking trade (None if none worked out yet)."""
    return _dsl["tracking"].get(tid)


def _dsl_error(tid, e, kind="dp"):
    key = tid if kind == "dp" else (kind, tid)
    if time.time() - _dsl["errors"].get(key, 0) > 300:          # one log line per trade per 5 minutes
        _dsl["errors"][key] = time.time()
        app_logger.log_error("trade_controls", f"Default stop-loss of {_title(kind)} #{tid} failed: {e}",
                             {"traceback": traceback.format_exc()})


# ---------------------------------------------------------------- option-premium SL / target per leg
# A leg's stop-loss / target is on its own premium (per coin, as Delta quotes it):
#   sold leg   - stop-loss when the premium rises to sl, target when it falls to tp (buy it back)
#   bought leg - stop-loss when the premium falls to sl, target when it rises to tp (sell it)
# Only that leg is closed; the other legs stay open.
# Live Daily Premium same-day legs (real Delta positions): reduce-only stop-limit orders on Delta
# (stop_loss_order / take_profit_order, triggered by the mark price), replaced when a level changes and
# cancelled when the leg closes; a fill on Delta is booked here by the monitor. Paper legs (and a live leg
# whose order was cancelled on Delta) are watched by the monitor every RULES_SECONDS against the mark.
LEG_SLIP = 0.20          # a triggered live order is a limit this far past the trigger (thin option books)
LEG_SOURCE = "leg_level"
_leg_lock = threading.RLock()


def _marks(u):
    return {s: (x or {}).get("mark") for s, x in (om.tickers(u) or {}).items()}


def _leg_mode(kind, t):
    """'live' only for Daily Premium same-day trades placed in live mode (real Delta positions)."""
    return "live" if kind == "dp" and not t.strategy and getattr(t, "mode", None) == "live" else "paper"


def _open_legs_now(kind, t):
    """The legs still open: [{leg, action, symbol, entry, contracts, product_id}]."""
    if kind == "dp" and not t.strategy:
        pos = {p.id: p for p in dp._leg_positions(t)}
        out = []
        for l in t.legs or []:
            p = pos.get(l.get("position_id"))
            if p is not None and p.status == "open" and p.contracts > 0:
                out.append({"leg": l["leg"], "action": l["action"], "symbol": p.product_symbol, "entry": p.entry_price,
                            "contracts": p.contracts, "product_id": p.product_id})
        return out
    out = []
    for l in t.legs or []:
        if kind == "dp" and t.strategy == "trend2130":
            left = t21._left(l, t.lots)
        else:
            left = 0 if l.get("exit_price") is not None else t.lots
        if left > 0:
            out.append({"leg": l["leg"], "action": l["action"], "symbol": l.get("symbol"), "entry": l.get("price"),
                        "contracts": left, "product_id": None})
    return out


def _num(v):
    if v in (None, "", 0):
        return None
    v = float(v)
    if v <= 0:
        raise ControlError("Premium levels must be positive numbers.")
    return v


def get_leg_levels(kind, tid):
    t = _trade(kind, tid)
    r = _row(kind, tid)
    lv = (getattr(r, "leg_levels", None) if r else None) or {}
    live_now = _live(kind, t)
    open_legs = {l["leg"]: l for l in _open_legs_now(kind, t)} if live_now else {}
    try:
        marks = _marks(t.underlying) if open_legs else {}
    except Exception:
        marks = {}
    legs = []
    for l in t.legs or []:
        n, o, e = l["leg"], open_legs.get(l["leg"]), lv.get(l["leg"]) or {}
        sym = (o or {}).get("symbol") or l.get("symbol")
        legs.append({"leg": n, "action": l["action"], "symbol": sym, "strike": l.get("strike"),
                     "entry": (o or {}).get("entry") or l.get("price"), "contracts": (o or {}).get("contracts") or 0,
                     "open": o is not None, "mark": marks.get(sym), "sl": e.get("sl"), "tp": e.get("tp"),
                     "status": e.get("status"), "note": e.get("note"),
                     "sl_order": e.get("sl_order"), "tp_order": e.get("tp_order")})
    return {"kind": kind, "trade_id": tid, "underlying": t.underlying, "live_trade": live_now,
            "mode": _leg_mode(kind, t), "legs": legs}


def set_leg_levels(kind, tid, levels):
    """levels: {leg name: {sl, tp}} - premium per coin; null / 0 = off. Legs not named are left as they are."""
    with _leg_lock:
        t = _trade(kind, tid)
        _require_live(kind, t)
        legs = {l["leg"]: l for l in _open_legs_now(kind, t)}
        mode = _leg_mode(kind, t)
        want = {}
        marks = None
        for name, v in (levels or {}).items():
            if name not in legs:
                raise ControlError(f"The {name} leg of trade #{tid} is not open.")
            v = v or {}
            sl, tp = _num(v.get("sl")), _num(v.get("tp"))
            l = legs[name]
            if sl or tp:
                if marks is None:
                    marks = _marks(t.underlying)
                m = marks.get(l["symbol"])
                if not m:
                    raise ControlError(f"No mark price for {l['symbol']} right now - try again in a moment.")
                sell = l["action"] == "sell"
                side = "sold" if sell else "bought"
                if sl and (sl <= m if sell else sl >= m):
                    raise ControlError(f"The stop-loss of the {side} {name} must be {'above' if sell else 'below'} "
                                       f"its premium now ({m:g}).")
                if tp and (tp >= m if sell else tp <= m):
                    raise ControlError(f"The target of the {side} {name} must be {'below' if sell else 'above'} "
                                       f"its premium now ({m:g}).")
            want[name] = (sl, tp)
        r = _row(kind, tid)
        cur = dict((getattr(r, "leg_levels", None) if r else None) or {})
        failed = None
        for name, (sl, tp) in want.items():
            l, old = legs[name], dict(cur.get(name) or {})
            e = {"action": l["action"], "symbol": l["symbol"], "sl": sl, "tp": tp, "mode": mode,
                 "contracts": l["contracts"], "status": "active" if (sl or tp) else "off",
                 "set_at": _now().isoformat(), "note": None, "sl_order": None, "tp_order": None}
            if mode == "live":
                try:
                    e.update(_sync_orders(l, old, sl, tp, tid))
                except ControlError as ex:
                    e.update(_cancel_orders(old), status="off", note=str(ex)[:300])
                    failed = failed or ex
            cur[name] = e
        _upsert(kind, tid, leg_levels=cur or None)
        if failed:
            raise failed
        rm.log_decision(t.underlying, "TRADE_CONTROL", f"{_name(kind, t)} #{tid}: option SL / target set - " + "; ".join(
            f"{n} SL {sl or '-'} target {tp or '-'}" for n, (sl, tp) in want.items()) + f" ({mode})",
            {"trade_id": tid, "kind": kind}, strategy=_strategy(kind))
    return get_leg_levels(kind, tid)


def _cancel(b, pid, oid):
    try:
        b.cancel_order(pid, oid)
    except DeltaBrokerError as e:          # already filled / cancelled: the monitor books a fill
        app_logger.log_warning("trade_controls", f"Cancel of Delta order {oid} failed: {e}")


def _cancel_orders(e):
    """Cancels the Delta orders of a leg entry; returns the cleared order fields."""
    pid = e.get("product_id")
    if pid and (e.get("sl_order") or e.get("tp_order")):
        b = ot._broker()
        for k in ("sl_order", "tp_order"):
            if e.get(k):
                _cancel(b, pid, e[k])
    return {"sl_order": None, "tp_order": None}


def _sync_orders(l, old, sl, tp, tid):
    """Keeps a live leg's Delta SL / target orders in step with sl / tp. Unchanged levels keep their order."""
    try:
        b = ot._broker()
        p = om.product(l["symbol"])
        pid = l.get("product_id") or old.get("product_id") or b.get_product(l["symbol"])["id"]
    except (DeltaBrokerError, ot.OptionsError) as ex:
        raise ControlError(f"Delta: {ex}")
    tick = p.get("tick_size")
    back = "buy" if l["action"] == "sell" else "sell"
    out, placed = {"product_id": pid}, []
    for key, price, otype in (("sl", sl, "stop_loss_order"), ("tp", tp, "take_profit_order")):
        oid = old.get(f"{key}_order")
        if oid and old.get(key) == price and old.get("contracts") == l["contracts"]:
            out[f"{key}_order"] = oid
            continue
        if oid:
            _cancel(b, pid, oid)
        out[f"{key}_order"] = None
        if not price:
            continue
        stop = ot._round_tick(price, tick, up=(back == "buy")) if tick else price
        lim = price * (1 + LEG_SLIP) if back == "buy" else price * (1 - LEG_SLIP)
        lim = ot._round_tick(lim, tick, up=(back == "buy")) if tick else round(lim, 8)
        lim = max(lim, tick or 0)
        try:
            resp = b.place_stop_order(pid, l["contracts"], back, stop, order_type="limit_order", limit_price=lim,
                                      reduce_only=True, stop_order_type=otype, stop_trigger_method="mark_price")
        except DeltaBrokerError as ex:
            for o in placed:
                _cancel(b, pid, o)
            for k in ("sl_order", "tp_order"):
                if out.get(k) and out[k] not in placed:
                    _cancel(b, pid, out[k])
            raise ControlError(f"Delta refused the {'stop-loss' if key == 'sl' else 'target'} order for "
                               f"{l['symbol']}: {ex}")
        out[f"{key}_order"] = resp.get("id")
        placed.append(resp.get("id"))
        app_logger.log_info("trade_controls", f"Trade #{tid} {l['leg']}: Delta {otype} {back} {l['contracts']}x "
                                              f"{l['symbol']} stop {stop:g} limit {lim:g} (order {resp.get('id')})")
    return out


def close_leg(kind, tid, name, why="Closed by hand"):
    """Closes one leg (the other legs stay open)."""
    t = _trade(kind, tid)
    _require_live(kind, t)
    leg = next((l for l in t.legs or [] if l["leg"] == name), None)
    if leg is None:
        raise ControlError(f"Trade #{tid} has no {name} leg.")
    label = f"{name} ({'sold' if leg['action'] == 'sell' else 'bought'})"
    if kind in CONDORS:
        return _close_condor(kind, t, leg["action"], label, why, names={name})
    if kind in SPREADS:
        return _close_ts(kind, t, leg["action"], label, why, names={name})
    if t.strategy == "overnight":
        if leg.get("exit_price") is not None:
            raise ControlError(f"The {label} leg is already closed.")
        r = ov.close_legs(t, {name}, f"{why} ({label} leg)")
        t2 = _trade(kind, tid)
        if all(l.get("exit_price") is not None for l in t2.legs):
            return ov.close_trade(t2, why)
        return r
    if t.strategy == "trend2130":
        if sum(1 for l in t.legs if l["action"] == leg["action"]) != 1:
            raise ControlError("This trade has more than one leg on that side - close it with Close sell / buy.")
        return _close_t21(t, leg["action"], label, why)
    return _close_dp_sameday(t, leg["action"], label, why, names={name})


def close_one_leg(kind, tid, name, why="Closed by hand"):
    """Close one leg by hand (Open trades: Exit on a leg row), then cancel the
    Delta SL / target orders of legs that are no longer open."""
    try:
        return close_leg(kind, tid, name, why)
    finally:
        _tidy_leg_orders(kind, tid)


def levels_of(keys):
    """The levels set on several trades at once (Open trades rows): keys =
    [(kind, trade id)] -> [{kind, trade_id, rules, leg_levels, triggered}] for
    the ones that have a controls row. No prices, no exchange calls."""
    keys = {(k, int(i)) for k, i in keys if k in KINDS}
    if not keys:
        return []
    ids = sorted({i for _, i in keys})
    with db.begin() as conn:
        rows = conn.execute(select(trade_controls).where(trade_controls.c.trade_id.in_(ids))).all()
    out = []
    for r in rows:
        if (r.kind, r.trade_id) not in keys:
            continue
        legs = {n: {k: e.get(k) for k in ("action", "sl", "tp", "status", "note")}
                for n, e in ((getattr(r, "leg_levels", None) or {}).items()) if isinstance(e, dict)}
        out.append({"kind": r.kind, "trade_id": r.trade_id, "rules": r.rules or {}, "leg_levels": legs,
                    "triggered": r.triggered})
    return out


def _tidy_leg_orders(kind, tid):
    """After a close: cancel the Delta orders of legs that are no longer open."""
    try:
        with _leg_lock:
            r = _row(kind, tid)
            lv = dict((getattr(r, "leg_levels", None) if r else None) or {})
            busy = {n: e for n, e in lv.items() if e.get("status") == "active"}
            if not busy:
                return
            t = _trade(kind, tid)
            still = {l["leg"] for l in _open_legs_now(kind, t)} if _live(kind, t) else set()
            changed = False
            for n, e in busy.items():
                if n in still:
                    continue
                if e.get("sl_order") or e.get("tp_order"):
                    _poll_orders(kind, t, n, e, None)        # books a fill that raced the close, cancels the rest
                else:
                    e.update(status="done", note=e.get("note") or "Leg closed")
                lv[n] = e
                changed = True
            if changed:
                _upsert(kind, tid, leg_levels=lv)
    except Exception as e:
        app_logger.log_error("trade_controls", f"Tidying the leg orders of {kind} #{tid} failed: {e}",
                             {"traceback": traceback.format_exc()})


def _leg_hit(name, e, m):
    sell = e["action"] == "sell"
    sl, tp = e.get("sl"), e.get("tp")
    if sl and (m >= sl if sell else m <= sl):
        return f"Option stop-loss: {name} premium {m:g} {'≥' if sell else '≤'} {sl:g}"
    if tp and (m <= tp if sell else m >= tp):
        return f"Option target: {name} premium {m:g} {'≤' if sell else '≥'} {tp:g}"
    return None


def _poll_orders(kind, t, name, e, l):
    """Live leg with Delta orders: books a filled order, cancels its sibling (and both when the leg is
    already closed here). An order cancelled on Delta without a fill falls back to the monitor's watch."""
    b = ot._broker()
    pid = e.get("product_id")
    back = "buy" if e["action"] == "sell" else "sell"
    for key in ("sl", "tp"):
        oid = e.get(f"{key}_order")
        if not oid:
            continue
        o = b.get_order(oid) or {}
        state = o.get("state")
        filled = int(float(o.get("size") or 0)) - int(float(o.get("unfilled_size") or 0))
        if state in ("closed", "cancelled") and filled > 0:
            price = float(o.get("average_fill_price") or 0) or (e.get(key) or 0)
            fee = abs(float(o.get("paid_commission") or 0))
            ot._record_fill("live", om.product(e["symbol"]), back, filled, price, fee, o, LEG_SOURCE,
                            f"{_name(kind, t)} #{t.id} {name} {'stop-loss' if key == 'sl' else 'target'} on Delta")
            other = "tp" if key == "sl" else "sl"
            if e.get(f"{other}_order"):
                _cancel(b, pid, e[f"{other}_order"])
            text = (f"Option {'stop-loss' if key == 'sl' else 'target'} filled on Delta: {back} {filled}x "
                    f"{e['symbol']} @ {price:g}")
            e.update(status="hit", note=text, sl_order=None, tp_order=None, hit_at=_now().isoformat())
            rm.log_decision(t.underlying, "TRADE_CONTROL", f"{_name(kind, t)} #{t.id} {name}: {text}",
                            {"trade_id": t.id, "kind": kind}, strategy=_strategy(kind))
            if kind == "dp" and not t.strategy:
                dp._finish_if_done(t.id)
            return True
        if state == "cancelled":
            e[f"{key}_order"] = None
            e["note"] = f"The {'stop-loss' if key == 'sl' else 'target'} order was cancelled on Delta - now watched by the bot."
    if l is None:
        e.update(_cancel_orders(e), status="done", note=e.get("note") or "Leg closed - Delta orders cancelled")
    return True


def _check_leg_levels():
    with db.begin() as conn:
        rows = conn.execute(select(trade_controls).where(trade_controls.c.leg_levels.isnot(None))).all()
    marks = {}
    for r in rows:
        if not any((e or {}).get("status") == "active" for e in (r.leg_levels or {}).values()):
            continue
        try:
            with _leg_lock:
                fresh = _row(r.kind, r.trade_id)
                lv = dict(fresh.leg_levels or {})
                t = _trade(r.kind, r.trade_id)
                open_legs = {l["leg"]: l for l in _open_legs_now(r.kind, t)} if _live(r.kind, t) else {}
                changed = False
                for name, e in list(lv.items()):
                    if (e or {}).get("status") != "active":
                        continue
                    e = dict(e)
                    l = open_legs.get(name)
                    if e.get("sl_order") or e.get("tp_order"):
                        changed |= _poll_orders(r.kind, t, name, e, l)
                    elif l is None:
                        e.update(status="done", note=e.get("note") or "Leg closed")
                        changed = True
                    elif _expired(t):
                        continue         # settles by itself at Delta's settlement price
                    else:
                        u = t.underlying
                        if u not in marks:
                            marks[u] = _marks(u)
                        m = marks[u].get(l["symbol"])
                        hit = _leg_hit(name, e, m) if m else None
                        if hit:
                            res = close_leg(r.kind, t.id, name, hit)
                            e.update(status="hit", note=f"{hit} - {res.get('message', '')}"[:300],
                                     hit_at=_now().isoformat())
                            changed = True
                            rm.log_decision(t.underlying, "TRADE_CONTROL", f"{_name(r.kind, t)} #{t.id}: {hit}. "
                                            f"{res.get('message', '')}", {"trade_id": t.id, "kind": r.kind},
                                            strategy=_strategy(r.kind))
                            t = _trade(r.kind, r.trade_id)
                            open_legs = {x["leg"]: x for x in _open_legs_now(r.kind, t)} if _live(r.kind, t) else {}
                    lv[name] = e
                if changed:
                    _upsert(r.kind, r.trade_id, leg_levels=lv)
        except Exception as ex:
            key = ("leg", r.kind, r.trade_id)
            if time.time() - _state["errors"].get(key, 0) > 300:
                _state["errors"][key] = time.time()
                app_logger.log_error("trade_controls", f"Option SL / target check of {r.kind} #{r.trade_id} failed: {ex}",
                                     {"traceback": traceback.format_exc()})


# ---------------------------------------------------------------- loss e-mail
def email_settings(with_secret=False):
    v, sec = _load_setting("email")
    out = {**EMAIL_DEFAULTS, **v, "app_password": _mask(sec.get("app_password"))}
    if with_secret:
        out["_password"] = sec.get("app_password")
    return out


def save_email_settings(updates):
    v, sec = _load_setting("email")
    v = {**EMAIL_DEFAULTS, **v}
    for k in ("enabled", "gmail", "to", "threshold_usd"):
        if updates.get(k) is not None:
            v[k] = updates[k]
    v["gmail"], v["to"] = (v["gmail"] or "").strip(), (v["to"] or "").strip()
    v["threshold_usd"] = float(v["threshold_usd"])
    if v["threshold_usd"] <= 0:
        raise ControlError("The loss threshold must be above 0.")
    for k in ("gmail", "to"):
        if v[k] and ("@" not in v[k] or " " in v[k]):
            raise ControlError(f"'{v[k]}' is not an e-mail address.")
    pw = (updates.get("app_password") or "").replace(" ", "")
    if pw:
        sec["app_password"] = pw
    if updates.get("clear_password"):
        sec.pop("app_password", None)
    if v["enabled"] and not (v["gmail"] and sec.get("app_password")):
        raise ControlError("Add the Gmail address and its app password before switching the alert on.")
    _store_setting("email", v, sec)
    return email_settings()


def send_email(subject, body, s=None):
    s = s or email_settings(with_secret=True)
    if not (s["gmail"] and s.get("_password")):
        raise ControlError("Gmail address or app password missing.")
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = s["gmail"], s["to"] or s["gmail"], subject
    msg.set_content(body)
    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=20) as smtp:
            smtp.login(s["gmail"], s["_password"])
            smtp.send_message(msg)
    except smtplib.SMTPAuthenticationError:
        raise ControlError("Gmail refused the login - check the address and the 16-character app password.")
    except (smtplib.SMTPException, OSError) as e:
        raise ControlError(f"Could not send the e-mail: {e}")


def test_email():
    s = email_settings(with_secret=True)
    send_email("Trading alerts: test e-mail",
               f"This is a test. Loss alerts go to this address when an open Daily Premium, Iron Condor, Gold condor, Twin or Ladder spreads trade "
               f"is down {s['threshold_usd']:,.2f} USD or more at live prices.", s)
    return {"ok": True, "message": f"Test e-mail sent to {s['to'] or s['gmail']}."}


def _check_losses():
    s = email_settings(with_secret=True)
    if not s["enabled"] or not s.get("_password"):
        return
    limit = float(s["threshold_usd"])
    with db.begin() as conn:
        dps = conn.execute(select(dp_trades).where(dp_trades.c.status.in_(("open", "stop_hedge")))).all()
        condors = [(k, conn.execute(select(sec.trades_t).where(sec.trades_t.c.status == "open")).all())
                   for k, sec in CONDORS.items()]
        condors += [(k, conn.execute(select(T).where(T.c.status.in_(m.LIVE))).all()) for k, (m, _, T, _) in SPREADS.items()]
        sent = {(r.kind, r.trade_id) for r in conn.execute(
            select(trade_controls.c.kind, trade_controls.c.trade_id).where(trade_controls.c.loss_alert_at.isnot(None)))}
    for kind, rows in [("dp", dps)] + condors:
        for t in rows:
            key = (kind, t.id)
            if key in sent or not _live(kind, t) or time.time() - _state["mail_failed"].get(key, 0) < EMAIL_RETRY_SECONDS:
                continue
            try:
                pnl = live_pnl(kind, t)
            except Exception:
                continue
            if pnl is None or pnl > -limit:
                continue
            _upsert(kind, t.id, loss_alert_at=db.now_utc())          # first: never two e-mails for one trade
            threading.Thread(target=_mail_loss, args=(kind, t, pnl, limit, s), daemon=True).start()


def _mail_loss(kind, t, pnl, limit, s):
    name = _name(kind, t)
    try:
        spot = om.spot(t.underlying)
    except Exception:
        spot = None
    legs = "\n".join(f"  {l.get('action')} {l.get('leg')} {l.get('strike')} @ {l.get('price')}"
                     + (f" (closed @ {l['exit_price']})" if l.get("exit_price") is not None else "")
                     for l in t.legs or [])
    now_line = f"{t.underlying} now: {spot:,.2f}\n" if spot else ""
    body = (f"{name} {t.underlying} trade #{t.id} ({t.mode}) is down {-pnl:,.2f} USD at live prices "
            f"(alert threshold {limit:,.2f} USD).\n\n{now_line}"
            f"Entry price: {t.spot:,.2f}\nContracts: {t.lots}\nExpiry (UTC): {t.expiry}\nLegs:\n{legs}\n\n"
            "This is the only e-mail for this trade.")
    try:
        send_email(f"Loss alert: {name} {t.underlying} #{t.id} down {-pnl:,.0f} USD", body, s)
        rm.log_decision(t.underlying, "LOSS_ALERT", f"Loss e-mail sent for {name} #{t.id}: {pnl:,.2f} USD",
                        {"trade_id": t.id, "kind": kind}, strategy=_strategy(kind))
    except Exception as e:
        _state["mail_failed"][(kind, t.id)] = time.time()
        _upsert(kind, t.id, loss_alert_at=None)
        app_logger.log_error("trade_controls", f"Loss e-mail for {name} #{t.id} failed: {e}")
