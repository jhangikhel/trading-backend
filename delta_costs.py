"""What Delta Exchange charges and pays on a trade: fee rates, fill prices and commissions, funding.

Paper trades are simulated on the real (production) Delta exchange's own data, never testnet:
  - fills: a market order at Delta's best ask (buy) / best bid (sell) right now (touch);
  - fees: Delta's fee rates for the product (GET /v2/products/{symbol}: taker_commission_rate,
    maker_commission_rate; options: taker rate x coin price capped at premium_commission_rate x
    premium), read from Delta and cached; the 2026-12-24 rates when Delta can't be read; plus 18%
    GST on every fee (Delta's listed rates leave it out, the commission it charges includes it);
  - funding: at each of the symbol's funding times, Delta's funding rate then (FUNDING:{symbol}
    candles, percent per interval) x the position value at Delta's mark price then (MARK:{symbol}).
    Longs pay a positive rate, shorts receive it.
Live trades take Delta's own figures: the order's average_fill_price and paid_commission
(order_fill), and the 'funding' entries of the wallet (live_funding).

Backtests use the same fee rates, GST included (trade_rules.py, daily_premium_bt.fee), and no funding.

Funding times: every rate_exchange_interval seconds from 00:00 UTC (8 h: 00:00 / 08:00 / 16:00 UTC;
XAUTUSD every 4 h). A FUNDING candle keeps one value from a funding time to the next: read here as
the rate exchanged at the start of that interval (Delta doesn't document it).
"""
import threading
import time

import requests

import app_logger
import fetch_data
from trade_rules import GST

# Delta's rates on 2026-12-24 - only used when Delta can't be read.
_STOCKS = ("QQQBUSD", "NVDABUSD", "ANTBUSD", "GOOGLBUSD", "TSLABUSD", "MSFTBUSD", "AAPLBUSD", "AMZNBUSD",
           "METABUSD")
FALLBACK_FUTURES_RATES = {"BTCUSD": (0.0005, 0.0002), "ETHUSD": (0.0005, 0.0002), "SOLUSD": (0.0005, 0.0002),
                          "XAUTUSD": (0.0001, 0.0001), "SLVONUSD": (0.0001, 0.0001),
                          **{s: (0.0002, 0.0002) for s in _STOCKS}}
DEFAULT_FUTURES_RATES = (0.0005, 0.0002)            # (taker, maker) of a symbol not listed above
FALLBACK_OPTION_RATES = (0.0001, 0.035)             # (taker rate, premium cap): every BTC / ETH / XAUT option
FALLBACK_FUNDING_SECONDS = {"XAUTUSD": 4 * 3600}
DEFAULT_FUNDING_SECONDS = 8 * 3600

TARGET_REASONS = ("T1", "T2", "T3")                 # exits by a resting limit order: maker rate
OPTION_RATES_SECONDS = 6 * 3600
FAILED_SECONDS = 300
HTTP_TIMEOUT = 8

_opt = {}                                           # underlying -> (read at, good for, (taker, cap))
_olock = threading.Lock()


# ---------------------------------------------------------------- fee rates
def futures_rates(symbol):
    """(taker, maker) fee rate a futures fill pays: Delta's listed rate plus GST."""
    taker, maker = listed_futures_rates(symbol)
    return taker * (1 + GST), maker * (1 + GST)


def listed_futures_rates(symbol):
    """(taker, maker) fee rate of a futures symbol as Delta lists it, before GST (product listing,
    cached an hour, delta_margin.rates), else its 2026-12-24 rates."""
    fallback = FALLBACK_FUTURES_RATES.get(symbol, DEFAULT_FUTURES_RATES)
    if not symbol:
        return fallback
    import delta_margin
    r = delta_margin.rates(symbol)
    if not r or r.get("taker") is None:
        return fallback
    return r["taker"], (r["maker"] if r.get("maker") is not None else r["taker"])


def taker_rate(symbol):
    return futures_rates(symbol)[0]


def entry_rate(symbol, limit=False):
    """A market entry pays the taker rate, a resting limit entry the maker rate."""
    taker, maker = futures_rates(symbol)
    return maker if limit else taker


def exit_rate(symbol, reason):
    """Target exits rest as limit orders (maker); stops, time / manual / kill-switch exits are market
    orders (taker)."""
    taker, maker = futures_rates(symbol)
    return maker if reason in TARGET_REASONS else taker


def option_rates(underlying):
    """(taker rate, premium cap) an option fill pays: Delta's listed rates plus GST.
    Fee per coin = min(taker x coin price, cap x premium)."""
    taker, cap = listed_option_rates(underlying)
    return taker * (1 + GST), cap * (1 + GST)


def listed_option_rates(underlying):
    """(taker rate, premium cap) of an underlying's options as Delta lists them, before GST (option
    list, cached 6 h), else (0.0001, 0.035)."""
    if not underlying:
        return FALLBACK_OPTION_RATES
    with _olock:
        hit = _opt.get(underlying)
    if hit is not None and time.time() - hit[0] < hit[1]:
        return hit[2]
    got, keep = FALLBACK_OPTION_RATES, FAILED_SECONDS
    try:
        import options_market
        keep = OPTION_RATES_SECONDS
        for p in options_market.products():
            if (p.get("underlying") == underlying and p.get("taker_commission_rate") is not None
                    and p.get("premium_commission_rate")):
                got = (p["taker_commission_rate"], p["premium_commission_rate"])
                break
    except Exception:
        keep = FAILED_SECONDS
    with _olock:
        _opt[underlying] = (time.time(), keep, got)
    return got


def futures_fee(symbol, units, price, reason=None, limit_entry=False):
    """Fee of a futures fill at Delta's rates plus GST: an entry (reason None) or an exit for `reason`."""
    rate = entry_rate(symbol, limit_entry) if reason is None else exit_rate(symbol, reason)
    return abs(float(units)) * float(price) * rate


# ---------------------------------------------------------------- prices and fills
def _num(v, default=None):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return default
    return f if f == f else default


def touch(symbol, action, fallback=None):
    """(price, "ask" / "bid" / "mark") a market order would fill at on Delta now: a buy at the best
    ask, a sell at the best bid (GET /v2/tickers/{symbol}). `fallback` (the mark) when Delta has
    no quote or can't be read."""
    side = "best_ask" if action in ("buy", "long") else "best_bid"
    try:
        r = requests.get(f"{fetch_data.BASE}/tickers/{symbol}", timeout=HTTP_TIMEOUT)
        r.raise_for_status()
        q = ((r.json() or {}).get("result") or {}).get("quotes") or {}
        px = _num(q.get(side))
        if px and px > 0:
            return px, side[5:]
    except Exception as e:
        app_logger.log_warning("delta_costs", f"{symbol}: no {side.replace('_', ' ')} from Delta ({e}) - the mark is used")
    return fallback, "mark"


def _filled(o):
    return (isinstance(o, dict) and o.get("state") == "closed" and (_num(o.get("average_fill_price")) or 0) > 0
            and (_num(o.get("unfilled_size"), 0) or 0) == 0)


def order_fill(broker, order):
    """(average fill price, commission USD) of a Delta order: from the reply when it already shows
    the fill, else from reading the order once (GET /v2/orders/{id}; what that read shows wins, the
    reply fills in what it leaves out). None for what Delta doesn't report. The commission is Delta's
    paid_commission (taken as a charge), only once the order is done (state closed)."""
    if not isinstance(order, dict):
        return None, None
    o = order
    if not _filled(o) and o.get("id") is not None and broker is not None:
        try:
            got = broker.get_order(o["id"])
            if isinstance(got, dict):
                o = {**order, **{k: v for k, v in got.items() if v is not None}}
        except Exception as e:
            app_logger.log_warning("delta_costs", f"Order {o.get('id')}: fill not read from Delta ({e})")
    px = _num(o.get("average_fill_price"))
    if not px or px <= 0:
        return None, None
    fee = _num(o.get("paid_commission"))
    return px, (abs(fee) if fee is not None and o.get("state") == "closed" else None)


# ---------------------------------------------------------------- funding
def funding_interval(symbol):
    """Seconds between the symbol's funding exchanges (Delta's rate_exchange_interval)."""
    import delta_margin
    r = delta_margin.rates(symbol) if symbol else None
    s = (r or {}).get("funding_s")
    return int(s) if s else FALLBACK_FUNDING_SECONDS.get(symbol, DEFAULT_FUNDING_SECONDS)


def funding_times(symbol, since, until):
    """The funding times (unix seconds) after `since`, up to and including `until`."""
    step = funding_interval(symbol)
    first = (int(since.timestamp()) // step + 1) * step
    return list(range(first, int(until.timestamp()) + 1, step))


def _hourly(symbol, start, end):
    """{candle open time: open} of Delta's 1h candles of `symbol` (FUNDING:... / MARK:...) from
    `start` to `end` (unix seconds, inclusive)."""
    out = {}
    t = start
    while t <= end:
        stop = min(end, t + 1500 * 3600)
        r = requests.get(f"{fetch_data.BASE}/history/candles",
                         params={"resolution": "1h", "symbol": symbol, "start": t, "end": stop + 3600},
                         timeout=HTTP_TIMEOUT)
        r.raise_for_status()
        for c in (r.json() or {}).get("result") or []:
            v = _num(c.get("open"))
            if v is not None and c.get("time") is not None:
                out[int(c["time"])] = v
        t = stop + 3600
    return out


def paper_funding(symbol, side, units, since, until):
    """Funding a position of `units` coins would have paid (-) or received (+) on Delta between two
    times: at each funding time, Delta's funding rate x units x the mark price then. Raises when
    Delta's history can't be read."""
    times = funding_times(symbol, since, until)
    if not times or not units:
        return 0.0
    rates = _hourly(f"FUNDING:{symbol}", times[0], times[-1])
    marks = _hourly(f"MARK:{symbol}", times[0], times[-1])
    direction = 1 if side in ("buy", "long") else -1
    total = 0.0
    for t in times:
        if t not in rates or t not in marks:
            raise ValueError(f"Delta has no {symbol} funding rate / mark price at {time.strftime('%Y-%m-%d %H:%M', time.gmtime(t))} UTC")
        total -= direction * abs(float(units)) * marks[t] * rates[t] / 100
    return total


def live_funding(product_id, since, until, broker=None):
    """Funding Delta paid (+) or took (-) on a product between two times: the sum of the 'funding'
    entries of the wallet for it. Raises when Delta can't be read."""
    if broker is None:
        broker = live_broker()
        if broker is None:
            raise RuntimeError("no Delta credentials are saved")
    total = 0.0
    for row in broker.get_wallet_transactions(since, until, transaction_types="funding"):
        if row.get("transaction_type") not in (None, "funding"):
            continue
        meta = row.get("meta_data") if isinstance(row.get("meta_data"), dict) else {}
        pid = row.get("product_id") if row.get("product_id") is not None else meta.get("product_id")
        if pid is not None and str(pid) == str(product_id):
            total += _num(row.get("amount"), 0.0)
    return total


def live_broker():
    import credential_store as cs
    from delta_broker import DeltaBroker
    creds = cs.load_credentials()
    if not creds:
        return None
    return DeltaBroker(creds["api_key"], creds["api_secret"], creds["environment"])


def position_funding(pos, paper, units, until, broker=None):
    """Funding of an open futures position (a positions row) since it was last booked, up to `until`:
    paper from Delta's funding rate, live from Delta's wallet. None if it can't be read (logged:
    it is then booked with the next part)."""
    since = pos.funding_since or pos.opened_at
    if since is None or until <= since:
        return 0.0
    try:
        if paper:
            return paper_funding(pos.symbol, pos.side, units, since, until)
        if not funding_times(pos.symbol, since, until):
            return 0.0
        ids = pos.order_ids if isinstance(pos.order_ids, dict) else {}
        product_id = ids.get("product_id")
        if product_id is None:
            broker = broker or live_broker()
            product_id = broker.get_product(pos.symbol)["id"]
        return live_funding(product_id, since, until, broker=broker)
    except Exception as e:
        app_logger.log_warning("delta_costs", f"{pos.symbol}: funding since {since:%Y-%m-%d %H:%M} UTC not read "
                                              f"from Delta ({e}) - left for the next close", {"symbol": pos.symbol})
        return None
