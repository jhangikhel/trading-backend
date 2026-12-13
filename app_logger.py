"""
Centralized Application Logging (database-backed)
=================================================
A lightweight structured logger for the whole app -
distinct from risk_manager.py's trading decision log (which is specifically
about buy/sell/skip reasoning for the scheduler). This module captures
general application events and errors from anywhere in the codebase: API
request failures, report/backtest/chart generation errors, scheduler
lifecycle events, credential/mode/config changes, etc.

Every event is one row in the app_logs table (db.py). get_logs() reads it
back with optional level/source/text-search/time-range filtering for the
dashboard's Logs page.
"""
import sys
import traceback
from datetime import datetime, timezone

from sqlalchemy import Text, cast, func, or_, select

import db
from db import app_logs

LEVELS = ("INFO", "WARNING", "ERROR")

# Rows older than the newest MAX_ROWS are pruned now and then, so the table
# can't grow without bound on a long-running deployment.
MAX_ROWS = 50000
_writes = 0


def log_event(level, source, message, details=None):
    """Stores one structured log entry. `level` should be one of LEVELS,
    `source` is a short tag for where the event came from (e.g. "report",
    "scheduler", "backtest", "credentials"), `message` is human-readable,
    and `details` is an optional JSON-serializable dict with extra context
    (e.g. a traceback string, request params, counts).

    Never raises: if the database is unreachable the entry goes to stderr
    (the systemd journal) instead, so logging can't break a request."""
    global _writes
    level = level.upper() if level else "INFO"
    if level not in LEVELS:
        level = "INFO"
    ts = datetime.now(timezone.utc)
    entry = {"ts": ts.isoformat(), "level": level, "source": source, "message": str(message), "details": details}
    try:
        with db.begin() as conn:
            conn.execute(app_logs.insert().values(ts=ts, level=level, source=str(source)[:50],
                                                  message=str(message), details=details))
            _writes += 1
            if _writes % 500 == 0:
                cutoff = conn.execute(select(app_logs.c.id).order_by(app_logs.c.id.desc())
                                      .offset(MAX_ROWS).limit(1)).scalar()
                if cutoff:
                    conn.execute(app_logs.delete().where(app_logs.c.id <= cutoff))
    except Exception:
        print(f"[app_logger] could not store log entry: {db.dumps(entry)}", file=sys.stderr)
        traceback.print_exc()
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
    timestamps."""
    q = select(app_logs).order_by(app_logs.c.id.desc()).limit(limit)
    if level and level.upper() != "ALL":
        q = q.where(app_logs.c.level == level.upper())
    if source and source != "ALL":
        q = q.where(app_logs.c.source == source)
    if search:
        pattern = f"%{search.lower()}%"
        q = q.where(or_(func.lower(app_logs.c.message).like(pattern),
                        func.lower(app_logs.c.source).like(pattern),
                        func.lower(cast(app_logs.c.details, Text)).like(pattern)))
    if since:
        q = q.where(app_logs.c.ts >= since)
    if until:
        q = q.where(app_logs.c.ts <= until)
    with db.begin() as conn:
        rows = conn.execute(q).all()
    return [{"ts": db.iso(r.ts), "level": r.level, "source": r.source,
             "message": r.message, "details": r.details} for r in rows]


def clear_logs():
    """Deletes every log entry."""
    with db.begin() as conn:
        conn.execute(app_logs.delete())
