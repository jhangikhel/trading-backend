"""
What every option strategy sizes its trades from: its own share of the starting account plus its own results
============================================================================================================
The same rule as the backtests (daily_premium_bt._report, twin_spreads_bt, combo_bt): for a trade expiring on day X

    capital = capital_pct % of the starting account + the strategy's own P&L of its trades that expired before X

so one strategy's wins and losses never change another's sizes, and all of a day's trades are sized from the same
amount. The starting account:

  paper  the paper starting balance (risk settings); every settled paper trade in the strategy's table counts.
         A paper reset clears the trades, so the sizes start again from the starting balance;
  live   the account's USD balance recorded the first time a live strategy needed it (dp_settings row LIVE_ID, with
         the time and the Delta environment); the strategy's live trades opened since then count. Never more than
         the balance available now. After a deposit or a withdrawal: restart_live() records the balance again
         (Strategy control -> Restart sizing).

The fixed amounts (Daily premium's capital_usd, the condors' account_usd) keep their own rules.
"""
import threading
from datetime import datetime

from sqlalchemy import func, select

import db
import risk_manager as rm
from db import dp_settings

LIVE_ID = 4              # dp_settings row (1 = same-day strategy, 2 = overnight, 3 = 21:30 trend)
DONE = ("expired", "take_profit", "stop_loss", "closed")   # a trade that has ended with its result
ANY = object()           # tables that hold one strategy only
_lock = threading.Lock()


def own_pnl(table, mode, before, strategy=ANY, since=None):
    """P&L (USD, after fees) of the strategy's ended trades in `mode` that expired before the UTC day `before`
    ('YYYY-MM-DD'). strategy: dp_trades.strategy (None = the same-day trades). since: opened from this time on."""
    c = table.c
    q = select(func.coalesce(func.sum(c.pnl_usd), 0.0)).where(
        c.mode == mode, c.status.in_(DONE), c.pnl_usd.isnot(None), c.trade_day < before)
    if strategy is not ANY:
        q = q.where(c.strategy.is_(None) if strategy is None else c.strategy == strategy)
    if since is not None:
        q = q.where(c.opened_at >= since)
    with db.begin() as conn:
        return float(conn.execute(q).scalar() or 0.0)


# ---------------------------------------------------------------- the live starting balance
def _saved():
    with db.begin() as conn:
        row = conn.execute(select(dp_settings.c.settings).where(dp_settings.c.id == LIVE_ID)).first()
    d = row.settings if row and isinstance(row.settings, dict) else {}
    return d if d.get("base") and d.get("since") else None


def _record(wallet):
    now = db.now_utc()
    d = {"base": round(float(wallet["total"]), 2), "since": now.isoformat(), "environment": wallet.get("environment")}
    with db.begin() as conn:
        done = conn.execute(dp_settings.update().where(dp_settings.c.id == LIVE_ID)
                            .values(settings=d, updated_at=now)).rowcount
        if not done:
            conn.execute(dp_settings.insert().values(id=LIVE_ID, settings=d, updated_at=now))
    rm.log_decision("OPTIONS", "OPTION_CAPITAL_START", f"Live option strategies now size from their share of "
                    f"{d['base']:.2f} USD (the account's balance now) plus their own results from now on.", d,
                    strategy="options")
    return d


def live_start(wallet):
    """The recorded live starting balance {base, since, environment}; recorded now when there is none yet or the
    API key is of another Delta environment. None while the account is empty."""
    with _lock:
        d = _saved()
        if d and d.get("environment") == wallet.get("environment"):
            return d
        return _record(wallet) if wallet["total"] > 0 else None


def restart_live():
    """Record the live balance as the starting balance again: every live option strategy sizes from its share of
    it plus its results from now on. ValueError when the balance can't be read or is empty."""
    import daily_premium as dp
    w, why = dp.live_wallet()
    if w is None:
        raise ValueError(f"The live balance could not be read ({why}).")
    if w["total"] <= 0:
        raise ValueError("The live account has no USD balance.")
    with _lock:
        return _record(w)


def info():
    """For Strategy control: the starting balances ({live: None until the first live use})."""
    return {"paper": float(rm.get_config()["paper_starting_equity"]), "live": _saved()}


# ---------------------------------------------------------------- the capital
def capital(share_pct, mode, table, before, strategy=ANY):
    """(USD or None, info) the strategy sizes a trade expiring on the UTC day `before` from (see the module's
    notes). info: source, start (its share of the starting account), pnl (its own results since), account (the
    starting account), since; live also equity (the available balance) and capped_by_balance. None: the live
    balance can't be read (info source says why)."""
    share = float(share_pct) / 100
    if mode != "live":
        base, since = float(rm.get_config()["paper_starting_equity"]), None
        out = {"source": "own results", "account": base}
    else:
        import daily_premium as dp
        w, why = dp.live_wallet()
        if w is None:
            return None, {"source": why, "equity": None}
        start = live_start(w)
        if start is None:
            return 0.0, {"source": "own results", "equity": w["available"], "account": 0.0, "start": 0.0, "pnl": 0.0}
        base, since = float(start["base"]), datetime.fromisoformat(start["since"])
        out = {"source": "own results", "account": base, "since": start["since"][:10], "equity": w["available"]}
    pnl = own_pnl(table, mode, before, strategy, since)
    cap = max(base * share + pnl, 0.0)
    out.update(start=round(base * share, 2), pnl=round(pnl, 2))
    if mode == "live" and w["available"] < cap:
        out["capped_by_balance"] = w["available"]
        cap = max(w["available"], 0.0)
    return cap, out
