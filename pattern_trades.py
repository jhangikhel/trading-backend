"""
Price Action patterns - paper only
==================================
Takes the signals of pattern_trades_bt.py (4-hour double top / bottom (and box) breaks with the trend, filtered by the
option chain on BTC and ETH) on live prices and follows them on paper. Separate from the Price Action strategy: its own
settings (pp_settings), trades (pp_trades), thread and page; nothing here reads or changes that strategy.

This strategy never trades real money: there is no order code here, every trade is written with mode "paper", and
save_settings refuses any other mode.

Entry: with the retest setting on (the default), at the close of the 1H candle that confirms a retest of the broken
level (pattern_trades_bt.find_retest): every 1H close, the breaks of the last RETEST_HOURS are worked out again from the
candles, so a restart loses nothing; signal_t is then that 1H close, the break's own time is in details. With it off, at
the close of the 4H candle that breaks out. Once per close and coin, CHECK_DELAY_S after it, at the live ask (buy) or bid (sell). Something missing
(the candle, a quote) is tried again until WINDOW_S after the close, then given up; a signal that was not taken leaves a
"skipped" row that says why. One open trade per coin. Size: risk_pct % of capital_usd plus this strategy's own results,
rounded down to whole contracts.

Exits: the closed 1-minute candles since the entry go through strategy_core.step_exits (as the backtest's 1H candles),
so nothing is missed over a restart: the trade's state and the time it was checked to are kept in its details. Booked
after Delta's fees and half of extra_cost_r (the exit's part of the spread; the entry already paid it).
"""
import math
import threading
import time
from datetime import datetime, timezone

import requests
from sqlalchemy import func, insert, select, update

import app_logger
import contracts
import db
import fetch_data
import pattern_trades_bt as pt
import risk_manager as rm
import strategy_core as sc
from db import pp_settings, pp_trades

STRATEGY = "pattern_trades"
NAME = "Price Action patterns"
MODE = "paper"           # the only one
SETTINGS_ID = 1
CHECK_DELAY_S = 60       # after the close: its candle and the options' prices are out
WINDOW_S = 600           # no entry later than this after the close
CHECK_SECONDS = 15
MANAGE_EVERY_S = 60      # one look at an open trade per minute
SAVE_EVERY_S = 900       # the time checked to is written this often when nothing else changed
CANDLES = 1000           # 1-minute candles per request
LIVE = ("open",)
DONE = ("take_profit", "stop_loss", "closed")

_thread = {"t": None}
_lock = threading.RLock()        # an open trade is changed by one caller at a time (the loop, a close by hand)
_decided = {}                    # {symbol: the candle close already decided}
_waiting = {}                    # {symbol: its breaks that wait for the retest, at the last check}
_state = {}                      # {trade id: {"st": exit state, "seen": last look, "saved": last write, "price": last}}


class NotReady(Exception):
    """A price that may still come: tried again on the next pass."""


def _iso(t):
    return datetime.fromtimestamp(t, timezone.utc).isoformat()


# ---------------------------------------------------------------- settings
def _load():
    with db.begin() as conn:
        row = conn.execute(select(pp_settings.c.settings).where(pp_settings.c.id == SETTINGS_ID)).first()
    d = row.settings if row and isinstance(row.settings, dict) else {}
    return {**{k: d.get(k, v) for k, v in pt.DEFAULTS.items()}, "mode": MODE}, row is not None


def get_settings():
    return _load()[0]


def _write(s, exists, text):
    with db.begin() as conn:
        if exists:
            conn.execute(update(pp_settings).where(pp_settings.c.id == SETTINGS_ID).values(
                settings=s, updated_at=db.now_utc()))
        else:
            conn.execute(insert(pp_settings).values(id=SETTINGS_ID, settings=s, updated_at=db.now_utc()))
    rm.log_decision("ALL", "PATTERN_TRADES_SETTINGS", f"{text}: {s}", s, strategy=STRATEGY)
    return s


def save_settings(updates):
    """The settings with these updates. ValueError for a bad value, or a mode other than paper."""
    cur, exists = _load()
    updates = dict(updates or {})
    if updates.pop("mode", None) not in (None, MODE):
        raise ValueError(f"{NAME} is paper only: it cannot trade live.")
    return _write({**pt.clean_settings(updates, cur), "mode": MODE}, exists, f"{NAME} settings")


def reset_settings():
    """The tested defaults; on / off stays as it is (Strategy control)."""
    cur, exists = _load()
    return _write({**pt.DEFAULTS, "enabled": cur["enabled"], "mode": MODE}, exists,
                  f"{NAME} settings reset to the defaults")


def balance(s=None):
    """What risk_pct is taken of: capital_usd plus this strategy's closed results."""
    s = s or get_settings()
    c = pp_trades.c
    with db.begin() as conn:
        pnl = conn.execute(select(func.coalesce(func.sum(c.pnl_usd), 0.0)).where(
            c.status.in_(DONE), c.mode == MODE)).scalar()
    return float(s["capital_usd"]) + float(pnl or 0.0)


# ---------------------------------------------------------------- live prices
def _quote(symbol):
    """(best bid, best ask), or NotReady."""
    q = (fetch_data.fetch_ticker(symbol) or {}).get("quotes") or {}
    try:
        bid, ask = float(q.get("best_bid") or 0), float(q.get("best_ask") or 0)
    except (TypeError, ValueError):
        bid = ask = 0
    if not (0 < bid <= ask):
        raise NotReady("No live bid / ask.")
    return bid, ask


def minute_candles(symbol, a, b):
    """The 1-minute candles starting in [a, b), oldest first: [{t, open, high, low, close}]."""
    r = requests.get(f"{fetch_data.BASE}/history/candles", timeout=20,
                     params={"resolution": "1m", "symbol": symbol, "start": int(a), "end": int(b)})
    r.raise_for_status()
    rows = {int(x["time"]): x for x in r.json().get("result") or []}
    return [{"t": t, **{k: float(rows[t][k]) for k in ("open", "high", "low", "close")}}
            for t in sorted(rows) if a <= t < b]


# ---------------------------------------------------------------- entry
def last_close(now, sec=pt.H4):
    return int(now) // sec * sec


def next_check(now=None, retest=False):
    """The next close a signal may enter at (one whose window is still open counts): of a 1H candle with retest."""
    now = time.time() if now is None else now
    if retest:
        T = last_close(now, pt.H1)
        return T if now < T + WINDOW_S else T + pt.H1
    T = last_close(now)
    while T // pt.H1 % 24 in pt.SKIP_CLOSE_HOURS or now >= T + WINDOW_S:
        T += pt.H4
    return T


def _insert(sig, s, status, **kw):
    now = db.now_utc()
    with db.begin() as conn:
        r = conn.execute(insert(pp_trades).values(
            symbol=sig["symbol"], underlying=pt.coin(sig["symbol"]), mode=MODE, status=status, side=sig["side"],
            pattern=sig["pattern"], signal_t=sig["T"], signal_price=sig["price"], trade_day=pt._day(sig["T"]),
            entry_hour=sig["T"] // pt.H1 % 24, opened_at=now, closed_at=None if status in LIVE else now,
            **{"sl": sig["sl"], **kw}))
        return r.inserted_primary_key[0]


def _skip(sig, s, why, **kw):
    tid = _insert(sig, s, "skipped", note=why, **kw)
    rm.log_decision(sig["symbol"], "PATTERN_TRADES_SKIP",
                    f"{NAME} #{tid} {sig['side']} {pt.PATTERNS[sig['pattern']]} skipped: {why}", {"trade_id": tid},
                    strategy=STRATEGY)


def _free(symbol, T):
    """Whether the coin may enter at the close T: no open trade, the last one over in time, T not used yet."""
    c = pp_trades.c
    with db.begin() as conn:
        rows = conn.execute(select(c.status, c.signal_t, c.exit_t).where(c.symbol == symbol).order_by(
            c.id.desc()).limit(20)).all()
    if any(r.status in LIVE or r.signal_t == T for r in rows):
        return False
    return all(T >= pt.free_again(r.exit_t) for r in rows if r.exit_t)


def _breaks(symbol, T4, s, first_T):
    """The coin's breaks from the close first_T to the last 4H close T4, oldest first."""
    d4 = pt.candles(symbol, "4h", T4 - pt.WARM_BARS * pt.H4, T4)
    if not len(d4) or int(d4["t"].iloc[-1]) != T4 - pt.H4:
        raise NotReady("The 4H candle is not out yet.")
    n = (T4 - first_T) // pt.H4 + 1
    return [{**x, "symbol": symbol} for x in pt.signals(d4, max(len(d4) - n, 0))
            if first_T <= x["T"] <= T4 and s[x["pattern"]]]


def retests(symbol, T, s):
    """(signals to enter at the 1H close T, breaks still waiting for their retest) of a coin."""
    breaks = _breaks(symbol, last_close(T), s, last_close(T - pt.RETEST_HOURS * pt.H1 + pt.H4 - 1))
    if not breaks:
        return [], []
    rows = pt.candles(symbol, "1h", breaks[0]["T"] - 2 * pt.H1, T).to_dict("records")
    if not rows or rows[-1]["t"] != T - pt.H1:
        raise NotReady("The 1H candle is not out yet.")
    at, now, waiting = {r["t"] + pt.H1: i for i, r in enumerate(rows)}, [], []
    for sig in breaks:
        if sig["T"] not in at:
            continue
        state, k = pt.find_retest(sig, rows, at[sig["T"]])
        if state == "waiting":
            waiting.append(sig)
        elif state == "entry" and k == len(rows) - 1:
            now.append(pt.retest_signal(sig, rows[k]))
    return now, waiting


def adx_at(symbol, T):
    """The ADX of the coin's 1H candles at the close T, as the backtest works it out."""
    d1 = pt.candles(symbol, "1h", T - pt.WARM_ADX * pt.H1, T)
    if not len(d1) or int(d1["t"].iloc[-1]) != T - pt.H1:
        raise NotReady("The 1H candle is not out yet.")
    return float(pt.adx(d1)[-1])


def _enter(symbol, now, s):
    """Decide the coin's candle close whose window is open, once."""
    T = last_close(now, pt.H1 if s["retest"] else pt.H4)
    if (not T + CHECK_DELAY_S <= now < T + WINDOW_S or _decided.get(symbol) == T
            or (not s["retest"] and T // pt.H1 % 24 in pt.SKIP_CLOSE_HOURS)):
        return
    last_try = now >= T + WINDOW_S - 2 * CHECK_SECONDS
    if s["retest"]:
        sigs, _waiting[symbol] = retests(symbol, T, s)
    else:
        sigs = _breaks(symbol, T, s, T)
        _waiting.pop(symbol, None)
    if sigs and not _free(symbol, T):
        sigs = []
    if not sigs:
        _decided[symbol] = T
        return
    try:
        _take(sigs, s, T)
    except NotReady as e:
        if not last_try:
            raise
        _skip(sigs[0], s, f"{e} Tried until {WINDOW_S // 60} minutes after the close.")
    except Exception as e:
        if not last_try:
            raise
        _skip(sigs[0], s, f"No usable prices: {e}")
    _decided[symbol] = T


def _take(sigs, s, T):
    """Open the first of the candle's signals the rules accept, or leave one skipped row."""
    symbol, skew = sigs[0]["symbol"], None
    bid, ask = _quote(symbol)
    why, power = None, adx_at(symbol, T) if s["use_adx"] else None
    if power is not None and power <= s["adx_min"]:
        _skip(sigs[0], s, f"The 1-hour trend is too weak: ADX {power:.1f}, over {s['adx_min']:g} is needed.")
        return
    for sig in sigs:
        if s["use_skew"] and symbol in pt.SKEW_COINS:       # read at the break
            got = pt.skew_at(symbol, sig.get("break_T", T), sig.get("break_price", sig["price"]))
            skew = got["skew"] if got else None
            if not pt.skew_ok(sig, got):
                why = why or "The option chain leans the other way."
                continue
        price = ask if sig["side"] == "BUY" else bid
        st, no = pt.setup_at(sig, price)
        if st is None:
            why = why or no
            continue
        cv, bal = contracts.contract_value(symbol), balance(s)
        dist = abs(st["entry_price"] - st["sl"])
        lots = math.floor(max(bal, 0.0) * s["risk_pct"] / 100 / dist / cv + 1e-9)
        if lots < 1:
            why = why or "The risk per trade is too small for one contract."
            continue
        now = int(time.time())
        state = {"side": sig["side"], "entry_price": price, "sl": st["sl"], "t1": st["t1"], "t2": st["t2"],
                 "t3": st["t3"], "current_sl": st["sl"], "remaining": 1.0, "targets_hit": 0, "exits": [],
                 "entry_bar": 0, "checked_to": math.ceil(now / 60) * 60}
        tid = _insert(sig, s, "open", entry_price=price, sl=st["sl"], t1=st["t1"], t2=st["t2"], t3=st["t3"],
                      lots=lots, units=lots * cv, risk_usd=lots * cv * dist, capital_usd=bal, skew=skew,
                      details={"state": state, "bid": bid, "ask": ask,
                               "extra_cost_r": pt.setup_cost(sig, price, s["extra_cost_r"]), "level": sig["level"],
                               "break_t": sig.get("break_T"), "adx": power})
        rm.log_decision(symbol, "PATTERN_TRADES_OPEN",
                        f"{NAME} #{tid} (paper): {sig['side']} {lots} contracts of {symbol} @ {price:g} "
                        f"({pt.PATTERNS[sig['pattern']]}), stop {st['sl']:g}, targets {st['t1']:g} / {st['t2']:g} / "
                        f"{st['t3']:g}, risk {lots * cv * dist:.2f} USD", {"trade_id": tid, "skew": skew},
                        strategy=STRATEGY)
        return tid
    _skip(sigs[0], s, why, skew=skew)


# ---------------------------------------------------------------- exits
def _open_rows(trade_id=None):
    q = select(pp_trades).where(pp_trades.c.status.in_(LIVE))
    with db.begin() as conn:
        return conn.execute(q if trade_id is None else q.where(pp_trades.c.id == trade_id)).all()


def _mem(t):
    if t.id not in _state:
        _state[t.id] = {"st": dict((t.details or {})["state"]), "seen": 0, "saved": time.time(), "price": None}
    return _state[t.id]


def _save(t, m):
    m["saved"] = time.time()
    with db.begin() as conn:
        conn.execute(update(pp_trades).where(pp_trades.c.id == t.id, pp_trades.c.status.in_(LIVE)).values(
            details={**(t.details or {}), "state": m["st"]}))


def _book(t, st, exit_t, note=None):
    """The finished trade's result; its P&L, or None when it was no longer open."""
    # a copy: result() adds fields the stored state does not need
    got = pt.result({**st, "symbol": t.symbol}, t.signal_t, exit_t)
    extra = float((t.details or {}).get("extra_cost_r") or 0) / 2
    r = got["r"] - extra
    status = "take_profit" if st["targets_hit"] else "stop_loss" if st["final_exit"] == "SL" else "closed"
    with db.begin() as conn:
        n = conn.execute(update(pp_trades).where(pp_trades.c.id == t.id, pp_trades.c.status.in_(LIVE)).values(
            status=status, exit_price=got["exit_price"], exit_t=int(exit_t), exit_reason=st["exit_reason"],
            targets_hit=st["targets_hit"], r=r, pnl_usd=t.risk_usd * r, fees_usd=t.risk_usd * got["fee_r"],
            trade_day=pt._day(exit_t), note=note, details={**(t.details or {}), "state": st},
            closed_at=datetime.fromtimestamp(exit_t, timezone.utc))).rowcount
    _state.pop(t.id, None)
    if not n:
        return None
    rm.log_decision(t.symbol, "PATTERN_TRADES_DONE",
                    f"{NAME} #{t.id} {t.symbol} {status}: P&L {t.risk_usd * r:.2f} USD ({r:+.2f}R)"
                    + (f", {note[0].lower()}{note[1:]}" if note else ""),
                    {"trade_id": t.id, "pnl": t.risk_usd * r}, strategy=STRATEGY)
    return t.risk_usd * r


def _manage(t, now, force=False):
    """Follow an open trade over the 1-minute candles closed since the last look."""
    with _lock:
        rows = _open_rows(t.id)
        if not rows:
            _state.pop(t.id, None)
            return
        t, m = rows[0], _mem(rows[0])
        if not force and now - m["seen"] < MANAGE_EVERY_S:
            return
        m["seen"] = now
        st, end = m["st"], int(now - 5) // 60 * 60       # candles closed at least 5 s ago
        while st["checked_to"] < end:
            a = st["checked_to"]
            b = min(end, a + CANDLES * 60)
            changed = False
            for bar in minute_candles(t.symbol, a, b):
                close = bar["t"] + 60
                parts = len(st["exits"])
                done = sc.step_exits(st, bar, (close - t.signal_t) // pt.H1, _iso(close), hold_bars=pt.HOLD_HOURS)
                st["checked_to"], m["price"] = close, bar["close"]
                changed = changed or len(st["exits"]) != parts
                if done:
                    _book(t, st, close)
                    return
            if b < end or now - b > 600:                  # nothing newer will come for this part
                st["checked_to"] = max(st["checked_to"], b)
            if changed or now - m["saved"] >= SAVE_EVERY_S:
                _save(t, m)
            if b >= end:
                return


def close_trade(trade_id, why="Closed by hand"):
    """Close an open trade now at the live bid (a buy) or ask (a sell)."""
    with db.begin() as conn:
        t = conn.execute(select(pp_trades).where(pp_trades.c.id == trade_id)).first()
    if t is None:
        raise LookupError("Trade not found.")
    if t.status not in LIVE:
        raise ValueError("The trade is not open.")
    with _lock:
        _manage(t, time.time(), force=True)               # a stop or target reached before counts first
        rows = _open_rows(trade_id)
        if not rows:
            raise ValueError("The trade has just reached its stop or target.")
        t = rows[0]
        bid, ask = _quote(t.symbol)
        now, st = int(time.time()), _mem(t)["st"]
        sc._exit_part(st, "MANUAL", bid if t.side == "BUY" else ask, st["remaining"], _iso(now))
        sc._finish(st, _iso(now), (now - t.signal_t) // pt.H1)
        pnl = _book(t, st, now, why)
    if pnl is None:
        raise ValueError("The trade is not open.")
    return {"ok": True, "message": f"{NAME} #{t.id} {t.symbol} closed (paper): P&L {pnl:.2f} USD"}


# ---------------------------------------------------------------- loop / view
def run_pass(now=None):
    now = time.time() if now is None else now
    s = get_settings()
    jobs = [(_manage, (t, now), t.symbol) for t in _open_rows()]       # also when switched off
    jobs += [(_enter, (x, now, s), x) for x in s["symbols"]] if s["enabled"] else []
    for fn, args, symbol in jobs:                                      # one coin's error must not stop the others
        try:
            fn(*args)
        except NotReady:
            pass
        except Exception as e:
            app_logger.log_error(STRATEGY, f"{NAME} {symbol}: {e}", {"step": fn.__name__})


def _loop():
    while True:
        try:
            run_pass()
        except Exception as e:
            try:
                app_logger.log_error(STRATEGY, f"{NAME} pass failed: {e!r}")
            except Exception:
                pass
        time.sleep(CHECK_SECONDS)


def start():
    """Start the strategy's own background thread (once)."""
    if running():
        return False
    _thread["t"] = threading.Thread(target=_loop, name="pattern-trades", daemon=True)
    _thread["t"].start()
    return True


def running():
    return _thread["t"] is not None and _thread["t"].is_alive()


def _view(t):
    """An open trade with its P&L at the last 1-minute close (after the fees so far; None before the first look)."""
    m = _state.get(t.id)
    st = (m or {}).get("st") or (t.details or {}).get("state") or {}
    price, pnl = (m or {}).get("price"), None
    if price and st:
        parts = [*st["exits"], {"reason": "OPEN", "price": price, "fraction": st["remaining"]}]
        avg = sum(e["price"] * e["fraction"] for e in parts)
        got = pt.result({**{k: st[k] for k in ("side", "entry_price", "sl")}, "symbol": t.symbol, "exits": parts,
                         "exit_price": avg}, t.signal_t, time.time())
        pnl = t.risk_usd * got["r"]
    return {"id": t.id, "symbol": t.symbol, "coin": t.underlying, "side": t.side, "pattern": t.pattern,
            "pattern_name": pt.PATTERNS.get(t.pattern, t.pattern), "entry_price": t.entry_price, "sl": t.sl,
            "current_sl": st.get("current_sl"), "t1": t.t1, "t2": t.t2, "t3": t.t3,
            "targets_hit": st.get("targets_hit", 0), "left_pct": round(100 * st.get("remaining", 1)), "lots": t.lots,
            "units": t.units,
            "exits": [{k: e[k] for k in ("reason", "price", "fraction")} for e in st.get("exits") or []],
            "risk_usd": t.risk_usd, "price": price, "pnl_usd": pnl, "opened_at": db.iso(t.opened_at),
            "closes_by": _iso(t.signal_t + pt.HOLD_HOURS * pt.H1)}


def _wait_view(sig):
    """A break that waits for its retest."""
    return {"symbol": sig["symbol"], "coin": pt.coin(sig["symbol"]), "side": sig["side"], "pattern": sig["pattern"],
            "pattern_name": pt.PATTERNS[sig["pattern"]], "level": sig["level"], "sl": sig["sl"],
            "break_time": _iso(sig["T"]), "until": _iso(sig["T"] + pt.RETEST_HOURS * pt.H1)}


def waiting_view(s, now=None):
    """The breaks waiting for a retest at the last check, of the coins and patterns still switched on."""
    now = time.time() if now is None else now
    if not (s["enabled"] and s["retest"]):
        return []
    got = [x for k in s["symbols"] for x in _waiting.get(k) or [] if s[x["pattern"]]
           and now < x["T"] + pt.RETEST_HOURS * pt.H1]
    return [_wait_view(x) for x in sorted(got, key=lambda x: x["T"])]


def plan(coin):
    """What the strategy would do on `coin` (BTC, ETH, XAUT...) now, for Ask AI: its open trade, and the signal of the
    last closed 4H candle with the levels at the live price. Nothing is ordered or stored."""
    symbol = next((x for x in pt.SYMBOLS if pt.coin(x) == coin), None)
    if symbol is None:
        raise ValueError(f"{NAME} does not trade {coin}.")
    now, s = time.time(), get_settings()
    out = {"symbol": symbol, "mode": MODE, "would_trade": False, "problems": [],
           "next_check": _iso(next_check(now, s["retest"]))}
    held = [_view(t) for t in _open_rows() if t.symbol == symbol]
    if held:
        keys = ("side", "pattern_name", "entry_price", "current_sl", "t1", "t2", "t3", "targets_hit", "left_pct",
                "pnl_usd", "opened_at")
        out["open_trade"] = {k: held[0][k] for k in keys}
        out["problems"].append("A trade on this coin is already open.")
    if not s["enabled"]:
        out["problems"].append("The strategy is switched off.")
    elif symbol not in s["symbols"]:
        out["problems"].append("This coin is switched off in the strategy's settings.")
    T = last_close(now, pt.H1 if s["retest"] else pt.H4)
    try:
        sigs, waiting = retests(symbol, T, s) if s["retest"] else (_breaks(symbol, T, s, T), [])
    except NotReady as e:
        out["problems"].append(str(e))
        return out
    if waiting:
        out["waiting_for_retest"] = [_wait_view(x) for x in waiting]
    if not sigs:
        out["problems"].append(
            "No pattern break with the trend on the last closed 4H candle." if not s["retest"] else
            "A break waits for the price to come back to its level and a confirming 1H candle." if waiting else
            f"No pattern break with the trend in the last {pt.RETEST_HOURS} hours that is still to be retested.")
        return out
    sig = sigs[0]
    bid, ask = _quote(symbol)
    st, why = pt.setup_at(sig, ask if sig["side"] == "BUY" else bid)
    out.update(side=sig["side"], pattern=pt.PATTERNS[sig["pattern"]], signal_time=_iso(T), stop_loss=sig["sl"])
    if st is None:
        out["problems"].append(why)
    else:
        out.update(entry_price=st["entry_price"], stop_loss=st["sl"], t1=st["t1"], t2=st["t2"], t3=st["t3"])
    if not s["retest"] and T // pt.H1 % 24 in pt.SKIP_CLOSE_HOURS:
        out["problems"].append("No entries at this 4H close.")
    elif now >= T + WINDOW_S:
        out["problems"].append(f"The entry window ({WINDOW_S // 60} minutes after the candle's close) is over.")
    if s["use_adx"]:
        try:
            out["adx"] = round(adx_at(symbol, T), 1)
            if out["adx"] <= s["adx_min"]:
                out["problems"].append(f"The 1-hour trend is too weak (ADX {out['adx']}, needs over {s['adx_min']:g}).")
        except NotReady as e:
            out["problems"].append(str(e))
    if s["use_skew"] and symbol in pt.SKEW_COINS and not pt.skew_ok(
            sig, pt.skew_at(symbol, sig.get("break_T", T), sig.get("break_price", sig["price"]))):
        out["problems"].append("The option chain leans the other way.")
    out["would_trade"] = not out["problems"]
    return out


def info():
    s = get_settings()
    c = pp_trades.c
    with db.begin() as conn:
        pnls = [r.pnl_usd or 0.0 for r in conn.execute(select(c.pnl_usd).where(c.status.in_(DONE))).all()]
    wins = sum(1 for x in pnls if x > 0)
    return {
        "settings": s, "defaults": pt.DEFAULTS, "limits": pt.LIMITS, "mode": MODE, "paper_only": True,
        "symbols": [{"symbol": x, "coin": pt.coin(x)} for x in pt.SYMBOLS],
        "patterns": [{"pattern": k, "name": v} for k, v in pt.PATTERNS.items()],
        "skew_coins": list(pt.SKEW_COINS), "targets_r": pt.TARGETS_R, "hold_hours": pt.HOLD_HOURS,
        "first_day": pt.MIN_DATE, "next_check": _iso(next_check(retest=s["retest"])), "running": running(), "balance": balance(s),
        "open_trades": [_view(t) for t in _open_rows()], "waiting": waiting_view(s), "retest_hours": pt.RETEST_HOURS,
        "stats": {"trades": len(pnls), "wins": wins, "pnl": round(sum(pnls), 2),
                  "win_rate": round(100 * wins / len(pnls), 1) if pnls else None,
                  "return_pct": round(100 * sum(pnls) / s["capital_usd"], 1) if pnls else None},
    }
