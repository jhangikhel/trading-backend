"""
Daily Premium - same-day option credit spread: rules + backtest
===============================================================
At each entry time (default 02:00, 04:00, 05:00, 06:00, 07:00 UTC = 07:30,
09:30, 10:30, 11:30, 12:30 IST; one
trade per coin at a time - a later entry is skipped while the coin's earlier
trade is still open) sell ONE credit spread on the option that expires the
same day at 12:00 UTC (17:30 IST); an evening entry (13:00-17:00 UTC = 18:30-
22:30 IST) sells the option that expires the NEXT day at 17:30 IST:
  expected move EM = at-the-money straddle price / 0.8 (what the market prices)
  trend: perp price vs its average of the last 24 hours (5-minute closes)
    above -> sell a PUT spread: short put = first listed strike <= spot - K x EM,
             long put = first listed strike <= short - W x EM
    below -> sell a CALL spread (mirrored)
  Exit: buy it back once it costs <= (1 - TP) x the credit (TP 0.7 = 70% of the
  credit kept), else it settles at expiry. Default stop-loss on the coin price
  (dp_stop, default_sl_atr): the farther of the option chain's stop (just past
  the OI wall or the break-even, the nearer) and the sold strike +/- 1 x ATR(14)
  of 1-hour candles, worked out every 5 minutes and hit when the perp mark's
  5-minute high / low reaches it; the legs are bought back / sold at the stop
  level (Black-Scholes at each leg's own implied vol). A safety net for runaway
  moves: the long leg still caps the loss (stops on option prices lost money in
  every test).
  Pause (losing streak): no new entries on a day when the strategy's running
  result (all its trades, also the ones the pause skipped) is below its
  average of the last 8 settled days.
  No trades on Sunday (UTC): Sunday trades lost money in both years. They are
  still simulated and counted by the pause, which works as if they were taken.
  Size: lots so that the spread's max loss = RISK % of the strategy capital
  (per coin; BTC and ETH trade the same day). Calm market (the straddle's
  annual IV <= 40%): 60% of those lots - most of the big losses came there.

Research (research/opt0dte_*.py, research/dp_*.py; real Delta 5-minute marks
of every expired contract, Dec 2025 - Dec 2026, tuned Dec-Jul / checked
Aug-Dec): selling both sides (iron condor) lost money once every listed strike
was available; the trend side alone made money in both periods for BTC and
ETH (K 1.0, W 1.0-1.5, TP 0.7; 24 h or 72 h trend), and still with 1.5x the
measured spreads (BTC also with 2x).

Backtest fills: sell at mark - half spread, buy at mark + half spread, the
half spread fitted to Delta's live same-day quotes (see SPREAD); Delta's
option fee (0.01% of the underlying, capped at 3.5% of the premium) on every
leg, in and out; expiry settles at Delta's own settlement price, as the paper
trade does (settlement). Prices are Delta's 5-minute MARK candles of the actual
(expired) option contracts; strikes are searched on the STEP grid plus the
strikes Delta lists between its points (OFF_GRID), as live picks from every
listed strike.

Data is fetched from Delta on demand and cached per day under
data_backtest/daily_premium/<U>/<YYYY-MM-DD>.pkl; the default stop's perp candles
(MARK: 5-minute, 1-hour) per month under data_backtest/daily_premium/_perp/<U>/,
and the option open interest it reads (only on a bar past the ATR level) per day
under data_backtest/daily_premium_oi/<U>/<YYYY-MM-DD>.pkl.
"""
import math
import os
import pickle
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import numpy as np
import requests

import delta_costs
import dp_stop
import loss_double
import trail_rules

BASE = "https://api.india.delta.exchange/v2"
CACHE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data_backtest", "daily_premium")

UNDERLYINGS = ("BTC", "ETH", "XAUT")
PERP = {"BTC": "BTCUSD", "ETH": "ETHUSD", "XAUT": "XAUTUSD"}
STEP = {"BTC": 200, "ETH": 10, "XAUT": 10}  # finest listed strike spacing
CONTRACT_VALUE = {"BTC": 0.001, "ETH": 0.01, "XAUT": 0.001}
# Strikes Delta lists between the STEP grid's points: BTC's Friday expiries also list every 500 (93,500,
# 46,500 ...); ETH and Gold list nothing between their 10s (checked on the 2025-2026 options). Live picks
# from every listed strike (daily_premium.plan, iron_condor_paper.pick), so the backtest looks at them too.
OFF_GRID = {"BTC": (1000, 500)}   # coin: (every, at) - strikes k with k % every == at
# Half the bid/ask spread, fitted to Delta's live same-day quotes (75th
# percentile per price band, Dec 2026): cheap wings ~0.25 USD (BTC), mid
# premiums ~1 USD, then ~0.7% of the price. SPREAD_MULT scales it (stress tests).
SPREAD = {"BTC": (0.25, 0.08, 1.0, 60.0, 1.5, 0.007), "ETH": (0.05, 0.08, 0.1, 3.0, 0.15, 0.008),
          "XAUT": (0.1, 0.05, 0.3, 10.0, 0.3, 0.02)}
SPREAD_MULT = 1.0
EXPIRY_HOURS = {"BTC": 12, "ETH": 12, "XAUT": 16}   # UTC hour the daily options settle (Gold: 21:30 IST)
EXPIRY_HOUR = 12                                      # BTC / ETH (kept for callers that don't pass a coin)


# Entry hours that can be chosen (UTC). 0-10 = 05:30-15:30 IST, the option that
# expires the same day; 13-17 = 18:30-22:30 IST, after that day's 17:30 IST
# expiry, so the option is the next day's and the trade is held overnight.
ENTRY_HOURS = tuple(range(0, 11)) + tuple(range(13, 18))


def check_entry_hours(hours):
    """Sorted unique entry hours, or ValueError."""
    try:
        v = sorted({int(x) for x in hours})
    except (TypeError, ValueError):
        raise ValueError("entry_hours_utc must be a list of hours")
    if not v or len(v) > 6 or any(x not in ENTRY_HOURS for x in v):
        raise ValueError("choose 1 to 6 entry times from 05:30-15:30 or 18:30-22:30 IST "
                         "(0-10 or 13-17 UTC)")
    return v


def expiry_hour(u):
    return EXPIRY_HOURS.get(u, EXPIRY_HOUR)
VOL_DAYS = 3
BAR = 300
PAUSE_LOOKBACK_DAYS = 40   # days of simulated trades behind the losing-streak pause (live and the backtest's warm-up)
DATA_LAG = 60        # a backtest up to now reads a 5-minute candle only this long after it closed (Delta fills it in)
SETTLE_WAIT = 3600   # a day's options count as settled this long after their expiry (as the old cut-off: expiry + 1 h)


def data_end(now=None):
    """The time a backtest up to now reads prices to: the last 5-minute boundary at least DATA_LAG seconds ago.
    Every candle that closed by then is complete."""
    t = int(time.time() if now is None else now) - DATA_LAG
    return t - t % BAR


def latest_to_date():
    """The latest To a backtest takes: today in IST (the pages pick their dates in IST; between 00:00 and 05:30 IST
    that is tomorrow in UTC). A To of today (UTC) or later runs up to now (asof_for)."""
    return (datetime.now(timezone.utc) + timedelta(hours=5, minutes=30)).date()


def asof_for(to_date):
    """data_end() when a backtest to `to_date` ('YYYY-MM-DD') reaches today (UTC), else None. With it the backtest
    runs up to now: it also takes today's entries made so far (and the evening's ones for tomorrow's expiry), lists
    the trades still running as open (reason "OPEN", valued at the latest complete candle) and leaves them out of
    the results until they settle. Without it only settled expiry days are tested (as live's pause measures them)."""
    return data_end() if to_date >= datetime.now(timezone.utc).strftime("%Y-%m-%d") else None

DEFAULTS = {
    "entry_hours_utc": [2, 4, 5, 6, 7],  # 07:30, 09:30, 10:30, 11:30, 12:30 IST; one trade per coin at a time
    "entry_hour_utc": 6,     # (single entry, used per trade inside simulate_day)
    "k": 1.0,                # short strike at K x expected move (strike_rule "em"; also sets the size, see below)
    "w": 0.7,                # wing W x expected move beyond the short (0.7 tested best with the IV<=40% skip, Dec 2026)
    "strike_rule": "premium",  # "premium": sell the strike whose option price is short_premium x expected move
                               # (closer to the price than K x EM) / "em": sell the strike K x EM away
    "short_premium": 0.16,   # premium rule: the short option's price as a share of the expected move
    "size_from_em_strikes": False,  # premium rule: True = contracts counted from the K x EM spread's max loss, so the
                                   # trade has the same number of contracts as with strike_rule "em";
                                   # False = counted from the real max loss of the spread sold (width - credit)
    "tp": 0.8,               # take profit when 80% of the credit is kept
    "risk_pct": 2.0,         # max loss of one trade, % of the strategy capital (per coin)
    "capital_pct": 20.0,     # share of the account the strategy uses
    "underlyings": ["BTC", "ETH"],
    "em_source": "straddle",  # expected move from the ATM straddle (market) or "realized" volatility
    "max_credit_ratio": None, # skip when credit / wing width is above this (market expects a big move)
    "max_pre_move": None,     # skip when price moved more than this x EM since 00:00 UTC
    "min_iv_rv": 0.6,         # skip when options are cheap: the straddle's expected move below this x the
                              # move the last VOL_DAYS days of price swings imply (None = off)
    "max_iv_rv": 1.2,         # skip when options are expensive: the straddle's expected move above this x
                              # the move the last VOL_DAYS days of price swings imply (None = off)
    "pause_below_avg_days": 8,  # losing-streak pause: no new entries on a day when the strategy's running
                                # result (every trade counted, also the skipped ones) is below its average
                                # of the last N settled days (None = off)
    "trend_hours": 24,        # trend side: put spread above this moving average of the perp's 5-minute
                              # closes, call spread below (iron condors live in iron_condor_bt.py)
    "sl_x": None,             # stop-loss: close when buying back costs sl_x x the credit (None = no stop)
    "size_on_stop": False,    # size by the loss at the stop instead of the full max loss
    "sl_confirm": 1,          # stop only after this many 5-minute checks in a row at/above the stop
    "usd_stop": None,         # close a trade when its open loss reaches this many USD (checked every 5 min)
    "max_risk_usd": None,     # optional size cap in USD on a trade's maximum possible loss (None = off: % only)
    "max_trades_per_day": 5,  # at most this many trades open in one day (all coins together)
    "skip_weekdays": [6],     # no entries on these UTC weekdays (0 = Monday, 6 = Sunday); the pause still
                              # counts their trades as if they were taken
    "low_iv": 0.4,            # calm market: the ATM straddle's annual IV at or below this (0.4 = 40%) ...
    "low_iv_size": 0.0,       # ... trades this share of the normal lots (None / 0 low_iv = off). 0 = no trade:
                              # the trade is still followed with 0 lots, so it holds the coin's slot (no new entry
                              # on that coin until it would take profit or expire) and the pause counts it
    "one_per_coin": True,     # skip an entry while the same coin's earlier trade is still open
    "one_open_total": False,  # skip an entry while ANY trade (either coin) is still open
    "k_by_coin": {},          # per-coin short-strike distance, e.g. {"XAUT": 1.0}
    "w_by_coin": {"XAUT": 0.5},  # per-coin protection gap: Gold strikes are listed only ~+/-110 USD around the price
    "daily_limit_usd": None,  # daily loss limit = the higher of this USD amount ...
    "daily_limit_pct": None,  # ... and this % of the capital at the start of the day
    "daily_limit_mode": "budget",  # budget: size the day's trades so together they can't lose more;
                                   # stop: close the day's open trades when the day's loss reaches it
    "daily_loss_pct": None,   # no new entries for the rest of the day once the day's closed losses
                              # reach this % of the strategy capital (None = off)
    "default_sl_atr": dp_stop.ATR_X,  # default stop-loss on the coin price (dp_stop): the farther of the option
                                      # chain's stop and the sold strike +/- this x ATR(14) of 1-hour candles,
                                      # worked out every 5 minutes (None / 0 = off). Live: Overnight and
                                      # 21:30 trend have their own multiple (dp_stop.X_BY_STRATEGY)
    "double_after_losses": True,   # 2x after 3 losses (loss_double): after 3 losing trades in a row at the same
                                   # coin and entry time, that slot's next 2 trades take 2x the contracts (then
                                   # the caps), then 1x again and the count starts over. On by default (the
                                   # 2026 backtests: never fired for Daily premium; see loss_double)
}

_sess = requests.Session()


# ---------------------------------------------------------------- shared rules (backtest + live)
def realized_sigma(closes):
    """Annualized volatility of 5-minute closes (list/array, oldest first)."""
    c = np.asarray([x for x in closes if x and x > 0], dtype=float)
    if len(c) < 100:
        return None
    r = np.diff(np.log(c))
    return float(r.std(ddof=1) * math.sqrt(365 * 288))


def expected_move(spot, sigma, hours):
    return spot * sigma * math.sqrt(max(hours, 0) / 8760)


PREMIUM_TOLERANCE = 0.35   # the nearest option price must be within 35% of the target, else no trade


def premium_short(spot, em, marks, q, p):
    """The out-of-the-money strike whose option price is nearest p x em (None if no price
    is within PREMIUM_TOLERANCE of it). marks: {strike: price}; q = +1 calls, -1 puts."""
    target = p * em
    otm = [z for z in marks if (z - spot) * q > 0 and marks[z]]
    if not otm:
        return None
    ks = min(otm, key=lambda z: abs(marks[z] - target))
    return ks if abs(marks[ks] - target) <= PREMIUM_TOLERANCE * target else None


def coin_kw(s, u):
    """(K, W) for a coin: per-coin overrides (k_by_coin / w_by_coin) or the general K / W."""
    k = (s.get("k_by_coin") or {}).get(u, s["k"])
    w = (s.get("w_by_coin") or {}).get(u, s["w"])
    return float(k), float(w)


def half_spread(u, px):
    floor, rel, cap, band, mid, big = SPREAD[u]
    h = max(floor, min(rel * px, cap)) if px < band else max(mid, big * px)
    return h * SPREAD_MULT


def fee(spot, premium, u=None):
    """Delta's option fee per coin: min(taker rate x coin price, premium cap x premium), at the rates Delta
    lists for `u`'s options plus 18% GST (delta_costs.option_rates, cached; Delta's 2026-12-24 rates if it
    can't be read)."""
    rate, cap = delta_costs.option_rates(u)
    return min(rate * spot, cap * max(premium, 0.0))


def strike_candidates(u, lo, hi):
    """Every strike in [lo, hi] Delta may list for the coin, ascending: the STEP grid and OFF_GRID."""
    step = STEP[u]
    ks = set(range(math.ceil(lo / step) * step, math.floor(hi / step) * step + 1, step))
    if u in OFF_GRID:
        every, at = OFF_GRID[u]
        ks.update(range(math.ceil((lo - at) / every) * every + at, math.floor(hi) + 1, every))
    return sorted(ks)


def first_listed_strike(u, start, direction, listed, tries=12):
    """First strike from `start` moving `direction` (+1 up / -1 down) that `listed(k)` says has a price, among the
    STEP grid's next `tries` strikes and the OFF_GRID strikes up to there. The one search for a strike the
    backtest (Day.first_listed, with the option's price history) and live (daily_premium.plan, with the chain's
    mark prices) both use. None if none is listed there."""
    step = STEP[u]
    if direction > 0:
        ks = strike_candidates(u, start, math.ceil(start / step) * step + (tries - 1) * step)
    else:
        ks = strike_candidates(u, math.floor(start / step) * step - (tries - 1) * step, start)[::-1]
    return next((k for k in ks if listed(k)), None)


def walk_marks(u, k0, q, spot, target, price, tries=60):
    """Option prices for the premium rule's search around k0 (the K x EM short): walks toward the price until an
    option costs at least the target, and away from it while every option seen still costs more than the target,
    over every strike Delta may list (the STEP grid and OFF_GRID, at most tries x STEP from k0). price(k): the
    option's price, None when not listed. {strike: price} of the options seen. Shared by the backtest
    (_side_marks) and live (daily_premium.plan), so both look at the same strikes."""
    step = STEP[u]
    marks = {}

    def look(k):
        m = price(k)
        if m is not None:
            marks[k] = m
        return m

    below = [k for k in strike_candidates(u, k0 - tries * step, k0) if k < k0][::-1]   # nearest k0 first
    above = [k for k in strike_candidates(u, k0, k0 + tries * step) if k > k0]
    toward, away = (below, above) if q > 0 else (above, below)
    look(k0)
    for k in toward:               # toward the price
        if (k - spot) * q <= 0:
            break
        m = look(k)
        if m is not None and m >= target:
            break
    for k in away:                 # away from the price, only while every option seen costs more
        if marks and min(marks.values()) <= target:
            break
        look(k)
    return marks


def option_symbol(u, typ, strike, day):
    return f"{typ}-{u}-{int(strike)}-{day.strftime('%d%m%y')}"


# ---------------------------------------------------------------- data
def _candles(sym, a, b):
    for k in range(4):
        try:
            r = _sess.get(f"{BASE}/history/candles", params={"resolution": "5m", "symbol": sym, "start": a, "end": b},
                          timeout=30)
            r.raise_for_status()
            rows = r.json().get("result") or []
            return {int(x["time"]): float(x["close"]) for x in rows if x.get("close") is not None}
        except Exception:
            time.sleep(1 + 2 * k)
    raise RuntimeError(f"Delta candles unavailable for {sym}")


class Day:
    """One UTC day's data for one underlying, fetched lazily and cached."""

    def __init__(self, u, day):
        self.u, self.day = u, day
        # Gold settles at 16:00 UTC: its own cache folder (an older one held data only up to 12:05)
        folder = u if expiry_hour(u) == 12 else f"{u}_{expiry_hour(u)}"
        self.path = os.path.join(CACHE, folder, day.strftime("%Y-%m-%d") + ".pkl")
        self.data = {"spot": None, "opts": {}}
        if os.path.exists(self.path):
            try:
                with open(self.path, "rb") as f:
                    self.data = pickle.load(f)
            except Exception:
                pass
        self.dirty = False
        self.t0 = int(day.timestamp())
        self.texp = self.t0 + expiry_hour(u) * 3600
        # a day whose prices are not all out yet (a backtest up to now): read again each time, never cached
        self.partial = time.time() < self.texp + BAR + DATA_LAG
        sp = self.data.get("spot")
        if not self.partial and sp and (self.texp - BAR) not in sp:
            self.data = {"spot": None, "opts": {}}   # a copy saved before the day was over (older code): read again

    def spot(self, need_from=None):
        """Perp 5-minute closes from `need_from` (default: 3 days before 00:00 UTC) to expiry."""
        need_from = need_from if need_from is not None else self.t0 - VOL_DAYS * 86400
        have = self.data.get("spot_from", self.t0 - VOL_DAYS * 86400)
        if self.data["spot"] is None or have > need_from:
            start = min(need_from, self.t0 - VOL_DAYS * 86400)
            self.data["spot"] = _candles(PERP[self.u], start, self.texp + BAR)
            self.data["spot_from"] = start
            self.dirty = True
        return self.data["spot"]

    def option(self, typ, strike, need_from=None):
        sym = option_symbol(self.u, typ, strike, self.day)
        need_from = need_from if need_from is not None else self.t0
        frm = self.data.setdefault("opt_from", {})
        if sym not in self.data["opts"] or frm.get(sym, self.t0) > need_from:
            start = min(need_from, self.t0)
            self.data["opts"][sym] = _candles("MARK:" + sym, start, self.texp + BAR) or None
            frm[sym] = start
            self.dirty = True
        return self.data["opts"][sym]

    def first_listed(self, typ, start, direction, te, tries=12):
        """(strike, its prices) of the first strike from `start` moving `direction` (+1 up / -1 down) whose mark
        exists at the entry time (first_listed_strike, the search live uses on the chain's marks)."""
        def listed(k):
            s = self.option(typ, k, need_from=te)
            return bool(s) and te in s
        k = first_listed_strike(self.u, start, direction, listed, tries)
        return (k, self.option(typ, k, need_from=te)) if k is not None else (None, None)

    def save(self):
        if self.dirty and not self.partial:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            tmp = self.path + ".tmp"
            with open(tmp, "wb") as f:
                pickle.dump(self.data, f)
            os.replace(tmp, self.path)
            self.dirty = False


# ---------------------------------------------------------------- default stop-loss data (dp_stop)
PERP_CACHE = os.path.join(CACHE, "_perp")
OI_CACHE = os.path.join(os.path.dirname(CACHE), "daily_premium_oi")
PERP_KINDS = {"mark5": ("MARK:", "5m", 300), "c60": ("", "1h", 3600)}   # kind: (symbol prefix, resolution, seconds)
OI_RANGE_EM = 3.2        # open interest fetched up to this many expected moves past the price (the rule reads 3)
_perp_mem, _perp_lock = OrderedDict(), threading.Lock()
_oi_mem, _oi_lock = OrderedDict(), threading.Lock()


def _history(sym, res, a, b):
    """Delta's candles of `sym` (resolution `res`) from a to b: its rows, [] when it has none."""
    for k in range(6):
        try:
            r = _sess.get(f"{BASE}/history/candles", params={"resolution": res, "symbol": sym, "start": a, "end": b},
                          timeout=30)
            if r.status_code == 429:
                time.sleep(2 + k)
                continue
            if 400 <= r.status_code < 500:
                return []                  # a symbol Delta does not know
            r.raise_for_status()
            return r.json().get("result") or []
        except Exception:
            time.sleep(1 + 2 * k)
    raise RuntimeError(f"Delta candles unavailable for {sym}")


def _month_start(t):
    d = datetime.fromtimestamp(t, timezone.utc)
    return int(datetime(d.year, d.month, 1, tzinfo=timezone.utc).timestamp())


def _next_month(m0):
    d = datetime.fromtimestamp(m0, timezone.utc)
    return int(datetime(d.year + d.month // 12, d.month % 12 + 1, 1, tzinfo=timezone.utc).timestamp())


def _perp_month(u, kind, m0, need):
    """{bar start: (open, high, low, close)} of the perp's `kind` candles in the month starting m0, holding every
    candle complete by `need` (cached per month; only complete candles are kept). Call with _perp_lock held."""
    key = (u, kind, m0)
    m = _perp_mem.get(key)
    path = os.path.join(PERP_CACHE, u, f"{kind}_{datetime.fromtimestamp(m0, timezone.utc):%Y-%m}.pkl")
    if m is None and os.path.exists(path):
        try:
            with open(path, "rb") as f:
                m = pickle.load(f)
        except Exception:
            m = None
    m = m or {"bars": {}, "to": m0}
    m1 = _next_month(m0)
    now = int(time.time())
    if m["to"] < min(need, m1, now):
        prefix, res, sec = PERP_KINDS[kind]
        a, b = max(m0, m["to"] - 2 * sec), min(m1, now)
        bars = dict(m["bars"])
        while a < b:
            e = min(a + 2000 * sec, b)
            for x in _history(prefix + PERP[u], res, a, e):
                t = int(x["time"])
                if x.get("close") is not None and m0 <= t < m1 and t + sec <= now:
                    bars[t] = (float(x["open"]), float(x["high"]), float(x["low"]), float(x["close"]))
            a = e
        m = {"bars": bars, "to": b}
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
        with open(tmp, "wb") as f:
            pickle.dump(m, f)
        os.replace(tmp, path)
    _perp_mem[key] = m
    _perp_mem.move_to_end(key)
    while len(_perp_mem) > 12:
        _perp_mem.popitem(last=False)
    return m["bars"]


def perp_bars(u, kind, a, b):
    """{bar start: (o, h, l, c)} of the perp's candles (kind "mark5": Delta's MARK: price, 5-minute; "c60": the
    perp's own trades, 1-hour) starting in [a, b) and complete by b."""
    sec = PERP_KINDS[kind][2]
    out = {}
    with _perp_lock:
        m0 = _month_start(a)
        while m0 < b:
            out.update({t: v for t, v in _perp_month(u, kind, m0, b).items() if a <= t < b and t + sec <= b})
            m0 = _next_month(m0)
    return out


def _oi_day(u, day):
    """The day's cached option open interest {symbol: {bar start: OI} or None (none), "__from": {symbol: from}}.
    Call with _oi_lock held."""
    key = (u, day.strftime("%Y-%m-%d"))
    d = _oi_mem.get(key)
    if d is None:
        path = os.path.join(OI_CACHE, u, key[1] + ".pkl")
        d = {}
        if os.path.exists(path):
            try:
                with open(path, "rb") as f:
                    d = pickle.load(f)
            except Exception:
                d = {}
    _oi_mem[key] = d
    _oi_mem.move_to_end(key)
    while len(_oi_mem) > 16:
        _oi_mem.popitem(last=False)
    return d


def _oi_ensure(u, day, d, syms, t_from, t_to):
    """Fetch the 5-minute open interest of the symbols the day's cache lacks (from t_from to t_to), then save it.
    "__to" holds when each symbol was read up to: a day still trading (a backtest up to now) is read again once
    that is more than a candle old, so every complete candle a check reads is there (one read before "__to"
    existed was of a settled day: complete)."""
    frm = d.setdefault("__from", {})
    to = d.setdefault("__to", {})
    t0 = int(day.timestamp())
    now = int(time.time())
    need_to = min(t_to, now) - BAR
    new = 0
    for sym in syms:
        if sym in d and frm.get(sym, t0) <= t_from and to.get(sym, t_to) >= need_to:
            continue
        rows = _history("OI:" + sym, "5m", min(t_from, t0), t_to)
        d[sym] = {int(x["time"]): float(x["close"]) for x in rows if x.get("close") is not None} or None
        frm[sym] = min(t_from, t0)
        to[sym] = min(t_to, now)
        new += 1
    if new:
        path = os.path.join(OI_CACHE, u, day.strftime("%Y-%m-%d") + ".pkl")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
        with open(tmp, "wb") as f:
            pickle.dump(d, f)
        os.replace(tmp, path)


class DefaultStop:
    """The default stop-loss (dp_stop) of one backtest trade: the stop in force during the 5-minute bar starting
    at t is worked out from what is known at t (the bar before's close: key t - BAR) - the sold strike + / - x
    ATR(14) of the 1-hour candles complete by t, and the option chain's stop (open interest and at-the-money
    marks at key t - BAR), the farther of the two; hit when the bar's mark high (call spread) / low (put spread)
    reaches it. The chain is read only on a bar that reaches the ATR level: the farther level can't be hit on
    any other bar."""

    def __init__(self, u, day, d, leg, credit, te, texp, em, x):
        self.u, self.day, self.d = u, day, d
        self.typ, self.ks, self.kl = leg[0], leg[1], leg[2]
        self.q = 1 if self.typ == "C" else -1
        self.credit, self.te, self.texp, self.em, self.x = credit, te, texp, em, x
        self.mark = perp_bars(u, "mark5", te - BAR, texp)
        self.c60 = sorted((t, *v) for t, v in perp_bars(u, "c60", te - 24 * 3600, texp).items())

    def chain_level(self, key, spot):
        """option_chain_levels' stop at bar key `key` with the coin at `spot` (dp_stop.chain_level)."""
        u, day, q = self.u, self.day, self.q
        step = STEP[u]
        t_from, t_to = self.te, self.texp + BAR
        with _oi_lock:
            oi = _oi_day(u, day)
            near = strike_candidates(u, spot - 2 * step, spot + 2 * step)
            _oi_ensure(u, day, oi, [option_symbol(u, typ, k, day) for k in near for typ in ("C", "P")], t_from, t_to)
            rows = self._rows(oi, key)
        if not rows:
            return None
        atm = min(sorted(r[0] for r in rows), key=lambda k: abs(k - spot))
        cm, pm = self._atm(atm, key)
        em = (cm + pm) / dp_stop.EM_FACTOR if cm is not None and pm is not None else None
        reach = OI_RANGE_EM * (em or self.em)
        side = strike_candidates(u, spot, spot + reach) if q > 0 else strike_candidates(u, spot - reach, spot)
        with _oi_lock:
            oi = _oi_day(u, day)
            _oi_ensure(u, day, oi, [option_symbol(u, self.typ, k, day) for k in side], t_from, t_to)
            rows = self._rows(oi, key)
        return dp_stop.chain_level(rows, spot, q, self.ks, self.credit, lambda k: self._atm(k, key))

    def _rows(self, oi, key):
        by_k = {}
        for sym, ser in oi.items():
            if sym.startswith("__") or not ser or key not in ser:
                continue
            typ, _, k, _ = sym.split("-")
            by_k.setdefault(float(k), {})[typ] = ser[key]
        return [(k, v.get("C"), v.get("P")) for k, v in sorted(by_k.items())]

    def _atm(self, k, key):
        c, p = self.d.option("C", k, need_from=self.te), self.d.option("P", k, need_from=self.te)
        return (c.get(key) if c else None), (p.get(key) if p else None)

    def hit(self, t):
        """(level, price the legs are closed at, ATR level, chain level) when the stop is hit during the bar
        starting at t, else None. No check on a bar without the mark's candle or the one before it."""
        m, mk = self.mark.get(t), self.mark.get(t - BAR)
        if m is None or mk is None:
            return None
        q = self.q
        la = dp_stop.atr_level(q, self.ks, dp_stop.atr(self.c60, t), self.x)
        if la is not None and not dp_stop.touched(q, la, m[1], m[2]):
            return None
        lc = self.chain_level(t - BAR, mk[3])
        lvl = dp_stop.farther(q, [la, lc])
        if not dp_stop.touched(q, lvl, m[1], m[2]):
            return None
        # live checks the mark every few seconds: it fires at the level, or at once (about the bar's open) when
        # the bar opens past it
        return lvl, (max(lvl, m[0]) if q > 0 else min(lvl, m[0])), la, lc

    def exit_prices(self, t, ps, pl, px):
        """The sold and bought legs' prices at the bar's close time with the coin at px instead of the bar's mark
        close (Black-Scholes at each leg's own implied vol)."""
        T = (self.texp - (t + BAR)) / dp_stop.YEAR
        cl, call = self.mark[t][3], self.typ == "C"
        return dp_stop.reprice(ps, cl, px, self.ks, T, call), dp_stop.reprice(pl, cl, px, self.kl, T, call)


# ---------------------------------------------------------------- one day
def _side_marks(d, typ, k0, q, spot, te, target, tries=60):
    """Option prices at entry for the premium rule's search around k0 (walk_marks, on the price history)."""
    def price(k):
        s_ = d.option(typ, k, need_from=te)
        return s_[te] if s_ and te in s_ else None
    return walk_marks(d.u, k0, q, spot, target, price, tries)


def settlement(u, day, k, sp, texp):
    """(price, source) the day's options settled at, as the paper trade settles them
    (options_trading.settle_expired): Delta's own settlement ("delta", read from its settled option at
    strike k, cached - iron_condor_bt.settlement), else Delta's rule from its index ("index"); without
    either the perp's average over the last 30 minutes ("perp"), else its 12:00 close."""
    import iron_condor_bt as ib      # local: iron_condor_bt imports this module
    S, src = ib.settlement(u, day, k)
    if S is None:
        px = [sp[t] for t in range(texp - 1800, texp, BAR) if t in sp]
        S, src = (sum(px) / len(px) if px else sp[texp - BAR]), "perp"
    return S, src


def simulate_day(u, day, s, asof=None):
    """Returns a trade dict (per 1 coin of the underlying) or a skip dict.
    `day` is the option's expiry day; an entry hour after that coin's expiry
    hour means the evening before. asof (a backtest up to now, data_end()): prices are read only up to it - an
    entry after it is {"future": True}, and a trade with no exit by it whose options have not settled yet
    (asof < expiry + SETTLE_WAIT) is returned open: reason "OPEN", its P&L at the latest complete candle's
    buy-back cost (fees included), exit_time its expiry (it holds the coin until then), mark_time that candle's
    close. Without asof the day must have settled (the old behaviour)."""
    te = int(day.timestamp()) + int(s["entry_hour_utc"]) * 3600
    if int(s["entry_hour_utc"]) >= expiry_hour(u):
        te -= 86400
    if asof is not None and te > asof:
        return {"future": True}          # not entered yet: its entry candle has not closed
    d = Day(u, day)
    try:
        look = max(VOL_DAYS * 24, int(s.get("trend_hours", 24)))
        sp = d.spot(need_from=te - look * 3600)
        texp = d.texp
        if te >= texp:
            return {"skip": "entry hour is at/after expiry"}
        settled = asof is None or asof >= texp + SETTLE_WAIT
        te0 = te          # the entry time (live opens the trade at it)
        te = te - BAR     # prices at the entry time: a 5-minute bar's close is keyed by the bar's START,
                          # so the price at te0 is the close of the bar that starts 5 minutes before it
        if te not in sp or (settled and (texp - BAR) not in sp):
            return {"skip": "no perp price"}
        spot = sp[te]
        sigma = realized_sigma([sp[t] for t in sorted(sp) if te0 - VOL_DAYS * 86400 <= t < te0])
        if not sigma:
            return {"skip": "not enough history for volatility"}
        em_real = expected_move(spot, sigma, (texp - te0) / 3600)
        k, w, step = coin_kw(s, u) + (STEP[u],)
        atm = round(spot / step) * step   # as live (daily_premium.plan): the grid strike nearest the price, call and put both listed
        ac_s, ap_s = d.option("C", atm, need_from=te), d.option("P", atm, need_from=te)
        straddle = (ac_s[te] + ap_s[te]) if ac_s and ap_s and te in ac_s and te in ap_s else None
        em_mkt = straddle / 0.8 if straddle else None   # E|move| = 0.8 sigma sqrt(T) S  ->  sigma sqrt(T) S
        if s.get("em_source", "straddle") == "straddle":
            if not em_mkt:
                return {"skip": "no at-the-money straddle"}
            em = em_mkt
        else:
            em = em_real
        if s.get("min_iv_rv") and em_mkt and em_real and em_mkt / em_real < float(s["min_iv_rv"]):
            return {"skip": "options cheap vs recent moves"}
        if s.get("max_iv_rv") and em_mkt and em_real and em_mkt / em_real > float(s["max_iv_rv"]):
            return {"skip": "options expensive vs recent moves"}
        t0_px = sp.get(te0 - te0 % 86400)   # midnight UTC of the entry's own day
        pre_move = abs(spot - t0_px) / em if t0_px else 0.0
        if s.get("max_pre_move") and pre_move > float(s["max_pre_move"]):
            return {"skip": "big move before entry"}
        premium = s.get("strike_rule", "em") == "premium"
        # The K x EM spread (both sides) must be listed, also under the premium rule: its strikes are
        # where the premium search starts, and a chain too short to reach them skips the day (a filter:
        # removing it tested worse, Dec 2026). Live applies the same check (daily_premium.plan).
        sc, sc_s = d.first_listed("C", spot + k * em, +1, te)
        sp_, sp_s = d.first_listed("P", spot - k * em, -1, te)
        if sc is None or sp_ is None:
            return {"skip": "short strikes not listed"}
        lc, lc_s = d.first_listed("C", sc + max(step, w * em), +1, te)
        lp, lp_s = d.first_listed("P", sp_ - max(step, w * em), -1, te)
        if lc is None or lp is None:
            return {"skip": "wing strikes not listed"}
        legs = [("C", sc, lc, sc_s, lc_s), ("P", sp_, lp, sp_s, lp_s)]
        trend_avg = None
        th = int(s.get("trend_hours", 24))
        hist = [sp[t] for t in sorted(sp) if te0 - th * 3600 <= t < te0]
        if len(hist) < th * 6:
            return {"skip": "not enough history for the trend"}
        trend_avg = sum(hist) / len(hist)
        up = spot > trend_avg
        legs = [l for l in legs if l[0] == ("P" if up else "C")]
        def cost_in(legs):
            c = f = 0.0
            for typ, ks, kl, a, b in legs:
                ps, pl = a[te], b[te]
                c += (ps - half_spread(u, ps)) - (pl + half_spread(u, pl))
                f += fee(spot, ps - half_spread(u, ps), u) + fee(spot, pl + half_spread(u, pl), u)
            return max(abs(kl - ks) for typ, ks, kl, a, b in legs) - c + f
        em_max_loss = cost_in(legs)   # the K x EM spread: sets the size when size_from_em_strikes
        if s.get("strike_rule", "em") == "premium":
            new = []
            for typ, ks, kl, a, b in legs:
                q = 1 if typ == "C" else -1
                marks = _side_marks(d, typ, ks, q, spot, te, float(s["short_premium"]) * em)
                ks2 = premium_short(spot, em, marks, q, float(s["short_premium"]))
                if ks2 is None:
                    return {"skip": "no option priced near the target"}
                kl2, b2 = d.first_listed(typ, ks2 + q * max(step, w * em), q, te)
                if kl2 is None:
                    return {"skip": "wing strikes not listed"}
                new.append((typ, ks2, kl2, d.option(typ, ks2, need_from=te), b2))
            legs = new
            for typ, ks, kl, a, b in legs:
                if typ == "C":
                    sc, lc = ks, kl
                else:
                    sp_, lp = ks, kl
        credit = fees = spread_in = 0.0
        for typ, ks, kl, a, b in legs:
            ps, pl = a[te], b[te]
            credit += (ps - half_spread(u, ps)) - (pl + half_spread(u, pl))
            fees += fee(spot, ps - half_spread(u, ps), u) + fee(spot, pl + half_spread(u, pl), u)   # on the fill prices
            spread_in += half_spread(u, ps) + half_spread(u, pl)
        width = max(abs(kl - ks) for typ, ks, kl, a, b in legs)
        if credit <= 0:
            return {"skip": "no credit after the spread"}
        if s.get("max_credit_ratio") and credit / width > float(s["max_credit_ratio"]):
            return {"skip": "credit too rich (market expects a big move)"}
        max_loss = width - credit + fees
        tp = float(s["tp"] or 0)
        sl_x = float(s.get("sl_x") or 0)
        sl_confirm, hits = max(1, int(s.get("sl_confirm") or 1)), 0
        # paper liquidation estimate (liq_guard): each sold leg's margin = the spread width less its credit;
        # the whole trade closes once the sold leg's mark has risen liq_close_at of that from its fill
        liq_at = float(s.get("liq_close_at") or 0)
        liq_levels = []
        if liq_at > 0:
            for typ, ks, kl, a, b in legs:
                se, le = a[te] - half_spread(u, a[te]), b[te] + half_spread(u, b[te])
                margin = max(abs(kl - ks) - (se - le), 0.0)
                if margin > 0:
                    liq_levels.append((a, se + liq_at * margin))
        path = []   # (time, cost to close incl. fees) every 5 minutes until the exit
        exit_cost, reason, xt = None, "EXPIRY", texp
        exit_fees = spread_out = 0.0
        exit_t = None
        dsl_x = float(s.get("default_sl_atr") or 0)
        dsl = DefaultStop(u, day, d, legs[0], credit, te, texp, em, dsl_x) if dsl_x > 0 and len(legs) == 1 else None
        stop, stop_fill = None, None
        # the optional profit lock (trail_rules.py, s["profit_lock"]): best profit as a share of the credit so far
        plock, lock_best = bool(s.get("profit_lock")), None

        def close_at(t):
            """(buy-back cost, its fees, its half spreads) of the legs at the close of the candle starting at t,
            None without every leg's price."""
            cost = cfees = cspread = 0.0
            for typ, ks, kl, a, b in legs:
                if t not in a or t not in b:
                    return None
                ps, pl = a[t], b[t]
                xs, xl = ps + half_spread(u, ps), max(pl - half_spread(u, pl), 0.0)   # buy back at the offer, sell at the bid
                cost += xs - xl
                cfees += fee(sp.get(t, spot), xs, u) + fee(sp.get(t, spot), xl, u)  # Delta's fee on the fill, at the price then
                cspread += half_spread(u, ps) + min(half_spread(u, pl), pl)
            return cost, cfees, cspread

        # every 5-minute candle that closes before expiry: the one closing at expiry is seen live only once the
        # options have expired (the trade then settles), so it is not checked here either; up to now: every
        # candle closed by asof
        end = texp - BAR if asof is None else min(texp - BAR, asof - BAR + 1)
        for t in range(te + BAR, end, BAR):
            c = close_at(t)
            if c is None:
                continue
            cost, cfees, cspread = c
            path.append((t + BAR, cost + cfees))
            hit = dsl.hit(t) if dsl is not None else None
            if hit:     # the default stop-loss: checked before the take-profit, its level is reached within the bar
                lvl, px, la, lc = hit
                typ, ks, kl, a, b = legs[0]
                ps2, pl2 = dsl.exit_prices(t, a[t], b[t], px)
                xs, xl = ps2 + half_spread(u, ps2), max(pl2 - half_spread(u, pl2), 0.0)
                exit_fees = fee(px, xs, u) + fee(px, xl, u)
                exit_cost, reason, xt = xs - xl + exit_fees, "DEFAULT_STOP", t + BAR
                spread_out = half_spread(u, ps2) + min(half_spread(u, pl2), pl2)
                exit_t, stop_fill = t, (xs, xl)
                path[-1] = (t + BAR, exit_cost)
                stop = {"level": lvl, "price": px, "atr_level": la, "chain_level": lc}
                break
            if tp and cost <= (1 - tp) * credit:
                exit_cost, reason, xt = cost + cfees, "TAKE_PROFIT", t + BAR
                exit_fees, spread_out = cfees, cspread
                exit_t = t
                break
            if plock:   # after the take-profit, as live (daily_premium._profit_lock), on the same candle close
                lock_best, locked = trail_rules.lock_check(credit - cost, credit, lock_best)
                if locked:
                    exit_cost, reason, xt = cost + cfees, "PROFIT_LOCK", t + BAR
                    exit_fees, spread_out = cfees, cspread
                    exit_t = t
                    break
            if sl_x and cost >= sl_x * credit:
                hits += 1
                if hits >= sl_confirm:
                    exit_cost, reason, xt = cost + cfees, "STOP_LOSS", t + BAR
                    exit_fees, spread_out = cfees, cspread
                    exit_t = t
                    break
            else:
                hits = 0
            if liq_levels and any(a[t] >= level for a, level in liq_levels):
                exit_cost, reason, xt = cost + cfees, "LIQ_GUARD", t + BAR
                exit_fees, spread_out = cfees, cspread
                exit_t = t
                break
        mark_time = None
        if exit_cost is None and not settled:      # still running: valued at the latest candle with every price
            exit_t = path[-1][0] - BAR if path else te
            cost, cfees, cspread = close_at(exit_t)
            exit_cost, reason, xt = cost + cfees, "OPEN", texp
            exit_fees, spread_out, mark_time = cfees, cspread, _iso(exit_t + BAR)
        if settled:
            # Delta's own settlement, as the paper trade settles (options_trading.settle_expired)
            settle, settle_src = settlement(u, day, legs[0][1], sp, texp)
        else:                                      # not out yet (the trade closed before expiry, or is open)
            settle = settle_src = None
        if exit_cost is None:
            exit_cost = sum(max(0.0, min(abs(kl - ks), (settle - ks) if typ == "C" else (ks - settle)))
                            for typ, ks, kl, a, b in legs)
        pnl = credit - fees - exit_cost
        # per-leg fills: short sold / long bought at entry; short bought back / long sold at exit
        fills = []
        for typ, ks, kl, a, b in legs:
            name = "put" if typ == "P" else "call"
            ps, pl = a[te], b[te]
            if stop_fill is not None:
                xs, xl = stop_fill
            elif exit_t is not None:
                xs, xl = a[exit_t] + half_spread(u, a[exit_t]), max(b[exit_t] - half_spread(u, b[exit_t]), 0.0)
            else:
                xs = max(0.0, (settle - ks) if typ == "C" else (ks - settle))
                xl = max(0.0, (settle - kl) if typ == "C" else (kl - settle))
            fills.append({"leg": f"short_{name}", "strike": ks, "action": "sell", "entry": ps - half_spread(u, ps), "exit": xs})
            fills.append({"leg": f"long_{name}", "strike": kl, "action": "buy", "entry": pl + half_spread(u, pl), "exit": xl})
        # loss used for sizing: the full max loss, or (size_on_stop) the loss at the stop
        size_loss = em_max_loss if s.get("strike_rule", "em") == "premium" and s.get("size_from_em_strikes", True) else max_loss
        if sl_x and s.get("size_on_stop"):
            size_loss = min(max_loss, (sl_x - 1) * credit + 2 * fees)
        return {"underlying": u, "day": day.strftime("%Y-%m-%d"), "entry_time": _iso(te0), "exit_time": _iso(xt),
                "spot": spot, "sigma": sigma, "expected_move": em, "em_realized": em_real, "em_market": em_mkt,
                "pre_move": pre_move, "credit_ratio": credit / width, "settle": settle, "settle_source": settle_src, "trend_avg": trend_avg,
                "leg_prices": {f"{typ}{ks:g}": a[te] for typ, ks, kl, a, b in legs} | {f"{typ}{kl:g}": b[te] for typ, ks, kl, a, b in legs},
                "short_put": sp_, "long_put": lp, "short_call": sc, "long_call": lc,
                "sides": "".join(l[0] for l in legs), "credit": credit, "fees": fees,
                "exit_fees": exit_fees, "spread_cost": spread_in + spread_out, "fills": fills, "exit_cost": exit_cost, "width": width,
                "max_loss": max_loss, "size_loss": size_loss, "pnl": pnl, "r": pnl / size_loss, "reason": reason,
                "atm_iv": annual_iv(em_mkt, spot, (texp - te0) / 3600), "path": path, "default_stop": stop,
                "profit_lock_best": lock_best if plock else None} \
            | ({"mark_time": mark_time} if mark_time else {})
    finally:
        d.save()


def _iso(t):
    return datetime.fromtimestamp(t, timezone.utc).isoformat()


def liq_close_at():
    """The paper liquidation estimate's level for the option backtests (liq_guard.option_close_at): a trade
    is closed whole once a sold leg's mark has risen by this share of its estimated margin (the spread's
    width less the net credit), as the paper watchdog closes it. 0 = off (liq_paper_options unticked)."""
    try:
        import liq_guard
        return liq_guard.option_close_at()
    except Exception:
        return 0.0


# ---------------------------------------------------------------- backtest
def run_backtest(from_date, to_date, settings=None, start_capital=1000.0, progress=None, upto_now=False):
    """from/to: 'YYYY-MM-DD' (UTC days, inclusive). Returns the report dict.
    start_capital = the strategy's capital (already the account share). upto_now: a to_date of today runs up to
    now (asof_for: today's trades so far, the running ones listed open and not counted); else (live's pause) only
    settled days."""
    asof = asof_for(to_date) if upto_now else None
    trades, skips, s, unders, to_day = select_trades(from_date, to_date, settings, progress, asof=asof)
    return _report(trades, skips, s, unders, start_capital, from_date, to_day, asof=asof)


def backtest_days(d0, to_date, expiry_hours, asof=None):
    """(last day, [expiry days]) a backtest from d0 (datetime, 00:00 UTC) to to_date ('YYYY-MM-DD') tests. Without
    asof the expiry days that have settled (expiry_hours: the coins' expiry hours, UTC); with it (a backtest up to
    now) every day up to tomorrow's expiry, whose evening entries (13-17 UTC, Iron condor 16:05) may already be
    open - the entries after asof are dropped as they are simulated."""
    d1 = datetime.strptime(to_date, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    today = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    if asof is not None:
        d1 = today + timedelta(days=1)
    else:
        last_full = today
        if datetime.now(timezone.utc).hour < max(expiry_hours) + 1:
            last_full -= timedelta(days=1)   # today's expiry has not settled yet
        d1 = min(d1, last_full)
    return d1, [d0 + timedelta(days=i) for i in range((d1 - d0).days + 1)] if d1 >= d0 else []


def select_trades(from_date, to_date, settings=None, progress=None, asof=None):
    """The trades the rules take, in per-coin units, before sizing (no capital needed): every filter here
    works in R. Returns (trades, skips, settings, underlyings, last day 'YYYY-MM-DD'). Shared with the
    combined backtest (combo_bt), which sizes them from one pot. asof (asof_for): up to now - the entries
    made by then, the trades still running open (simulate_day), and to_date as the last day."""
    s = {**DEFAULTS, **(settings or {})}
    if s.get("liq_close_at") is None:
        s["liq_close_at"] = liq_close_at()   # the paper liquidation estimate, from the risk settings
    if s.get("profit_lock") is None:         # the optional profit lock: the saved setting, as live
        s["profit_lock"] = trail_rules.enabled("daily_premium")
    unders = [u for u in s["underlyings"] if u in UNDERLYINGS] or list(UNDERLYINGS)
    d0 = datetime.strptime(from_date, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    d1, days = backtest_days(d0, to_date, [expiry_hour(x) for x in unders], asof)
    # the losing-streak pause also measures the trades of the PAUSE_LOOKBACK_DAYS before the first day, as live
    # (daily_premium._compute_pause) does: they go through the same filters up to the pause, then are left out
    warm = [d0 - timedelta(days=i) for i in range(PAUSE_LOOKBACK_DAYS, 0, -1)] \
        if s.get("pause_below_avg_days") and days else []
    hours = sorted({int(h) for h in (s.get("entry_hours_utc") or [s["entry_hour_utc"]])})
    jobs = [(u, d, h) for d in warm + days for u in unders for h in hours]
    results, done = {}, 0
    lock = threading.Lock()

    def one(job):
        nonlocal done
        u, d, h = job
        try:
            r = simulate_day(u, d, {**s, "entry_hour_utc": h}, asof)
            r["entry_hour"] = h
        except Exception as e:
            r = {"skip": f"data error: {e}"}
        with lock:
            done += 1
            if progress:
                progress(done, len(jobs))
        return job, r

    with ThreadPoolExecutor(4) as ex:
        for job, r in ex.map(one, jobs):
            results[job] = r

    trades, skips = [], []
    for d in warm + days:
        for u in unders:
            for h in hours:
                r = results[(u, d, h)]
                if r.get("future"):    # up to now: not entered yet
                    continue
                if "skip" in r:
                    skips.append({"day": d.strftime("%Y-%m-%d"), "underlying": u, "entry_hour": h, "reason": r["skip"]})
                else:
                    trades.append(r)
    if s.get("one_open_total"):
        trades = one_open_total(trades, skips)
    elif s.get("one_per_coin", True):
        trades = one_at_a_time(trades, skips)
    trades = daily_loss_limit(trades, s.get("daily_loss_pct"), float(s["risk_pct"]), skips)
    trades = max_per_day(trades, s.get("max_trades_per_day"), skips)
    trades = pause_below_average(trades, s.get("pause_below_avg_days"), skips)
    if warm:                       # the warm-up days only fed the pause
        trades = [t for t in trades if t["day"] >= from_date]
        skips = [x for x in skips if x["day"] >= from_date]
    trades = skip_weekdays(trades, s.get("skip_weekdays"), skips)
    return trades, skips, s, unders, to_date if asof is not None else d1.strftime("%Y-%m-%d")


def annual_iv(em_mkt, spot, hours):
    """The ATM straddle's annual implied volatility: em_mkt = straddle / 0.8 = sigma sqrt(T) S."""
    if not em_mkt or not spot or not hours or hours <= 0:
        return None
    return em_mkt / spot / math.sqrt(hours / 8760.0)


def iv_size(s, atm_iv):
    """Share of the normal lots: low_iv_size in a calm market (annual IV <= low_iv), else 1."""
    if s.get("low_iv") and atm_iv is not None and atm_iv <= float(s["low_iv"]):
        return float(s.get("low_iv_size") if s.get("low_iv_size") is not None else 1.0)
    return 1.0


WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


def skip_weekdays(trades, days, skips=None):
    """Drops the entries made on these UTC weekdays (after the pause, which counts them)."""
    if not days:
        return trades
    days = {int(x) for x in days}
    out = []
    for t in trades:
        wd = datetime.fromisoformat(t["entry_time"]).weekday()
        if wd in days:
            if skips is not None:
                skips.append({"day": t["day"], "underlying": t["underlying"], "entry_hour": t.get("entry_hour"),
                              "reason": f"no trades on {WEEKDAYS[wd]}"})
            continue
        out.append(t)
    return out


def results_curve(trades, before_day):
    """The strategy's running result in R (a trade's P&L / the loss it was sized
    by), one point per UTC day on which trades settled, counting only trades
    that settled before `before_day` ('YYYY-MM-DD'). Starts at 0."""
    by_day = {}
    for t in trades:
        d = t["exit_time"][:10]
        if d < before_day:
            by_day[d] = by_day.get(d, 0.0) + t["r"]
    curve = [0.0]
    for d in sorted(by_day):
        curve.append(curve[-1] + by_day[d])
    return curve


def pause_check(trades, n, day):
    """Losing-streak pause for `day`: True when the running result (results_curve)
    is below its average of the last n points. Returns (paused, gap in R)."""
    n = int(n or 0)
    curve = results_curve(trades, day)
    if n < 2 or len(curve) <= n:
        return False, None
    gap = curve[-1] - sum(curve[-n:]) / n
    return gap < 0, gap


def pause_below_average(trades, n, skips=None):
    """Drops every trade of a day on which pause_check says pause. The result
    is measured on ALL the trades (also the dropped ones), as live tracks the
    skipped trades to know when the streak has ended."""
    if not n:
        return trades
    out, paused = [], {}
    for t in sorted(trades, key=lambda t: (t["entry_time"], t["underlying"])):
        day = t["entry_time"][:10]
        if day not in paused:
            paused[day] = pause_check(trades, n, day)[0]
        if paused[day]:
            if skips is not None:
                skips.append({"day": t["day"], "underlying": t["underlying"], "entry_hour": t.get("entry_hour"),
                              "reason": f"paused: results below their {int(n)}-day average"})
            continue
        out.append(t)
    return out


def one_open_total(trades, skips=None):
    """One open trade at a time across all coins."""
    out, busy = [], ""
    for t in sorted(trades, key=lambda t: (t["entry_time"], t["underlying"])):
        if busy > t["entry_time"]:
            if skips is not None:
                skips.append({"day": t["day"], "underlying": t["underlying"], "entry_hour": t.get("entry_hour"),
                              "reason": "another trade still open"})
            continue
        out.append(t)
        busy = t["exit_time"]
    return out


def one_at_a_time(trades, skips=None):
    """One open trade per coin: a later entry is skipped while the coin's
    earlier trade (same day) has not been closed yet."""
    out, busy = [], {}
    for t in sorted(trades, key=lambda t: (t["entry_time"], t["underlying"])):
        if busy.get(t["underlying"], "") > t["entry_time"]:
            if skips is not None:
                skips.append({"day": t["day"], "underlying": t["underlying"], "entry_hour": t.get("entry_hour"),
                              "reason": "earlier trade still open"})
            continue
        out.append(t)
        busy[t["underlying"]] = t["exit_time"]
    return out


def _apply_daily_stop(sized, limit):
    """Daily stop: every 5 minutes add up the day's P&L (closed trades + open
    ones at their buy-back cost); once it reaches -limit USD, close every
    trade still open at that moment."""
    events = []
    for i, (t, cv, lots, _) in enumerate(sized):
        if lots <= 0:
            continue
        base = t["credit"] - t["fees"]
        for ts, cost in t.get("path") or []:
            events.append((ts, i, (base - cost) * cv * lots))
    if not events:
        return sized
    exit_ts = {i: datetime.fromisoformat(t["exit_time"]).timestamp() for i, (t, _, _, _) in enumerate(sized)}
    entry_ts = {i: datetime.fromisoformat(t["entry_time"]).timestamp() for i, (t, _, _, _) in enumerate(sized)}
    open_pnl = {}
    for ts in sorted({e[0] for e in events}):
        for e in events:
            if e[0] == ts:
                open_pnl[e[1]] = e[2]
        total = 0.0
        for i, (t, cv, lots, _) in enumerate(sized):
            if lots <= 0 or ts < entry_ts[i]:
                continue
            total += t["pnl"] * cv * lots if ts >= exit_ts[i] else open_pnl.get(i, 0.0)
        if total <= -limit:
            out = []
            for i, (t, cv, lots, pll) in enumerate(sized):
                if lots > 0 and entry_ts[i] <= ts < exit_ts[i] and i in open_pnl:
                    pnl_coin = open_pnl[i] / (cv * lots)
                    t = {**t, "pnl": pnl_coin, "r": pnl_coin / t.get("size_loss", t["max_loss"]),
                         "reason": "DAILY_STOP", "exit_time": _iso(ts)}
                out.append((t, cv, lots, pll))
            return out
    return sized


def _apply_usd_stop(t, usd_stop, cv, lots):
    """Dollar stop on a sized trade: the first 5-minute check whose open loss
    is >= usd_stop closes it at that check's buy-back cost."""
    if not usd_stop or lots <= 0:
        return t
    per_coin = float(usd_stop) / (cv * lots)
    open_cost = t["credit"] - t["fees"]   # pnl per coin = open_cost - cost
    for ts, cost in t.get("path") or []:
        if open_cost - cost <= -per_coin:
            pnl = open_cost - cost
            return {**t, "pnl": pnl, "r": pnl / t.get("size_loss", t["max_loss"]), "reason": "STOP_LOSS",
                    "exit_time": _iso(ts), "exit_cost": cost}
    return t


def max_per_day(trades, n, skips=None):
    """Keep only the first n trades of each UTC day (by entry time)."""
    if not n:
        return trades
    out, count = [], {}
    for t in sorted(trades, key=lambda t: (t["entry_time"], t["underlying"])):
        day = t["entry_time"][:10]   # as live: the UTC date it was opened
        if count.get(day, 0) >= int(n):
            if skips is not None:
                skips.append({"day": t["day"], "underlying": t["underlying"], "entry_hour": t.get("entry_hour"),
                              "reason": f"{n} trades already today"})
            continue
        count[day] = count.get(day, 0) + 1
        out.append(t)
    return out


def daily_loss_limit(trades, limit_pct, risk_pct, skips=None):
    """Skip entries once the same day's CLOSED trades have lost limit_pct of the
    capital (a trade's loss in % of capital = risk % x its R)."""
    if not limit_pct:
        return trades
    out = []
    for t in sorted(trades, key=lambda t: (t["entry_time"], t["underlying"])):
        closed = sum(risk_pct * x["r"] for x in out
                     if x["entry_time"][:10] == t["entry_time"][:10] and x["exit_time"] <= t["entry_time"])
        if closed <= -float(limit_pct):
            if skips is not None:
                skips.append({"day": t["day"], "underlying": t["underlying"], "entry_hour": t.get("entry_hour"),
                              "reason": "daily loss limit reached"})
            continue
        out.append(t)
    return out


def is_open(t):
    """A trade still running at the end of a backtest up to now (simulate_day's reason "OPEN"; a $ stop or the
    daily stop that closed it while sizing gave it another reason)."""
    return t.get("reason") == "OPEN"


def open_row(t, cv, lots, per_lot_loss, equity_before):
    """A sized open trade as the report lists it: its P&L at the latest price, no balance (not counted yet)."""
    return {**sized_row(t, cv, lots, per_lot_loss, equity_before, None), "win": None}


def open_summary(summary, open_rows, asof):
    """Adds a backtest up to now's open trades and data time to its summary."""
    summary.update(open_trades=len(open_rows), open_pnl=round(sum(r["pnl_usd"] for r in open_rows), 2),
                   data_to=_iso(asof))


def _report(trades, skips, s, unders, start_capital, from_date, to_date, asof=None):
    """Sizes every condor (lots: max loss <= risk% of current capital),
    compounds, and summarizes. s["size_from_start"]: sized from the start capital
    instead (iron condor with a fixed amount set, account_usd); s["skip_zero_lots"]: a trade too small for one
    contract is a skipped day, not a 0-lot trade (as the iron condor paper trade).
    Open trades (a backtest up to now, is_open) are sized as the others but listed apart in "open_trades", with
    no effect on the balance, the curve, the months or the summary's figures (summary: open_trades, open_pnl,
    data_to = the time prices were read to).
    s["double_after_losses"]: 2x after 3 losses (loss_double) - each day's trades are marked from the slot's
    earlier trades before they are sized; the summary gets the loss_double counts."""
    equity = float(start_capital)
    peak, max_dd = equity, 0.0
    trades = drop_calm(trades, s, skips)
    curve = [{"time": from_date + "T00:00:00+00:00", "equity": round(equity, 2)}]
    month = {}
    out, open_rows = [], []
    streaks = loss_double.Streaks() if s.get("double_after_losses") else None
    # both underlyings trade at the same time: size each from the same capital
    by_day = {}
    for t in trades:
        by_day.setdefault(t["day"], []).append(t)
    for day in sorted(by_day):
        start_eq, day_pnl = equity, 0.0
        base = float(start_capital) if s.get("size_from_start") else start_eq
        todays = by_day[day] if streaks is None else streaks.mark(by_day[day])
        sized, day_trades = size_day(todays, s, start_eq, base, skips)
        if streaks is not None:     # a trade taken (1+ contracts) counts for its slot: its loss, its place in a 2x run
            for t, _, lots, _ in sized:
                if lots >= 1 and not is_open(t):
                    streaks.take(t, loss_double.bt_lost(t))
        if any(is_open(x[0]) for x in sized):
            open_rows += [open_row(t, cv, lots, pll, start_eq) for t, cv, lots, pll in sized if is_open(t)]
            # day_trades lines up with sized (size_day)
            day_trades = [c for c, x in zip(day_trades, sized) if not is_open(x[0])]
            sized = [x for x in sized if not is_open(x[0])]
        if not sized and all(is_open(t) for t in by_day[day]):
            continue                       # only open trades: nothing settled on this day yet
        for t, cv, lots, per_lot_loss in sized:
            pnl = t["pnl"] * cv * lots
            day_pnl += pnl
            out.append(sized_row(t, cv, lots, per_lot_loss, start_eq, equity + day_pnl))
        equity += day_pnl
        peak = max(peak, equity)
        max_dd = max(max_dd, (peak - equity) / peak if peak > 0 else 0)
        curve.append({"time": day + "T12:00:00+00:00", "equity": round(equity, 2)})
        m = month.setdefault(day[:7], {"month": day[:7], "start": start_eq, "trades": 0, "wins": 0, "pnl": 0.0})
        m["trades"] += len(day_trades)
        m["wins"] += sum(1 for t in day_trades if t["pnl"] > 0)
        m["pnl"] += day_pnl
        m["end"] = equity
    months = month_rows(month, out)
    summary = summarize(out, months, len(skips), start_capital, equity, max_dd, from_date, to_date)
    if streaks is not None:
        summary.update(loss_double.summary(out))
    if asof is not None:
        open_summary(summary, open_rows, asof)
    return {"summary": summary, "settings": s, "by_underlying": by_underlying(out, unders), "months": months,
            "equity_curve": curve, "trades": [_round(t) for t in out], "skipped": skips,
            "open_trades": [_round(t) for t in open_rows]}


def drop_calm(trades, s, skips):
    """Calm market with low_iv_size 0: followed with 0 lots (they already held the coin's slot) - not traded.
    Returns the trades that do trade; the others go to skips."""
    calm = [t for t in trades if iv_size(s, t.get("atm_iv")) <= 0]
    if not calm:
        return trades
    skips.extend({"day": t["day"], "underlying": t["underlying"], "entry_hour": t.get("entry_hour"),
                  "reason": "calm market: followed with 0 lots"} for t in calm)
    return [t for t in trades if iv_size(s, t.get("atm_iv")) > 0]


def size_day(day_trades, s, start_eq, base=None, skips=None):
    """Contracts for one expiry day's trades: max loss <= risk % of base (default start_eq, the capital at
    the start of the day; _report passes the start capital with s["size_from_start"]), the $ cap
    (max_risk_usd), the contracts cap (lots_cap), the calm-market / the trade's own size share, the daily
    limit (counted on start_eq) and the $ stop. s["skip_zero_lots"]: a trade too small for one contract is
    left out and goes to skips. A trade marked loss_double (2x after 3 losses) takes 2x the risk-based contracts
    before the caps (lots_1x: what it would have taken without). Returns ([(trade, contract value, lots, max loss per lot in USD)], the day's
    trades as the month rows count them)."""
    base = start_eq if base is None else base
    risk = float(s["risk_pct"]) / 100.0
    limit = None
    if s.get("daily_limit_usd") or s.get("daily_limit_pct"):
        limit = max(float(s.get("daily_limit_usd") or 0), float(s.get("daily_limit_pct") or 0) / 100 * start_eq)
    used, sized = 0.0, []
    for t in day_trades:
        cv = CONTRACT_VALUE[t["underlying"]]
        per_lot_loss = t.get("size_loss", t["max_loss"]) * cv
        risk_t = float(t["risk_pct"]) / 100.0 if t.get("risk_pct") is not None else risk
        lots = _capped_lots(t, s, base * risk_t, per_lot_loss)
        if t.get("loss_double"):     # 2x after 3 losses: 2x before the caps
            t, lots = {**t, "lots_1x": lots}, _capped_lots(t, s, base * risk_t, per_lot_loss, loss_double.FACTOR)
        if limit is not None and s.get("daily_limit_mode", "budget") == "budget" and per_lot_loss > 0:
            lots = max(0, min(lots, int(max(limit - used, 0) // per_lot_loss)))
            used += per_lot_loss * lots
        t = _apply_usd_stop(t, s.get("usd_stop"), cv, lots)
        sized.append((t, cv, lots, per_lot_loss))
    counted = day_trades
    if s.get("skip_zero_lots"):
        if skips is not None:
            skips.extend({"day": t["day"], "underlying": t["underlying"], "entry_hour": t.get("entry_hour"),
                          "reason": "the capital is too small for one contract"} for t, _, lots, _ in sized if lots < 1)
        sized = [x for x in sized if x[2] >= 1]
        counted = [x[0] for x in sized]
    if limit is not None and s.get("daily_limit_mode") == "stop":
        sized = _apply_daily_stop(sized, limit)
    return sized, counted


def _capped_lots(t, s, risk_usd, per_lot_loss, mult=1):
    """Contracts of one trade before the daily limit: mult x the contracts risk_usd covers (times the
    trade's size_up, e.g. 1.5 on Saturdays for DP 21:30 trend), then the $ cap
    (max_risk_usd), the contracts cap (lots_cap) and the calm-market / the trade's own size share."""
    lots = int(int(risk_usd // per_lot_loss) * float(t.get("size_up", 1.0))) * mult if per_lot_loss > 0 else 0
    if s.get("max_risk_usd") and per_lot_loss > 0:
        lots = min(lots, int(float(s["max_risk_usd"]) // per_lot_loss))
    if s.get("lots_cap"):        # live limit (the strategy's max lots)
        lots = min(lots, int(s["lots_cap"]))
    return int(lots * iv_size(s, t.get("atm_iv")) * float(t.get("size_mult", 1.0)))   # calm market / the trade's own size share


def sized_row(t, cv, lots, per_lot_loss, equity_before, balance_after):
    """A sized trade as the report lists it (USD amounts)."""
    pnl = t["pnl"] * cv * lots
    return {**t, "lots": lots, "max_loss_usd": per_lot_loss * lots, "equity_before": equity_before,
            "fees_usd": (t.get("fees", 0) + t.get("exit_fees", 0)) * cv * lots,
            "spread_usd": t.get("spread_cost", 0) * cv * lots,
            "balance_after": balance_after,
            "credit_usd": t["credit"] * cv * lots, "pnl_usd": pnl,
            "win": pnl > 0 if lots else t["pnl"] > 0}


def month_rows(month, out):
    """month: {'YYYY-MM': {start, end, trades, wins, pnl}} -> the report's month rows (with fees from out)."""
    mfees = {}
    for t in out:
        mfees[t["day"][:7]] = mfees.get(t["day"][:7], 0.0) + t.get("fees_usd", 0)
    months = []
    for k in sorted(month):
        m = month[k]
        months.append({"month": k, "trades": m["trades"], "wins": m["wins"],
                       "win_rate": round(100 * m["wins"] / m["trades"], 1) if m["trades"] else None,
                       "pnl": round(m["pnl"], 2), "return_pct": round(100 * m["pnl"] / m["start"], 2) if m["start"] else None,
                       "balance_start": round(m["start"], 2), "balance_end": round(m["end"], 2),
                       "fees": round(mfees.get(k, 0.0), 2)})
    return months


def by_underlying(out, unders):
    per_u = {}
    for u in unders:
        tu = [t for t in out if t["underlying"] == u]
        if tu:
            ru = np.array([t["r"] for t in tu])
            per_u[u] = {"trades": len(tu), "win_rate": round(100 * float((ru > 0).mean()), 1),
                        "profit_factor": round(float(ru[ru > 0].sum() / -ru[ru < 0].sum()), 2) if (ru < 0).any() else None,
                        "pnl": round(sum(t["pnl_usd"] for t in tu), 2),
                        "fees": round(sum(t.get("fees_usd", 0) for t in tu), 2),
                        "take_profit": sum(1 for t in tu if t["reason"] == "TAKE_PROFIT")}
    return per_u


def summarize(out, months, n_skips, start_capital, equity, max_dd, from_date, to_date):
    """The report's summary: out = sized trades, months = month_rows, max_dd = deepest fall (0-1) of
    the day-end balance."""
    r = np.array([t["r"] for t in out]) if out else np.array([])
    gains, losses = r[r > 0].sum() if len(r) else 0, -r[r < 0].sum() if len(r) else 0
    mret = [m["return_pct"] for m in months if m["return_pct"] is not None]
    summary = {
        "from_date": from_date, "to_date": to_date, "start_capital": round(start_capital, 2),
        "end_capital": round(equity, 2), "total_return_pct": round(100 * (equity / start_capital - 1), 2) if start_capital else None,
        "trades": len(out), "wins": int((r > 0).sum()) if len(r) else 0,
        "win_rate": round(100 * float((r > 0).mean()), 1) if len(r) else None,
        "profit_factor": round(float(gains / losses), 2) if losses else None,
        "max_drawdown_pct": round(100 * max_dd, 2),
        "avg_month_pct": round(float(np.mean(mret)), 2) if mret else None,
        "worst_month_pct": round(min(mret), 2) if mret else None,
        "best_month_pct": round(max(mret), 2) if mret else None,
        "losing_months": sum(1 for x in mret if x < 0), "months": len(mret),
        "take_profit_exits": sum(1 for t in out if t["reason"] == "TAKE_PROFIT"),
        "expiry_exits": sum(1 for t in out if t["reason"] == "EXPIRY"),
        "liq_guard_exits": sum(1 for t in out if t["reason"] == "LIQ_GUARD"),
        "default_stop_exits": sum(1 for t in out if t["reason"] == "DEFAULT_STOP"),
        "profit_lock_exits": sum(1 for t in out if t["reason"] == "PROFIT_LOCK"),
        "worst_trade_pct": round(100 * min((t["pnl_usd"] / t["equity_before"] for t in out if t["equity_before"] > 0), default=0), 2),
        "skipped_days": n_skips,
        "total_fees": round(sum(t.get("fees_usd", 0) for t in out), 2),
        "total_spread_cost": round(sum(t.get("spread_usd", 0) for t in out), 2),
        "net_profit": round(equity - start_capital, 2),
    }
    summary["gross_profit"] = round(summary["net_profit"] + summary["total_fees"] + summary["total_spread_cost"], 2)
    return summary


def _round(t):
    return {k: (round(v, 6) if isinstance(v, float) else v) for k, v in t.items() if k != "path"}
