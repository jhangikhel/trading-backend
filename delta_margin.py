"""Capital used: the margin Delta Exchange blocks for a trade (display only - nothing here sizes,
checks or blocks a trade).

Live trades: Delta's own figure, the `margin` of each open position (GET /v2/positions/margined).
Strategy trades placed in live mode (DP Overnight, DP Trend 21:30, Iron condor, Gold condor, Twin / Ladder
spreads) too.
The liquidation guard's live pass reads the positions every 15 s; refresh_live() stores their margin
at most once a minute on the futures position, the option position and the Daily premium / condor /
Ask AI trade that holds them. The last read stays on the trade after it closes.

Paper trades, and live ones until the first read: worked out from Delta's margin rates in its
product list (GET /v2/products/{symbol}), so it is an estimate:
  - a bought option: the premium paid (price x contract value x contracts);
  - a sold option: the premium plus initial_margin % (+ its per-contract scaling) of the coin
    price, x contract value x contracts (Delta doesn't publish whether it counts the premium:
    counting it gives the higher figure);
  - a future: entry value / leverage, Delta's isolated margin (risk_manager / tables_api).
"""
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import requests
from sqlalchemy import select

import app_logger
import db
import fetch_data
from db import ai_trades, dp_trades, gc_trades, ic_trades, ls_trades, option_positions, positions, ts_trades

PRODUCT_SECONDS = 3600           # a live product's rates are read again after an hour (expired: never)
MISSING_SECONDS = 24 * 3600      # a symbol Delta doesn't know is not asked again for a day
FAILED_SECONDS = 300             # Delta couldn't be reached: ask again after 5 minutes
REFRESH_SECONDS = 60             # live margin stored at most once a minute
FETCH_CAP = 40                   # products read per page request (the backfill reads the rest)
LIVE_STATUSES = ("open", "stop_hedge")

_products = {}                   # symbol -> (read at, how long it is good for, rates or None)
_plock = threading.Lock()
_last_refresh = {"at": 0.0}


# ---------------------------------------------------------------- Delta's rates
def cached(symbol):
    """Whether the rates of `symbol` are at hand (no request to Delta needed)."""
    with _plock:
        hit = _products.get(symbol)
    return hit is not None and time.time() - hit[0] < hit[1]


def _rate(v):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f == f and f >= 0 else None


def rates(symbol):
    """{"im", "scale", "cv", "taker", "maker", "funding_s"} of an option or future: Delta's initial
    margin %, its scaling per contract, the contract value, the taker / maker fee rates (None if
    not listed) and the funding interval in seconds (perpetuals, else None). None when Delta can't
    be read or doesn't know the symbol. Also the fee rates' source (delta_costs.py)."""
    with _plock:
        hit = _products.get(symbol)
    if hit is not None and time.time() - hit[0] < hit[1]:
        return hit[2]
    got, keep = None, FAILED_SECONDS
    try:
        resp = requests.get(f"{fetch_data.BASE}/products/{symbol}", timeout=8)
        if resp.status_code in (400, 404):
            keep = MISSING_SECONDS
        elif resp.ok:
            p = (resp.json() or {}).get("result") or {}
            cv = float(p.get("contract_value") or 0)
            if cv > 0:
                specs = p.get("product_specs") or {}
                got = {"im": float(p.get("initial_margin") or 0),
                       "scale": float(p.get("initial_margin_scaling_factor") or 0), "cv": cv,
                       "taker": _rate(p.get("taker_commission_rate")),
                       "maker": _rate(p.get("maker_commission_rate")),
                       "funding_s": _rate(specs.get("rate_exchange_interval")) or None}
                keep = float("inf") if p.get("state") == "expired" else PRODUCT_SECONDS
    except Exception:
        pass
    with _plock:
        _products[symbol] = (time.time(), keep, got)
    return got


def prefetch(symbols, cap=FETCH_CAP, workers=8):
    """Reads the rates of the symbols not cached yet (at most `cap`, None = all), in parallel."""
    todo = [s for s in dict.fromkeys(symbols) if s and not cached(s)]
    if cap is not None:
        todo = todo[:cap]
    if todo:
        with ThreadPoolExecutor(max_workers=min(workers, len(todo))) as ex:
            list(ex.map(rates, todo))


def option_leg(r, action, contracts, price, spot):
    """Margin of one option leg from Delta's rates `r`: bought = premium paid; sold = premium +
    (initial margin % + scaling x contracts) of the coin price. Per coin x contract value x contracts."""
    try:
        n = abs(float(contracts or 0))
        price = float(price or 0)
    except (TypeError, ValueError):
        return None
    if not r or n <= 0:
        return None
    if action in ("buy", "long"):
        return price * r["cv"] * n
    if not spot:
        return None
    im = (r["im"] + r["scale"] * n) / 100
    return (price + im * float(spot)) * r["cv"] * n


def legs_estimate(legs, lots, spot):
    """A Daily premium / condor trade at entry: the sum over its legs (`lots` contracts each).
    None when a leg's rates can't be read."""
    total = 0.0
    for leg in legs or []:
        v = option_leg(rates(leg.get("symbol")), leg.get("action"), lots, leg.get("price"), spot)
        if v is None:
            return None
        total += v
    return total if legs else None


def option_estimate(symbol, side, contracts, entry_price, spot):
    """An option position: the margin from Delta's rates (see option_leg)."""
    return option_leg(rates(symbol), side, contracts, entry_price, spot)


# ---------------------------------------------------------------- trades without a margin yet
def _wants(t):
    return (t.get("margin_usd") is None and (t.get("lots") or 0) > 0 and t.get("spot")
            and isinstance(t.get("legs"), list) and t["legs"])


def fill_trades(table, items, cap=FETCH_CAP, workers=8):
    """Daily premium / condor / Ask AI / Twin spreads trade dicts (dp_trades, ic_trades, gc_trades, ai_trades,
    ts_trades rows) with no margin yet:
    works it out from Delta's rates at entry, stores it (margin_src "estimate") and sets it on the
    dicts. Reads at most `cap` products a call: the rest get theirs on a later call or from the
    backfill. Never raises."""
    try:
        todo = [t for t in items if _wants(t)]
        if not todo:
            return items
        prefetch([leg.get("symbol") for t in todo for leg in t["legs"]], cap=cap, workers=workers)
        now = db.now_utc()
        done = []
        for t in todo:
            if not all(cached(leg.get("symbol")) for leg in t["legs"]):
                continue
            v = legs_estimate(t["legs"], t["lots"], t["spot"])
            if v is None:
                continue
            t.update(margin_usd=round(v, 4), margin_src="estimate", margin_at=db.iso(now))
            done.append((t["id"], round(v, 4)))
        if done:
            with db.begin() as conn:
                for tid, v in done:
                    conn.execute(table.update().where(table.c.id == tid, table.c.margin_usd.is_(None))
                                 .values(margin_usd=v, margin_src="estimate", margin_at=now))
    except Exception as e:
        app_logger.log_warning("delta_margin", f"Capital used: couldn't work out the margin: {e}")
    return items


def fill_option_positions(items):
    """Open option position dicts (option_positions rows with the live `spot`) with no margin yet,
    e.g. opened before this was recorded: estimated at the current coin price and stored."""
    try:
        todo = [v for v in items if v.get("margin_usd") is None and v.get("status") == "open"
                and v.get("spot") and v.get("contracts")]
        if not todo:
            return items
        prefetch([v["product_symbol"] for v in todo])
        now = db.now_utc()
        done = []
        for v in todo:
            m = option_estimate(v["product_symbol"], v["side"], v["contracts"], v["entry_price"], v["spot"])
            if m is None:
                continue
            v.update(margin_usd=round(m, 4), margin_src="estimate", margin_at=db.iso(now))
            done.append((v["id"], round(m, 4)))
        if done:
            with db.begin() as conn:
                for pid, m in done:
                    conn.execute(option_positions.update().where(option_positions.c.id == pid,
                                                                 option_positions.c.margin_usd.is_(None))
                                 .values(margin_usd=m, margin_src="estimate", margin_at=now))
    except Exception as e:
        app_logger.log_warning("delta_margin", f"Capital used: couldn't estimate option margins: {e}")
    return items


def start_backfill(delay=60):
    """In the background: works out the margin of every Daily premium / condor / Ask AI / Twin / Ladder spreads trade that has none
    (trades from before it was recorded), a few at a time so Delta isn't asked too fast."""
    threading.Thread(target=_backfill, args=(delay,), name="margin-backfill", daemon=True).start()


def _backfill(delay, batch=20, pause=3.0):
    time.sleep(delay)
    filled = 0
    try:
        for table in (dp_trades, ic_trades, gc_trades, ai_trades, ts_trades, ls_trades):
            last_id = 0
            while True:
                with db.begin() as conn:
                    rows = conn.execute(select(table.c.id, table.c.lots, table.c.spot, table.c.legs)
                                        .where(table.c.margin_usd.is_(None), table.c.lots > 0,
                                               table.c.spot.isnot(None), table.c.id > last_id)
                                        .order_by(table.c.id).limit(batch)).all()
                if not rows:
                    break
                last_id = rows[-1].id
                items = [dict(r._mapping, margin_usd=None) for r in rows]
                fill_trades(table, items, cap=None, workers=4)
                filled += sum(1 for t in items if t.get("margin_usd") is not None)
                time.sleep(pause)
    except Exception as e:
        app_logger.log_warning("delta_margin", f"Capital used backfill stopped: {e}")
    if filled:
        app_logger.log_info("delta_margin", f"Capital used: margin worked out for {filled} earlier trade(s)")


# ---------------------------------------------------------------- live: Delta's own figure
def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _share(on_delta, symbol, contracts):
    """Delta's margin for `contracts` of `symbol`: the position's margin, pro rata when the Delta
    position is bigger (another trade holds the same contract). None when it isn't open on Delta."""
    p = on_delta.get(symbol)
    if p is None:
        return None
    margin, size = _num(p.get("margin")), abs(_num(p.get("size")) or 0)
    if margin is None or size <= 0:
        return None
    n = abs(float(contracts or 0)) or size
    return margin * min(1.0, n / size)


def refresh_live(on_delta, live_futures=(), force=False):
    """Stores Delta's margin (`on_delta`: {product_symbol: position} from GET /positions/margined) on
    the open live futures positions, option positions and Daily premium / condor / Ask AI trades - at most
    once a minute. A trade none of whose contracts is open on Delta keeps its last value."""
    if not force and time.time() - _last_refresh["at"] < REFRESH_SECONDS:
        return
    _last_refresh["at"] = time.time()
    now = db.now_utc()
    with db.begin() as conn:
        for p in live_futures:
            m = _share(on_delta, p["symbol"], None)
            if m is not None:
                conn.execute(positions.update().where(positions.c.symbol == p["symbol"])
                             .values(margin_usd=round(m, 4), margin_at=now))
        for r in conn.execute(select(option_positions.c.id, option_positions.c.product_symbol,
                                     option_positions.c.contracts)
                              .where(option_positions.c.status == "open", option_positions.c.mode == "live")).all():
            m = _share(on_delta, r.product_symbol, r.contracts)
            if m is not None:
                conn.execute(option_positions.update().where(option_positions.c.id == r.id)
                             .values(margin_usd=round(m, 4), margin_src="delta", margin_at=now))
        for table in (dp_trades, ic_trades, gc_trades, ai_trades, ts_trades, ls_trades):
            for t in conn.execute(select(table.c.id, table.c.lots, table.c.legs)
                                  .where(table.c.mode == "live", table.c.status.in_(LIVE_STATUSES))).all():
                parts = [_share(on_delta, leg.get("symbol"), t.lots) for leg in (t.legs or [])]
                parts = [m for m in parts if m is not None]
                if parts:
                    conn.execute(table.update().where(table.c.id == t.id)
                                 .values(margin_usd=round(sum(parts), 4), margin_src="delta", margin_at=now))


def live_due():
    """Whether refresh_live has work now: a minute since the last refresh and a live option position or
    Daily premium / condor trade open (the live pass then reads Delta's positions even in paper mode)."""
    if time.time() - _last_refresh["at"] < REFRESH_SECONDS:
        return False
    if any_live_open():
        return True
    _last_refresh["at"] = time.time()      # nothing live: look again in a minute
    return False


def any_live_open():
    """Whether a live option position or Daily premium / condor / Ask AI trade is open."""
    with db.begin() as conn:
        if conn.execute(select(option_positions.c.id).where(option_positions.c.status == "open",
                                                            option_positions.c.mode == "live").limit(1)).first():
            return True
        for table in (dp_trades, ic_trades, gc_trades, ai_trades, ts_trades, ls_trades):
            if conn.execute(select(table.c.id).where(table.c.mode == "live",
                                                     table.c.status.in_(LIVE_STATUSES)).limit(1)).first():
                return True
    return False
