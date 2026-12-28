"""2x after 3 losses: when 3 trades of a slot in a row ended with a loss (P&L after fees below 0, however they
closed), the slot's next 2 trades take 2x the contracts (then the usual caps: max loss per trade, max contracts,
the daily limit), whatever they end on; after those 2 it is 1x again, and the count starts over from the trade
after them (the 2x trades' own losses don't count). Never more than 2x. A slot is one strategy's coin at one
entry time (BTC and ETH apart). The strategy's double_after_losses setting: on by default for Daily premium,
entry time (BTC and ETH apart). The strategy's double_after_losses setting: on by default for Daily premium,
DP Overnight (each entry time its own slot) and DP 21:30 trend, off for Iron condor / butterfly and Gold
condor; Twin spreads has none (its size is its max-loss cap).

next_doubled() decides it from the slot's past trades; the backtests (daily_premium_bt._report, so Daily premium
and the condor sections) go through Streaks below, live entries through live_history() with the slot's trades
from the database."""

STREAK = 3      # losses in a row that start a 2x run
RUN = 2         # trades taken at 2x after them
FACTOR = 2
NOTE = "2x after 3 losses"


def bt_lost(t):
    """A backtest trade (settled) that ended with a loss: its P&L per coin, after fees, below 0."""
    return t["pnl"] < 0


def slot(t):
    """A trade's slot in one strategy: (coin, entry time). Entry time = its entry hour (UTC) when it has one,
    else the HH:MM of its entry time."""
    h = t.get("entry_hour")
    return t["underlying"], (f"{int(h):02d}:00" if h is not None else str(t.get("entry_time") or "")[11:16])


def next_doubled(history):
    """history: the slot's trades taken before this one, oldest first, as (doubled, lost) pairs: doubled = it
    was marked 2x at its entry, lost = True (ended with a loss), False (ended otherwise) or None (not settled
    yet). True when this trade is 2x: the 2nd of a 2x run, or the 3 trades since the last run all settled
    with a loss."""
    run = 0
    for d, _ in reversed(history):
        if not d:
            break
        run += 1
    if run:
        return run < RUN
    since = []
    for d, lost in reversed(history):
        if d or len(since) == STREAK:
            break
        since.append(lost)
    return len(since) == STREAK and all(lost is True for lost in since)


def live_history(rows, done):
    """next_doubled()'s history from a slot's trade rows (oldest first) with lots, status, pnl_usd and
    loss_double: only trades taken (1+ contracts, not skipped or failed); done = the settled statuses."""
    out = []
    for r in rows:
        if not r.lots or r.lots < 1:
            continue
        settled = r.status in done
        out.append((bool(r.loss_double), (r.pnl_usd or 0) < 0 if settled else None))
    return out


def lots_note(lots, lots_1x):
    """The trade's note for a 2x trade: its contracts against the 1x size."""
    if lots >= FACTOR * lots_1x:
        return f"{NOTE}: {lots} contracts (1x: {lots_1x})."
    return f"{NOTE}: {lots} contracts, held by the caps (1x: {lots_1x})."


class Streaks:
    """The trades of each slot as a backtest goes, to mark the next trade of a slot."""

    def __init__(self, key=slot):
        self.key = key
        self.taken = {}         # slot -> [(entry_time ISO, exit_time ISO, doubled, lost)]

    def mark(self, trades):
        """The trades (copies) with loss_double = next_doubled() of their slot's trades entered before them (an
        outcome counts once it settled by the entry)."""
        out = []
        for t in trades:
            at = t["entry_time"]
            hist = [(d, lost if ex <= at else None)
                    for en, ex, d, lost in sorted(self.taken.get(self.key(t), [])) if en < at]
            out.append({**t, "loss_double": next_doubled(hist)})
        return out

    def take(self, t, lost):
        """A trade taken (1+ contracts), with loss_double from mark() and its exit."""
        self.taken.setdefault(self.key(t), []).append(
            (t["entry_time"], t["exit_time"], bool(t.get("loss_double")), bool(lost)))


def summary(rows):
    """Report summary counts of sized rows (lots, lots_1x = the size without the 2x, pnl_usd): the trades marked
    for 2x, those that took the full 2x, those a cap cut to between 1x and 2x, those a cap held at 1x, and the
    P&L of their contracts above 1x."""
    marked = [t for t in rows if t.get("loss_double") and t.get("lots_1x") is not None]
    full = [t for t in marked if t["lots"] >= FACTOR * t["lots_1x"] > 0]
    capped = [t for t in marked if t["lots"] <= t["lots_1x"]]
    extra = sum(t["pnl_usd"] * (t["lots"] - t["lots_1x"]) / t["lots"] for t in marked if t["lots"] > t["lots_1x"])
    return {"double_marked": len(marked), "doubled_trades": len(full),
            "double_partial": len(marked) - len(full) - len(capped), "double_capped": len(capped),
            "double_extra_pnl": round(extra, 2)}
