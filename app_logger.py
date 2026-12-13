"""
Centralized Application Logging (JSON-based)
===============================================
A lightweight, dependency-free structured logger for the whole app -
distinct from risk_manager.py's trading decision log (which is specifically
about buy/sell/skip reasoning for the scheduler). This module captures
general application events and errors from anywhere in the codebase: API
request failures, report/backtest/chart generation errors, scheduler
lifecycle events, credential/mode/config changes, etc.

Every event is appended as one JSON object per line to
trading_data/app_logs.jsonl (JSON Lines - cheap to append, cheap to tail,
never requires rewriting the whole file). get_logs() reads it back with
optional level/source/text-search/time-range filtering for the dashboard's
Logs page.
"""
import json
import os
import threading
from datetime import datetime, timezone

TRADING_DATA_DIR = os.path.join(os.path.dirname(__file__), "trading_data")
os.makedirs(TRADING_DATA_DIR, exist_ok=True)
LOG_FILE = os.path.join(TRADING_DATA_DIR, "app_logs.jsonl")

LEVELS = ("INFO", "WARNING", "ERROR")

# A plain in-process lock is sufficient here (single uvicorn worker process,
# as used throughout this project) - avoids any extra dependency just to
# serialize appends from different request-handling threads.
_lock = threading.Lock()

# Cap how many lines we'll ever scan/keep to protect against the log file
# growing unbounded over a long-running deployment - oldest entries beyond
# this are silently dropped the next time the file is rewritten (see
# clear_logs(), which a very large file will naturally benefit from).
MAX_LINES_SCANNED = 5000


def log_event(level, source, message, details=None):
    """Appends one structured log entry. `level` should be one of LEVELS,
    `source` is a short tag for where the event came from (e.g. "report",
    "scheduler", "backtest", "credentials"), `message` is human-readable,
    and `details` is an optional JSON-serializable dict with extra context
    (e.g. a traceback string, request params, counts)."""
    level = level.upper() if level else "INFO"
    if level not in LEVELS:
        level = "INFO"
    entry = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "level": level,
        "source": source,
        "message": str(message),
        "details": details,
    }
    line = json.dumps(entry, default=str)
    with _lock:
        with open(LOG_FILE, "a") as f:
            f.write(line + "\n")
    return entry


def log_info(source, message, details=None):
    return log_event("INFO", source, message, details)


def log_warning(source, message, details=None):
    return log_event("WARNING", source, message, details)


def log_error(source, message, details=None):
    return log_event("ERROR", source, message, details)


def get_logs(limit=200, level=None, source=None, search=None, since=None, until=None):
    """Returns the most recent matching log entries (newest first). All
    filters are optional and combine with AND. `since`/`until` are ISO
    timestamp strings compared lexicographically (safe since all entries
    use the same ISO-8601 UTC format)."""
    if not os.path.exists(LOG_FILE):
        return []

    with _lock:
        with open(LOG_FILE, "r") as f:
            lines = f.readlines()

    # Only scan the most recent MAX_LINES_SCANNED raw lines for performance
    # on a long-running deployment - filtering further down to `limit` below.
    lines = lines[-MAX_LINES_SCANNED:]

    level = level.upper() if level and level != "ALL" else None
    search_lower = search.lower() if search else None

    results = []
    for line in reversed(lines):
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        if level and entry.get("level") != level:
            continue
        if source and source != "ALL" and entry.get("source") != source:
            continue
        if search_lower and search_lower not in json.dumps(entry).lower():
            continue
        if since and entry.get("ts", "") < since:
            continue
        if until and entry.get("ts", "") > until:
            continue
        results.append(entry)
        if len(results) >= limit:
            break
    return results


def clear_logs():
    """Truncates the log file. Also serves as a natural way to cap disk
    usage on a long-running deployment."""
    with _lock:
        open(LOG_FILE, "w").close()
