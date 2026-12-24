"""
Exit management: three targets with partial exits and a step-up trailing stop
==============================================================================
Rules (trade_rules.py): at T1 close 65% of the original size and move the
stop to the entry (breakeven); at T2 close 25% and move the stop to T1; at
T3 close the rest. The stop (positions.stop_loss) is always the CURRENT one;
positions.initial_stop_loss keeps the original.

Paper positions are managed here against the mark price: every 15 s by the
price-trigger monitor (manage_all) and on every strategy cycle
(manage_position). risk_manager.partial_close is a compare-and-set on
targets_hit, so the two callers can never book the same exit twice. A paper
target fills at its level (a resting limit order); a paper stop, time, manual or
kill-switch exit fills at Delta's best bid (long) / ask (short) at that moment
(delta_costs.touch), as a market order would.

Live positions carry real orders on Delta Exchange (placed by
DeltaBroker.place_multi_target_entry): one reduce-only stop for the whole
position and one reduce-only limit order per target. The exchange does the
exiting; this module watches the orders, books each fill, and after T1/T2
moves the stop order (DeltaBroker.replace_stop - if that fails the remaining
position is closed at market rather than left unprotected). Every live exit is
booked at Delta's average fill price with the commission Delta charged on that
order (delta_costs.order_fill).

Positions opened before three targets existed (no take_profit_2/3) keep the
old behaviour: one exit at T1 or the stop.

By hand (Open trades page): close_manual closes the whole position,
close_part closes a part of it (not a target hit: the targets left shrink by
the same share, live target and stop orders are resized), move_stop sets
a new stop (or the entry: breakeven) and move_targets sets new prices for the
targets not hit yet (live: their limit orders are replaced, same sizes).
"""
import json
import threading
import time
import traceback
from datetime import datetime, timedelta, timezone

import app_logger
import contracts
import credential_store as cs
import delta_costs
import risk_manager as rm
from delta_broker import DeltaBroker, DeltaBrokerError
import strategy_bu
import trail_rules
from trade_rules import (EXIT_REASONS, TARGET_SPLITS, past_level, split_contracts, split_units, stop_reason,
                         trailing_stop)

# Same as the backtest (strategy_core.MAX_HOLD_BARS x 1H): whatever is still
# open after this long is closed at the current price ("TIME").
MAX_HOLD = timedelta(hours=72)
# A 4H strategy holds MAX_HOLD_BARS 4H candles, as in its backtest (Build-up break: 12 days).
MAX_HOLD_BY_STRATEGY = {strategy_bu.BuildUp.name: timedelta(hours=strategy_bu.HOLD_HOURS)}


def max_hold(pos):
    return MAX_HOLD_BY_STRATEGY.get((pos or {}).get("strategy"), MAX_HOLD)


def _expired(pos):
    opened = pos.get("opened_at")
    if not opened:
        return False
    try:
        t = datetime.fromisoformat(str(opened).replace("Z", "+00:00"))
    except ValueError:
        return False
    if t.tzinfo is None:
        t = t.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) - t >= max_hold(pos)

_lock = threading.Lock()


def _ids(pos):
    ids = pos.get("order_ids")
    if isinstance(ids, str):
        try:
            ids = json.loads(ids)
        except ValueError:
            ids = None
    return ids if isinstance(ids, dict) else {}


def targets_of(pos):
    return [pos.get("take_profit"), pos.get("take_profit_2"), pos.get("take_profit_3")]


def is_multi_target(pos):
    t = targets_of(pos)
    return t[1] is not None and t[2] is not None


def _paper(pos):
    return contracts.is_paper_position(pos.get("order_ids"), default=(rm.get_mode() == "paper"))


def _reached(side, price, level):
    return price >= level if side == "buy" else price <= level


def _closing_side(side):
    return "sell" if side == "buy" else "buy"


def _stop_hit(side, price, stop):
    return price <= stop if side == "buy" else price >= stop


# Strategy of the position manage_position() is working on (tags exit decisions).
_current_strategy = None


def _event(symbol, kind, reason, text, pnl, **extra):
    rm.log_decision(symbol, f"{kind}_{reason}", text, {"pnl": pnl, **extra},
                    strategy=extra.get("strategy") or _current_strategy)
    app_logger.log_info("exits", f"{symbol}: {text}")
    return {"symbol": symbol, "action": f"{kind.lower()}_{reason.lower()}", "reason": reason, "pnl": pnl, "text": text}


# ---------------------------------------------------------------- paper
def _lock_of(pos):
    if pos.get("lock_trigger_r") is None or pos.get("lock_r") is None:
        return None
    return {"trigger_r": float(pos["lock_trigger_r"]), "lock_r": float(pos["lock_r"])}


def _profit_lock(pos, price):
    """New stop if the position's profit lock applies at `price` (before T1),
    else None. Same rule as the backtest (strategy_core.lock_stop)."""
    lock = _lock_of(pos)
    if not lock or int(pos.get("targets_hit") or 0) > 0 or price is None:
        return None
    from strategy_core import lock_stop
    buy = pos["side"] == "buy"
    new = lock_stop(buy, pos["entry_price"], pos.get("initial_stop_loss") or pos["stop_loss"], lock,
                    pos["stop_loss"], price)
    return new if new != pos["stop_loss"] else None


def _paper_liquidation(pos):
    """{liquidation_price, bankruptcy_price} of a paper position (liq_guard:
    Delta's formula, stored at the entry), None if it can't be worked out."""
    try:
        import liq_guard   # local: liq_guard imports this module
        return liq_guard.paper_levels_of(pos)
    except Exception as e:
        app_logger.log_warning("exits", f"{pos.get('symbol')}: paper liquidation price unknown ({e})")
        return None


def _manage_by_price(pos, price, paper):
    """Price-driven exits (all paper positions; legacy live bookkeeping)."""
    events = []
    symbol = pos["symbol"]
    for _ in range(4):  # a fast move can pass several targets in one check
        if pos is None:
            break
        side, entry, stop = pos["side"], pos["entry_price"], pos["stop_loss"]
        hit = int(pos.get("targets_hit") or 0)
        tps = targets_of(pos)

        if paper:
            lv = _paper_liquidation(pos)
            if lv is not None and past_level(side, price, lv["liquidation_price"]):
                bk = float(lv["bankruptcy_price"])
                pnl = rm.close_position(symbol, bk, "LIQUIDATED", is_paper=True)
                if pnl is not None:
                    events.append(_event(symbol, "CLOSE", "LIQUIDATED",
                                         f"LIQUIDATED (paper): price {price:g} passed the liquidation price "
                                         f"{lv['liquidation_price']:g} - booked at the bankruptcy price {bk:g} (the "
                                         f"whole margin lost), P&L {pnl:.2f}", pnl, price=price))
                break

        if _stop_hit(side, price, stop):
            reason = "LOCK_STOP" if hit == 0 and _lock_of(pos) and stop != (pos.get("initial_stop_loss") or stop) \
                else stop_reason(hit, _trailed(pos))
            # Paper: a stop-market order fills at the market - Delta's best bid (long) / ask (short)
            # now, so a gap past the stop costs the gap. Legacy live bookkeeping keeps the stop level.
            fill, src = delta_costs.touch(symbol, _closing_side(side), fallback=price) if paper else (stop, "stop")
            pnl = rm.close_position(symbol, fill, reason, is_paper=paper)
            if pnl is not None:
                at = f"filled at {fill:g} (Delta's {src})" if paper else "filled at the stop"
                events.append(_event(symbol, "CLOSE", reason, f"Stop {stop:g} hit ({reason}, {at}) - closed the "
                                     f"rest, P&L {pnl:.2f}", pnl, price=price))
            break

        locked = _profit_lock(pos, price)
        if locked is not None:
            rm.update_position(symbol, stop_loss=locked)
            events.append(_event(symbol, "LOCK", "PROFIT_LOCK", f"Profit lock: {price:g} is "
                                 f"{_lock_of(pos)['trigger_r']:g}R in profit - stop moved {stop:g} -> {locked:g} "
                                 f"(entry + {_lock_of(pos)['lock_r']:g}R)", None, new_stop=locked))
            pos = rm.get_open_position(symbol)
            continue

        if not is_multi_target(pos):
            if hit == 0 and tps[0] is not None and _reached(side, price, tps[0]):
                pnl = rm.close_position(symbol, tps[0], "T1", is_paper=paper)
                if pnl is not None:
                    events.append(_event(symbol, "CLOSE", "T1", f"Target {tps[0]:g} hit - closed, P&L {pnl:.2f}", pnl))
            break

        if hit >= 3 or not _reached(side, price, tps[hit]):
            break
        level, reason = tps[hit], EXIT_REASONS[hit]
        if hit == 2:
            pnl = rm.close_position(symbol, level, reason, is_paper=paper)
            if pnl is not None:
                events.append(_event(symbol, "CLOSE", reason, f"T3 {level:g} hit - closed the last part, P&L {pnl:.2f}", pnl))
            break

        initial = pos.get("initial_size") or pos["size"]
        parts = split_units(initial) if paper else split_contracts(initial)
        part = min(parts[hit], pos["size"])
        if paper:
            # A part closed by hand (close_part) shrinks each target left by the same share.
            expected = initial - sum(parts[:hit])
            if expected > 0 and pos["size"] < expected * (1 - 1e-9):
                part = parts[hit] * pos["size"] / expected
        new_stop = trailing_stop(side, hit + 1, entry, tps[0], stop)
        pnl = rm.partial_close(symbol, part, level, reason, is_paper=paper, expected_targets_hit=hit,
                               new_stop_loss=new_stop)
        if pnl is None:
            break  # someone else booked it, or the position is gone
        events.append(_event(symbol, "PARTIAL", reason,
                             f"{reason} {level:g} hit - closed {part:g} ({'65%' if hit == 0 else '25%'}), "
                             f"stop moved {stop:g} -> {new_stop:g}, P&L {pnl:.2f}", pnl, closed_size=part,
                             new_stop=new_stop))
        pos = rm.get_open_position(symbol)
    return events


# ---------------------------------------------------------------- live
def _order_state(broker, order):
    if not order or not isinstance(order, dict) or "id" not in order:
        return None
    return broker.get_order(order["id"])


def _filled(state):
    return bool(state) and state.get("state") == "closed" and float(state.get("unfilled_size") or 0) == 0


def _cancel_targets(broker, product_id, ids, from_index):
    for t in (ids.get("targets") or [])[from_index:]:
        order = t.get("order") if isinstance(t, dict) else None
        if isinstance(order, dict) and "id" in order:
            try:
                broker.cancel_order(product_id, order["id"])
            except DeltaBrokerError:
                pass


def _manage_live(pos, broker, price=None):
    """Books fills of the exchange's stop/target orders, trails the stop and
    applies the profit lock (moves the exchange stop order)."""
    events = []
    symbol, side, entry = pos["symbol"], pos["side"], pos["entry_price"]
    ids = _ids(pos)
    product_id = ids.get("product_id")
    tps = targets_of(pos)
    hit = int(pos.get("targets_hit") or 0)

    stop_state = _order_state(broker, ids.get("stop_loss"))
    if _filled(stop_state):
        fill, fee = delta_costs.order_fill(None, stop_state)
        price = fill or float(pos["stop_loss"])
        _cancel_targets(broker, product_id, ids, hit)
        reason = stop_reason(hit, _trailed(pos))
        pnl = rm.close_position(symbol, price, reason, is_paper=False, exit_fee=fee)
        if pnl is not None:
            events.append(_event(symbol, "CLOSE", reason, f"LIVE stop filled @ {price:g} ({reason}), P&L {pnl:.2f}", pnl))
        return events

    locked = _profit_lock(pos, price)
    if locked is not None:
        try:
            new_order = broker.replace_stop(product_id, (ids.get("stop_loss") or {}).get("id"), int(pos["size"]),
                                            side, locked)
            ids["stop_loss"] = new_order
            rm.update_position(symbol, stop_loss=locked, order_ids=ids)
            events.append(_event(symbol, "LOCK", "PROFIT_LOCK", f"LIVE profit lock: stop order moved "
                                 f"{pos['stop_loss']:g} -> {locked:g}", None, new_stop=locked))
            pos = rm.get_open_position(symbol) or pos
        except DeltaBrokerError as e:
            app_logger.log_error("exits", f"{symbol}: profit-lock stop move failed: {e}")

    targets = ids.get("targets") or []
    for k in range(hit, 3):
        if k >= len(targets):
            break
        t = targets[k]
        if not t.get("size"):
            continue
        state = _order_state(broker, t.get("order"))
        if not _filled(state):
            break
        fill, fee = delta_costs.order_fill(None, state)
        price = fill or float(t["price"])
        pos = rm.get_open_position(symbol)
        if pos is None:
            break
        remaining = pos["size"] - t["size"]
        reason = EXIT_REASONS[k]
        if remaining <= 0:
            try:
                broker.cancel_order(product_id, ids["stop_loss"]["id"])
            except (DeltaBrokerError, KeyError, TypeError):
                pass
            _cancel_targets(broker, product_id, ids, k + 1)
            pnl = rm.close_position(symbol, price, reason, is_paper=False, exit_fee=fee)
            if pnl is not None:
                events.append(_event(symbol, "CLOSE", reason, f"LIVE {reason} filled @ {price:g} - position closed, "
                                     f"P&L {pnl:.2f}", pnl))
            break
        new_stop = trailing_stop(side, k + 1, entry, tps[0], pos["stop_loss"])
        try:
            new_order = broker.replace_stop(product_id, (ids.get("stop_loss") or {}).get("id"), int(remaining), side,
                                            new_stop)
        except DeltaBrokerError as e:
            # replace_stop already closed the rest at market. Book the target
            # fill, then the emergency close at Delta's fill (the target price if Delta doesn't say).
            rm.partial_close(symbol, t["size"], price, reason, is_paper=False, expected_targets_hit=k, exit_fee=fee)
            _cancel_targets(broker, product_id, ids, k + 1)
            close_px, close_fee = delta_costs.order_fill(broker, getattr(e, "close_order", None))
            pnl = rm.close_position(symbol, close_px or price, "STOP_MOVE_FAILED", is_paper=False,
                                    exit_fee=close_fee)
            app_logger.log_error("exits", f"{symbol}: {e}")
            events.append(_event(symbol, "CLOSE", "STOP_MOVE_FAILED", str(e), pnl))
            break
        ids["stop_loss"] = new_order
        pnl = rm.partial_close(symbol, t["size"], price, reason, is_paper=False, expected_targets_hit=k,
                               new_stop_loss=new_stop, order_ids=ids, exit_fee=fee)
        if pnl is None:
            break
        events.append(_event(symbol, "PARTIAL", reason, f"LIVE {reason} filled @ {price:g}: closed {t['size']} "
                             f"contract(s), stop moved to {new_stop:g}, P&L {pnl:.2f}", pnl, new_stop=new_stop))
    return events


# ---------------------------------------------------------------- trailing stop-loss
# Optional per strategy (trail_rules.py, taken at the entry: positions.trail_atr / trail_tf). After T1, at each close
# of the strategy's candle (1H; Build-up break 4H) the stop moves to close -/+ trail_atr x ATR(14) when that is
# tighter, as the backtest does at the same close (strategy_core.step_exits). The steps (entry after T1, T1 after T2)
# stay. trail_at = the close time of the last candle applied: set to the moment T1 is booked (the check right after
# the target, in the same pass), so the first candle applied is the one T1 was hit in, as in the backtest.
CANDLE_RETRY_SEC = 20       # a candle Delta has not served yet is asked for again after this long
CANDLES_KEPT = 40           # candles read for the ATR (14 needed)
_candles = {}               # (symbol, tf) -> {"df": closed candles, "upto": newest close (epoch s), "tried": monotonic}


def _now():
    return datetime.now(timezone.utc)


def _trailed(pos):
    """The current stop is the one the ATR trail set (the stop hit is then TRAIL_STOP)."""
    ts_ = pos.get("trail_stop")
    return ts_ is not None and pos.get("stop_loss") is not None and abs(float(pos["stop_loss"]) - float(ts_)) <= \
        1e-9 * max(1.0, abs(float(ts_)))


def _closed_candles(symbol, tf, now):
    """The symbol's tf candles that have closed by `now`, oldest first (datetime = the candle's open, UTC).
    Cached: Delta is asked again only once a newer candle has closed (at most every CANDLE_RETRY_SEC until it
    serves it). None when never read."""
    sec = trail_rules.TF_SECONDS[tf]
    due = int(now.timestamp()) // sec * sec            # close time of the newest candle that has closed
    c = _candles.get((symbol, tf))
    if c and (c["upto"] >= due or time.monotonic() - c["tried"] < CANDLE_RETRY_SEC):
        return c["df"]
    import fetch_data
    tried = time.monotonic()
    try:
        df = fetch_data.fetch_candles(symbol, tf, sec * CANDLES_KEPT)
    except Exception as e:
        app_logger.log_warning("exits", f"{symbol}: {tf} candles for the trailing stop not read ({e})")
        _candles[(symbol, tf)] = {"df": c["df"] if c else None, "upto": c["upto"] if c else 0, "tried": tried}
        return c["df"] if c else None
    ends = df["datetime"].map(lambda d: int(d.timestamp()) + sec)
    df = df[ends <= int(now.timestamp())].reset_index(drop=True)   # the forming candle is not closed
    upto = int(df["datetime"].iloc[-1].timestamp()) + sec if len(df) else 0
    _candles[(symbol, tf)] = {"df": df, "upto": upto, "tried": tried}
    return df


def _atr_trail(pos, price, broker):
    """Moves the stop of a position with the trailing stop-loss on, once per closed candle after T1. Returns events."""
    symbol, side = pos["symbol"], pos["side"]
    hit = int(pos.get("targets_hit") or 0)
    if hit < 1 or hit >= 3 or not pos.get("trail_atr"):
        return []
    now = _now()
    if pos.get("trail_at") is None:          # T1 was just booked: candles closing from now on apply
        rm.update_position(symbol, trail_at=now)
        return []
    tf = pos.get("trail_tf") or "1h"
    if tf not in trail_rules.TF_SECONDS:
        return []
    df = _closed_candles(symbol, tf, now)
    if df is None or len(df) < trail_rules.ATR_N + 1:
        return []
    sec = trail_rules.TF_SECONDS[tf]
    last = df.iloc[-1]
    closed_at = last["datetime"].to_pydatetime() + timedelta(seconds=sec)
    trail_at = pos["trail_at"]
    if trail_at.tzinfo is None:
        trail_at = trail_at.replace(tzinfo=timezone.utc)
    if closed_at <= trail_at:
        return []
    close = float(last["close"])
    atr = trail_rules.atr_of(df)[-1]
    x = float(pos["trail_atr"])
    stop = float(pos["stop_loss"])
    new = trail_rules.atr_stop(side == "buy", close, atr, stop, x)
    if atr is None or new == stop:
        rm.update_position(symbol, trail_at=closed_at)
        return []
    what = (f"trailing stop: the {tf.upper()} candle closed {close:g} (ATR(14) {atr:g}) - stop moved {stop:g} -> "
            f"{new:g} (close {'-' if side == 'buy' else '+'} {x:g} x ATR)")
    if broker is None:                       # paper (and legacy live bookkeeping): the stop is ours
        rm.update_position(symbol, stop_loss=new, trail_at=closed_at, trail_stop=new)
        return [_event(symbol, "TRAIL", "ATR", what[0].upper() + what[1:], None, new_stop=new, atr=atr, close=close)]
    ids = _ids(pos)
    try:
        new_order = broker.replace_stop(ids.get("product_id"), (ids.get("stop_loss") or {}).get("id"),
                                        int(pos["size"]), side, new)
    except DeltaBrokerError as e:
        # replace_stop already closed the rest at market (a live position is never left without a stop).
        _cancel_targets(broker, ids.get("product_id"), ids, hit)
        close_px, close_fee = delta_costs.order_fill(broker, getattr(e, "close_order", None))
        pnl = rm.close_position(symbol, close_px or price or stop, "STOP_MOVE_FAILED", is_paper=False,
                                exit_fee=close_fee)
        app_logger.log_error("exits", f"{symbol}: trailing stop move failed: {e}")
        return [_event(symbol, "CLOSE", "STOP_MOVE_FAILED", str(e), pnl)]
    ids["stop_loss"] = new_order
    rm.update_position(symbol, stop_loss=new, order_ids=ids, trail_at=closed_at, trail_stop=new)
    return [_event(symbol, "TRAIL", "ATR", "LIVE " + what, None, new_stop=new, atr=atr, close=close)]


# ---------------------------------------------------------------- entry points
def manage_position(pos, price, broker=None):
    """Applies the exit rules to one open position. Returns a list of events."""
    global _current_strategy
    _current_strategy = pos.get("strategy") if isinstance(pos, dict) else None
    with _lock:
        pos = rm.get_open_position(pos["symbol"])  # fresh row (other callers may have acted)
        if pos is None:
            return []
        paper = _paper(pos)
        ids = _ids(pos)
        live = not paper and ids.get("multi_target")
        if live:
            if broker is None:
                creds = cs.load_credentials()
                if not creds:
                    return []
                broker = DeltaBroker(creds["api_key"], creds["api_secret"], creds["environment"])
            events = _manage_live(pos, broker, price)
        elif price is None:
            return []
        else:
            events = _manage_by_price(pos, price, paper)
        pos = rm.get_open_position(pos["symbol"])
        if pos is not None and pos.get("trail_atr"):
            try:
                events += _atr_trail(pos, price, broker if live else None)
            except Exception as e:   # never stops the other exits; tried again on the next check
                app_logger.log_error("exits", f"{pos['symbol']}: trailing stop-loss check failed: {e}",
                                     {"trace": traceback.format_exc()[-1500:]})
            pos = rm.get_open_position(pos["symbol"])
        if pos is not None and price is not None and _expired(pos):
            events += _time_exit(pos, price, paper, ids, broker)
        return events


def _time_exit(pos, price, paper, ids, broker):
    """Max holding time reached: close what's left at market - live at Delta's fill, paper at Delta's
    best bid / ask now."""
    symbol = pos["symbol"]
    fee = None
    if paper:
        price, _ = delta_costs.touch(symbol, _closing_side(pos["side"]), fallback=price)
    elif ids.get("multi_target") and broker is not None:
        product_id = ids.get("product_id")
        try:
            broker.cancel_order(product_id, (ids.get("stop_loss") or {}).get("id"))
        except (DeltaBrokerError, TypeError):
            pass
        _cancel_targets(broker, product_id, ids, 0)
        try:
            resp = broker.place_order(product_id=product_id, size=int(pos["size"]),
                                      side="sell" if pos["side"] == "buy" else "buy",
                                      order_type="market_order", reduce_only=True)
        except DeltaBrokerError as e:
            app_logger.log_error("exits", f"{symbol}: time-exit market order failed: {e}")
            return []
        fill, fee = delta_costs.order_fill(broker, resp)
        price = fill or price
    pnl = rm.close_position(symbol, price, "TIME", is_paper=paper, exit_fee=fee)
    if pnl is None:
        return []
    return [_event(symbol, "CLOSE", "TIME", f"Held {max_hold(pos).total_seconds() / 3600:.0f}h - closed the rest at "
                   f"{price:g}, P&L {pnl:.2f}", pnl)]


def manage_all(prices, broker=None):
    """Every open position (price monitor, every 15 s). prices: {symbol: mark}."""
    events = []
    for pos in rm.get_all_open_positions():
        try:
            events += manage_position(pos, prices.get(pos["symbol"]), broker=broker)
        except Exception as e:
            app_logger.log_error("exits", f"Exit management failed for {pos['symbol']}: {e}",
                                 {"traceback": traceback.format_exc()})
    return events


def close_manual(symbol, price, broker=None, reason="MANUAL"):
    """Closes an open futures position now (the Open Positions 'Close'
    button). Paper: at Delta's best bid (long) / ask (short) now, `price` (the
    current mark) if Delta has no quote. Live: cancels the position's stop-loss
    and target orders, then a reduce-only market order for what's left; the
    trade is booked at Delta's average fill price and commission when it reports
    them, else at `price`. Returns the close event, or None if
    there was no position. Raises DeltaBrokerError if the live order fails
    (the position is then left as it is)."""
    with _lock:
        pos = rm.get_open_position(symbol)
        if pos is None:
            return None
        paper = _paper(pos)
        exit_price, fee = price, None
        if paper:
            exit_price, _ = delta_costs.touch(symbol, _closing_side(pos["side"]), fallback=price)
        else:
            if broker is None:
                creds = cs.load_credentials()
                if not creds:
                    raise DeltaBrokerError("No Delta Exchange credentials are saved - can't close a live position.")
                broker = DeltaBroker(creds["api_key"], creds["api_secret"], creds["environment"])
            ids = _ids(pos)
            product_id = ids.get("product_id") or broker.get_product(symbol)["id"]
            if ids.get("multi_target"):
                try:
                    broker.cancel_order(product_id, (ids.get("stop_loss") or {}).get("id"))
                except (DeltaBrokerError, TypeError):
                    pass
                _cancel_targets(broker, product_id, ids, 0)
            else:
                for order in broker.get_open_orders(product_id):
                    try:
                        broker.cancel_order(product_id, order["id"])
                    except DeltaBrokerError:
                        pass
            resp = broker.place_order(product_id=product_id, size=int(pos["size"]),
                                      side="sell" if pos["side"] == "buy" else "buy",
                                      order_type="market_order", reduce_only=True)
            fill, fee = delta_costs.order_fill(broker, resp)
            exit_price = fill or price
        pnl = rm.close_position(symbol, exit_price, reason, is_paper=paper, exit_fee=fee)
        if pnl is None:
            return None
        return _event(symbol, "CLOSE", reason, f"Closed manually at {exit_price:g}, P&L {pnl:.2f}", pnl,
                      exit_price=exit_price, mode="paper" if paper else "live", strategy=pos.get("strategy"))


# ---------------------------------------------------------------- by hand: close a part, move the stop
class ManualError(ValueError):
    """A by-hand change that can't be made as asked; nothing was changed."""


def _live_broker(broker):
    if broker is not None:
        return broker
    creds = cs.load_credentials()
    if not creds:
        raise DeltaBrokerError("No Delta Exchange credentials are saved - can't change a live position.")
    return DeltaBroker(creds["api_key"], creds["api_secret"], creds["environment"])


def part_size(pos, size=None, fraction=None):
    """The amount a part close takes: `size` as given (paper: coin units, live:
    whole contracts) or `fraction` of the position (live: rounded to whole
    contracts, at least 1, never all). Raises ManualError if it is nothing or
    the whole position (that is a full close)."""
    paper = _paper(pos)
    have = float(pos["size"])
    if size is None and fraction is None:
        raise ManualError("Say how much to close (size or fraction).")
    if paper:
        q = float(size) if size is not None else have * float(fraction)
        if q <= 0:
            raise ManualError("The part to close must be more than 0.")
        if q >= have * (1 - 1e-9):
            raise ManualError(f"{q:g} is the whole position ({have:g}) - close it in full instead.")
        return q
    n = int(have)
    if n < 2:
        raise ManualError(f"{pos['symbol']} is {n} contract - it can only be closed in full.")
    if size is not None:
        if float(size) != int(float(size)):
            raise ManualError("A live position closes in whole contracts.")
        q = int(float(size))
        if q < 1:
            raise ManualError("The part to close must be at least 1 contract.")
        if q >= n:
            raise ManualError(f"{q} contracts is the whole position ({n}) - close it in full instead.")
        return q
    return max(1, min(n - 1, int(n * float(fraction) + 0.5)))


def _left_parts(hit, n):
    """Whole contracts of the targets left (T{hit+1}..T3) for `n` contracts, in the
    T1 / T2 / T3 proportions (rounded on the running total, earlier targets first)."""
    w = TARGET_SPLITS[hit:]
    total = sum(w)
    out, run = [], 0
    for k in range(len(w) - 1):
        cum = int(n * sum(w[:k + 1]) / total + 0.5)
        part = max(0, min(n - run, cum - run))
        if k == 0 and n > 0:
            part = max(1, part)
        out.append(part)
        run += part
    out.append(n - run)
    return out


def _place_targets(broker, product_id, side, ids, hit, sizes):
    """Reduce-only limit orders for the targets left; a target that can't be
    placed is reported in its entry (the stop protects the position)."""
    opposite = "sell" if side == "buy" else "buy"
    targets = list(ids.get("targets") or [])
    for k, lots in zip(range(hit, len(targets)), sizes):
        price = targets[k].get("price")
        if not lots or price is None:
            targets[k] = {"price": price, "size": 0, "order": None}
            continue
        try:
            resp = broker.place_order(product_id=product_id, size=int(lots), side=opposite,
                                      order_type="limit_order", limit_price=price, reduce_only=True)
        except DeltaBrokerError as e:
            resp = {"error": str(e)}
        targets[k] = {"price": price, "size": int(lots), "order": resp}
    return targets


def _check_orders(broker, ids, hit):
    """A stop or target that filled (or partly filled) a moment ago: the exit
    manager books it first. Raises ManualError then."""
    if _filled(_order_state(broker, ids.get("stop_loss"))):
        raise ManualError("The stop-loss order just filled on Delta - refresh in a moment.")
    for k, t in enumerate((ids.get("targets") or [])[hit:3], start=hit):
        if not isinstance(t, dict) or not t.get("size"):
            continue
        state = _order_state(broker, t.get("order"))
        if not state:
            continue
        if _filled(state) or float(state.get("unfilled_size") or t["size"]) < float(t["size"]):
            raise ManualError(f"{EXIT_REASONS[k]} is filling on Delta right now - refresh in a moment and try again.")


def close_part(symbol, price, size=None, fraction=None, broker=None):
    """Closes a part of an open futures position now (Open trades: Close part).
    Not a target hit: targets_hit and the stop stay, the targets left shrink by
    the same share. Paper: booked at Delta's bid (long) / ask (short) now
    (delta_costs.touch; `price`, the mark, if Delta shows no quote). Live
    (three-target positions): the target orders are taken off, a reduce-only
    market order closes the part (booked at Delta's fill and commission), the
    stop order is resized to what is left and the target orders are placed
    again for it, split T1/T2/T3 as before. Returns the event,
    None if there was no position. Raises ManualError (nothing changed) or
    DeltaBrokerError (the market order failed: the position is as it was)."""
    with _lock:
        pos = rm.get_open_position(symbol)
        if pos is None:
            return None
        paper = _paper(pos)
        q = part_size(pos, size, fraction)
        hit = int(pos.get("targets_hit") or 0)
        side = pos["side"]
        if paper:
            price, src = delta_costs.touch(symbol, _closing_side(side), fallback=price)
            pnl = rm.partial_close(symbol, q, price, "MANUAL", is_paper=True, expected_targets_hit=hit,
                                   count_target=False)
            if pnl is None:
                return None
            left = float(pos["size"]) - q
            return _event(symbol, "PARTIAL", "MANUAL", f"Closed {q:g} of {float(pos['size']):g} by hand at {price:g} "
                          f"(Delta's {src}; {left:g} left, stop {float(pos['stop_loss']):g}), P&L {pnl:.2f}", pnl,
                          exit_price=price,
                          closed_size=q, size_left=left, mode="paper", strategy=pos.get("strategy"))

        ids = _ids(pos)
        if not ids.get("multi_target"):
            raise ManualError(f"{symbol} is an older live position without separate stop / target orders - "
                              f"it can only be closed in full.")
        broker = _live_broker(broker)
        product_id = ids.get("product_id") or broker.get_product(symbol)["id"]
        have = int(pos["size"])
        left = have - q
        opposite = "sell" if side == "buy" else "buy"
        _check_orders(broker, ids, hit)
        old_sizes = [(t or {}).get("size") or 0 for t in (ids.get("targets") or [])[hit:]]
        _cancel_targets(broker, product_id, ids, hit)
        try:
            resp = broker.place_order(product_id=product_id, size=q, side=opposite,
                                      order_type="market_order", reduce_only=True)
        except DeltaBrokerError:
            ids["targets"] = _place_targets(broker, product_id, side, ids, hit, old_sizes)   # put them back
            rm.update_position(symbol, order_ids=ids)
            raise
        fill, fee = delta_costs.order_fill(broker, resp)     # Delta's fill and commission (the mark if not reported)
        fill = fill or price
        stop = float(pos["stop_loss"])
        try:
            ids["stop_loss"] = broker.replace_stop(product_id, (ids.get("stop_loss") or {}).get("id"), left, side, stop)
        except DeltaBrokerError as e:
            # replace_stop closed the rest at market: book the part, then the rest at that order's fill.
            pnl = rm.partial_close(symbol, q, fill, "MANUAL", is_paper=False, expected_targets_hit=hit,
                                   exit_fee=fee, count_target=False) or 0.0
            rest_px, rest_fee = delta_costs.order_fill(broker, getattr(e, "close_order", None))
            pnl += rm.close_position(symbol, rest_px or fill, "STOP_MOVE_FAILED", is_paper=False,
                                     exit_fee=rest_fee) or 0.0
            app_logger.log_error("exits", f"{symbol}: {e}")
            return _event(symbol, "CLOSE", "STOP_MOVE_FAILED", f"Closed {q} contract(s) by hand, then the stop could "
                          f"not be resized, so the rest was closed at market: {e}", pnl, exit_price=fill,
                          closed_size=have, size_left=0, mode="live", strategy=pos.get("strategy"))
        ids["targets"] = _place_targets(broker, product_id, side, ids, hit, _left_parts(hit, left))
        pnl = rm.partial_close(symbol, q, fill, "MANUAL", is_paper=False, expected_targets_hit=hit,
                               order_ids=ids, exit_fee=fee, count_target=False)
        if pnl is None:
            return None
        failed = [EXIT_REASONS[k] for k, t in enumerate(ids["targets"]) if k >= hit and isinstance(t, dict)
                  and isinstance(t.get("order"), dict) and t["order"].get("error")]
        return _event(symbol, "PARTIAL", "MANUAL", f"LIVE: closed {q} of {have} contract(s) by hand at {fill:g} "
                      f"({left} left, stop order resized at {stop:g}"
                      + (f"; could not place {', '.join(failed)} again" if failed else "") + f"), P&L {pnl:.2f}",
                      pnl, exit_price=fill, closed_size=q, size_left=left, mode="live", strategy=pos.get("strategy"))


def _tick(broker, symbol, price):
    """`price` on the product's tick (live stop orders); as given if the tick is unknown."""
    try:
        tick = float((broker.get_product(symbol) or {}).get("tick_size") or 0)
    except (DeltaBrokerError, TypeError, ValueError):
        tick = 0
    return round(round(price / tick) * tick, 10) if tick > 0 else price


def move_stop(symbol, new_stop, price, broker=None):
    """Sets the stop of an open futures position by hand (Open trades: Edit
    stop / Move to breakeven). `price` is the mark: the stop must be on the
    losing side of it (below for a long, above for a short), or it would fire
    at once. Paper: the new stop is used from the next check. Live (three-
    target positions): the Delta stop order is replaced (if the new one can't
    be placed the rest is closed at market - replace_stop). Returns the event,
    None if there was no position. Raises ManualError (nothing changed)."""
    with _lock:
        pos = rm.get_open_position(symbol)
        if pos is None:
            return None
        side, old = pos["side"], float(pos["stop_loss"])
        paper = _paper(pos)
        new_stop = float(new_stop)
        if not paper:
            ids = _ids(pos)
            if not ids.get("multi_target"):
                raise ManualError(f"{symbol} is an older live position - its stop can't be moved here.")
            broker = _live_broker(broker)
            new_stop = _tick(broker, symbol, new_stop)
        if new_stop <= 0:
            raise ManualError("The stop must be a positive price.")
        if price is not None and (new_stop >= price if side == "buy" else new_stop <= price):
            raise ManualError(f"The stop of a {'long' if side == 'buy' else 'short'} must be "
                              f"{'below' if side == 'buy' else 'above'} the price now ({price:g}), or it would "
                              f"close the trade at once.")
        if abs(new_stop - old) <= abs(old) * 1e-12:
            raise ManualError(f"The stop is already {old:g}.")
        if paper:
            rm.update_position(symbol, stop_loss=new_stop)
        else:
            product_id = ids.get("product_id") or broker.get_product(symbol)["id"]
            if _filled(_order_state(broker, ids.get("stop_loss"))):
                raise ManualError("The stop-loss order just filled on Delta - refresh in a moment.")
            try:
                ids["stop_loss"] = broker.replace_stop(product_id, (ids.get("stop_loss") or {}).get("id"),
                                                       int(pos["size"]), side, new_stop)
            except DeltaBrokerError as e:
                _cancel_targets(broker, product_id, ids, int(pos.get("targets_hit") or 0))
                at, fee = delta_costs.order_fill(broker, getattr(e, "close_order", None))   # the emergency close
                at = at or (price if price is not None else old)
                pnl = rm.close_position(symbol, at, "STOP_MOVE_FAILED", is_paper=False, exit_fee=fee)
                app_logger.log_error("exits", f"{symbol}: {e}")
                return _event(symbol, "CLOSE", "STOP_MOVE_FAILED", str(e), pnl, closed=True, mode="live",
                              strategy=pos.get("strategy"))
            rm.update_position(symbol, stop_loss=new_stop, order_ids=ids)
        entry = float(pos["entry_price"])
        what = "breakeven (the entry)" if abs(new_stop - entry) <= abs(entry) * 1e-12 else f"{new_stop:g}"
        return _event(symbol, "STOP", "MANUAL", f"{'' if paper else 'LIVE: '}stop moved by hand {old:g} -> {what}",
                      None, old_stop=old, new_stop=new_stop, mode="paper" if paper else "live",
                      strategy=pos.get("strategy"))


def _cancel_one(broker, product_id, order):
    """Takes one resting target order off. Returns None, or why it is still on Delta."""
    if not (isinstance(order, dict) and "id" in order):
        return None
    try:
        broker.cancel_order(product_id, order["id"])
        return None
    except DeltaBrokerError as e:
        try:
            state = broker.get_order(order["id"]) or {}
        except DeltaBrokerError:
            state = {}
        return None if state.get("state") == "cancelled" else str(e)


def move_targets(symbol, targets, price, broker=None):
    """Sets new prices for the targets of an open futures position by hand (Open trades: Edit targets). targets:
    {1: price, 2: price, 3: price} - only the ones to change; a target already hit can't change and none can be
    removed. A position with one target (no T2 / T3) has only T1. Each new target must be past the price now (`price`,
    the mark) and the entry in the trade's direction (the stop moves to the entry after T1), and the targets must stay
    in order (a long's T1 < T2 < T3). Paper: used from the next check. Live (three-target positions): each changed
    target's reduce-only limit order is taken off and placed again at the new price, same size; one that can't be
    moved keeps its old price, and one that can't be placed again is put back at its old price (reported in the
    event). Returns the event, None if there was no position. Raises ManualError (nothing changed)."""
    with _lock:
        pos = rm.get_open_position(symbol)
        if pos is None:
            return None
        side, buy = pos["side"], pos["side"] == "buy"
        paper = _paper(pos)
        hit = int(pos.get("targets_hit") or 0)
        n = 3 if is_multi_target(pos) else 1
        old = [None if x is None else float(x) for x in targets_of(pos)][:n]
        if not targets:
            raise ManualError("Send the target(s) to change.")
        want = {}
        for k, v in targets.items():
            try:
                k = int(k)
            except (TypeError, ValueError):
                raise ManualError(f"Unknown target {k!r}: use 1, 2 or 3.")
            if k not in range(1, 4):
                raise ManualError(f"Unknown target T{k}: use 1, 2 or 3.")
            if k > n:
                raise ManualError(f"{symbol} has one target (T1) only.")
            if k <= hit:
                raise ManualError(f"T{k} was already hit - it can't change.")
            if v is None:
                raise ManualError("A target can't be removed: set a new price, or close the trade by hand.")
            try:
                v = float(v)
            except (TypeError, ValueError):
                raise ManualError(f"T{k} must be a price (got {v!r}).")
            if v <= 0:
                raise ManualError(f"T{k} must be a positive price.")
            want[k - 1] = v
        ids = None
        if not paper:
            ids = _ids(pos)
            if not ids.get("multi_target"):
                raise ManualError(f"{symbol} is an older live position - its targets can't be changed here.")
            broker = _live_broker(broker)
            want = {k: _tick(broker, symbol, v) for k, v in want.items()}
        new = list(old)
        for k, v in want.items():
            new[k] = v
        changed = [k for k in sorted(want) if old[k] is None or abs(new[k] - old[k]) > abs(old[k]) * 1e-12]
        if not changed:
            raise ManualError("The targets are already " + ", ".join(f"T{k + 1} {old[k]:.10g}" for k in sorted(want)) + ".")
        entry = float(pos["entry_price"])
        word = "above" if buy else "below"
        for k in changed:
            if price is not None and (new[k] <= price if buy else new[k] >= price):
                raise ManualError(f"T{k + 1} of a {'long' if buy else 'short'} must be {word} the price now "
                                  f"({price:.10g}), or it would be hit at once.")
            if new[k] <= entry if buy else new[k] >= entry:
                raise ManualError(f"T{k + 1} of a {'long' if buy else 'short'} must be {word} the entry ({entry:.10g}): "
                                  f"the stop moves to the entry after T1.")
        levels = [(k, x) for k, x in enumerate(new) if x is not None]
        for (a, x), (b, y) in zip(levels, levels[1:]):
            if (y <= x) if buy else (y >= x):
                raise ManualError(f"The targets must stay in order ({'T1 < T2 < T3' if buy else 'T1 > T2 > T3'} for a "
                                  f"{'long' if buy else 'short'}): T{b + 1} {y:.10g} vs T{a + 1} {x:.10g}.")
        failed = []
        if not paper:
            product_id = ids.get("product_id") or broker.get_product(symbol)["id"]
            _check_orders(broker, ids, hit)
            opposite = _closing_side(side)
            rows = list(ids.get("targets") or [])
            while len(rows) < n:
                rows.append({"price": None, "size": 0, "order": None})
            for k in list(changed):
                t = dict(rows[k] or {})
                lots = int(t.get("size") or 0)
                if not lots:                          # nothing rests for it (0 contracts): the price only
                    rows[k] = {**t, "price": new[k], "size": 0, "order": None}
                    continue
                why = _cancel_one(broker, product_id, t.get("order"))
                if why:
                    failed.append(f"T{k + 1} kept at {old[k]:.10g} (its order could not be taken off: {why})")
                    new[k] = old[k]
                    changed.remove(k)
                    continue
                placed = None
                for px in (new[k], old[k]):
                    try:
                        placed = (px, broker.place_order(product_id=product_id, size=lots, side=opposite,
                                                         order_type="limit_order", limit_price=px, reduce_only=True))
                        break
                    except DeltaBrokerError as e:
                        if px == new[k]:
                            failed.append(f"T{k + 1} could not be placed at {new[k]:.10g} ({e})")
                        else:
                            failed[-1] += f" or put back at {old[k]:.10g} ({e}): no order rests for it"
                if placed is None:
                    rows[k] = {"price": old[k], "size": lots, "order": {"error": failed[-1]}}
                    new[k] = old[k]
                    changed.remove(k)
                    continue
                rows[k] = {"price": placed[0], "size": lots, "order": placed[1]}
                if placed[0] != new[k]:
                    failed[-1] += f": put back at {old[k]:.10g}"
                    new[k] = old[k]
                    changed.remove(k)
            ids["targets"] = rows
        cols = {"take_profit": new[0]}
        if n == 3:
            cols.update(take_profit_2=new[1], take_profit_3=new[2])
        if paper:
            rm.update_position(symbol, **cols)
        else:
            rm.update_position(symbol, order_ids=ids, **cols)
        moved = ", ".join(f"T{k + 1} {old[k]:.10g} -> {new[k]:.10g}" for k in changed) or "no target moved"
        text = (f"{'' if paper else 'LIVE: '}targets moved by hand: {moved}"
                + (f"; {'; '.join(failed)}" if failed else ""))
        ev = _event(symbol, "TARGETS", "MANUAL", text, None, old_targets=old, new_targets=new, failed=failed,
                    mode="paper" if paper else "live", strategy=pos.get("strategy"))
        return {**ev, "failed": failed, "targets": new}
