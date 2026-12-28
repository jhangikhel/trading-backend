"""
Delta Exchange India - Authenticated REST Client
===================================================
Minimal, dependency-light wrapper implementing Delta Exchange's documented
HMAC-SHA256 request signing (method + timestamp + path + query_string +
body, signed with the API secret) for the endpoints this project needs:
  - GET  /v2/wallet/balances      - account balances
  - GET  /v2/positions            - open positions
  - GET  /v2/orders                - open orders
  - POST /v2/orders                - place a new order
  - DELETE /v2/orders              - cancel an order
  - GET  /v2/products/{symbol}      - product lookup (product_id, specs)

Two environments are supported, matching Delta's own documentation exactly:
  - production : https://api.india.delta.exchange      (REAL MONEY)
  - testnet    : https://cdn-ind.testnet.deltaex.org    (paper funds)

This client performs NO risk management or decision-making itself - it is a
thin, faithful transport layer. All position sizing, stop-loss enforcement,
and trade-safety logic lives in risk_manager.py / trading_scheduler.py,
which are the only callers that should ever invoke place_bracket_entry().
"""
import hashlib
import hmac
import time
import uuid
import json
import requests
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_EVEN

BASE_URLS = {
    "production": "https://api.india.delta.exchange",
    "testnet": "https://cdn-ind.testnet.deltaex.org",
}


_TICKS = {}   # {(environment, product id): price step}, learned from Delta's product data

SAFE_RESPONSE_HEADERS = {"content-type", "date", "retry-after", "cf-ray", "x-request-id"}

# Delta Exchange error codes -> what they mean and what to do.
ERROR_HELP = {
    "invalid_api_key": "The API key isn't recognised by this Delta environment. Testnet and Production keys are "
                       "different - check the key is saved for the active environment.",
    "unauthorizedapikey": "The API key lacks permission for this call (enable Trading on the key in Delta).",
    "ip_not_whitelisted_for_api_key": "The server's IP isn't whitelisted on this API key - add it in Delta's API "
                                      "key settings.",
    "signature_expired": "The request signature expired - the server clock may be off, or the request was slow.",
    "expired_signature": "The request signature expired - the server clock may be off, or the request was slow.",
    "signature_mismatch": "Delta rejected the signature - usually a wrong API secret for this key.",
    "insufficient_margin": "Not enough available margin in the wallet for this order size.",
    "order_size_exceeded": "The order size is above Delta's limit for this contract.",
    "immediate_execution_post_only": "A post-only order would have filled immediately, so Delta rejected it.",
    "out_of_bankruptcy": "The stop/limit price is beyond the position's bankruptcy price.",
    "no_position_for_reduce_only": "Reduce-only order, but there is no open position to reduce.",
    "position_size_limit_exceeded": "This order would take the position above the allowed size.",
    "open_order_limit_exceeded": "Too many open orders on this contract.",
    "invalid_contract": "The product/contract doesn't exist or isn't tradable (expired option?).",
    "market_disrupted_cancel_only_mode": "The market is in cancel-only mode - new orders aren't accepted right now.",
    "ratelimitexceeded": "Too many requests - Delta's rate limit was hit; retry after the Retry-After delay.",
}


def explain_error(code, status_code, error):
    if code and code.lower() in ERROR_HELP:
        return ERROR_HELP[code.lower()]
    if status_code is None:
        return "No response from Delta (timeout, DNS or connection failure) - the order may or may not have reached it."
    if status_code == 401:
        return "Authentication failed - wrong key/secret for this environment, or the key was revoked."
    if status_code == 403:
        return "Forbidden - the key lacks this permission, or the IP isn't whitelisted."
    if status_code == 429:
        return "Rate limited by Delta - too many requests."
    if status_code >= 500:
        return "Delta's server had an error - usually temporary; retry later."
    if status_code == 400:
        return "Delta rejected the request as invalid - see the error code and the request body."
    return None


STOP_RETRY_WAIT = 0.5   # seconds after a failed stop-loss, before Delta is asked whether it has it


class DeltaBrokerError(Exception):
    pass


class DeltaBroker:
    def __init__(self, api_key, api_secret, environment="testnet"):
        if environment not in BASE_URLS:
            raise ValueError(f"environment must be one of {list(BASE_URLS)}")
        self.api_key = api_key
        self.api_secret = api_secret
        self.environment = environment
        self.base_url = BASE_URLS[environment]

    def _sign(self, method, path, query_string, body):
        timestamp = str(int(time.time()))
        message = method + timestamp + path + query_string + body
        signature = hmac.new(
            self.api_secret.encode("utf-8"), message.encode("utf-8"), hashlib.sha256
        ).hexdigest()
        headers = {
            "api-key": self.api_key,
            "timestamp": timestamp,
            "signature": signature,
            "User-Agent": "price-action-trading-scheduler",
            "Content-Type": "application/json",
        }
        return headers

    def _request(self, method, path, params=None, json_body=None, full=False):
        """data["result"] of a signed call (full=True: the whole reply, e.g. for its paging meta)."""
        query_string = ""
        if params:
            # Delta signs the query string EXACTLY as sent, so build it
            # manually and reuse the identical string for both signing and
            # the actual request (requests' own param encoding could differ
            # subtly, e.g. ordering, and break the signature).
            parts = "&".join(f"{k}={v}" for k, v in params.items())
            query_string = f"?{parts}"
        body = json.dumps(json_body) if json_body is not None else ""
        headers = self._sign(method, path, query_string, body)
        url = f"{self.base_url}{path}{query_string}"

        started = time.perf_counter()
        try:
            resp = requests.request(method, url, data=body if json_body is not None else None,
                                     headers=headers, timeout=(5, 30))
        except requests.RequestException as e:
            # Timeout / DNS / connection refused - there is no status code.
            self._log_failure(method, path, query_string, None, f"{type(e).__name__}: {e}", started, body)
            raise DeltaBrokerError(f"Delta API request failed on {method} {path}: {e}") from e
        try:
            data = resp.json()
        except ValueError:
            self._log_failure(method, path, query_string, resp.status_code,
                              f"Non-JSON response: {resp.text[:300]}", started, body, resp)
            raise DeltaBrokerError(f"Non-JSON response ({resp.status_code}): {resp.text[:300]}")
        if not data.get("success"):
            self._log_failure(method, path, query_string, resp.status_code, data.get("error"), started, body, resp)
            raise DeltaBrokerError(f"Delta API error on {method} {path} (HTTP {resp.status_code}): {data.get('error')}")
        return data if full else data["result"]

    def _log_failure(self, method, path, query_string, status_code, error, started, body="", resp=None):
        """Records a failed Delta Exchange call in the app log (source
        "delta_api") with the request (method, URL, query, JSON body - order
        details such as symbol/side/size/price) and Delta's full response
        (status, headers, body), plus a plain-English explanation of the
        error code. The api-key / signature headers are never logged."""
        try:
            import app_logger  # local import: keeps this module usable standalone
            code = error.get("code") if isinstance(error, dict) else None
            try:
                req_body = json.loads(body) if body else None
            except ValueError:
                req_body = body
            response = None
            if resp is not None:
                try:
                    resp_body = resp.json()
                except ValueError:
                    resp_body = resp.text[:4000]
                response = {
                    "status_code": resp.status_code, "reason": resp.reason,
                    "headers": {k: v for k, v in resp.headers.items()
                                if k.lower() in SAFE_RESPONSE_HEADERS or k.lower().startswith(("x-ratelimit", "x-rate-limit"))},
                    "body": resp_body,
                }
            app_logger.log_error(
                "delta_api",
                f"Delta {method} {path} -> {status_code or 'no response'}: {code or error}",
                {
                    "method": method,
                    "path": path,
                    "query": query_string.lstrip("?") or None,
                    "status_code": status_code,
                    "error": error,
                    "error_code": code,
                    "explanation": explain_error(code, status_code, error),
                    "environment": self.environment,
                    "duration_ms": round((time.perf_counter() - started) * 1000, 1),
                    "request": {"method": method, "url": f"{self.base_url}{path}{query_string}",
                                "body": req_body},
                    "response": response,
                },
            )
        except Exception:
            pass  # logging must never break a trading call

    # ---- Read-only endpoints ----
    def get_balances(self):
        return self._request("GET", "/v2/wallet/balances")

    def get_positions(self):
        return self._request("GET", "/v2/positions/margined")

    def get_open_orders(self, product_id=None):
        params = {"state": "open"}
        if product_id:
            params["product_id"] = product_id
        return self._request("GET", "/v2/orders", params=params)

    def get_order(self, order_id):
        """One order by id (state: open / pending / closed / cancelled)."""
        return self._request("GET", f"/v2/orders/{order_id}")

    def get_product(self, symbol):
        p = self._request("GET", f"/v2/products/{symbol}")
        if isinstance(p, dict):
            self._learn_tick(p)
        return p

    # ---- Price steps ----
    def _learn_tick(self, product):
        """Remembers a product's price step (tick_size); it doesn't change."""
        try:
            tick = Decimal(str(product["tick_size"]))
            if tick.is_finite() and tick > 0:
                _TICKS[(self.environment, int(product["id"]))] = tick
        except (KeyError, TypeError, ValueError, ArithmeticError):
            pass

    def _need_tick(self, product_id):
        """Reads the perpetuals' price steps (one public call) if this product's isn't known yet, e.g. a stop moved
        after a restart. Never raises: an unknown step leaves the price as given."""
        if (self.environment, product_id) in _TICKS:
            return
        try:
            r = requests.get(f"{self.base_url}/v2/products",
                             params={"contract_types": "perpetual_futures", "page_size": 500}, timeout=(3, 5))
            for p in r.json().get("result") or []:
                self._learn_tick(p)
        except Exception:
            pass

    def _on_tick(self, product_id, price, rounding=ROUND_HALF_EVEN):
        """`price` as Delta's order text, on the product's price step (as given if the step isn't known)."""
        tick = _TICKS.get((self.environment, product_id))
        if tick is None:
            return str(price)
        return format((Decimal(str(price)) / tick).to_integral_value(rounding=rounding) * tick, "f")

    def get_wallet_transactions(self, start, end, transaction_types=None, max_pages=20):
        """Wallet entries between two datetimes (GET /v2/wallet/transactions, newest first, every
        page): amount + credited / - debited, transaction_type (funding, commission, ...),
        product_id, created_at. Raises DeltaBrokerError if a page can't be read."""
        params = {"start_time": int(start.timestamp() * 1_000_000), "end_time": int(end.timestamp() * 1_000_000),
                  "page_size": 100}
        if transaction_types:
            params["transaction_types"] = transaction_types
        rows, after = [], None
        for _ in range(max_pages):
            page = dict(params, after=after) if after else params
            data = self._request("GET", "/v2/wallet/transactions", params=page, full=True)
            rows += data.get("result") or []
            after = (data.get("meta") or {}).get("after")
            if not after:
                return rows
        raise DeltaBrokerError(f"Too many wallet entries between {start} and {end} (more than {max_pages} pages)")

    def test_connection(self):
        """Lightweight authenticated call used purely to validate that the
        configured API key/secret/environment actually work, before the
        scheduler is ever allowed to run in live mode. Returns a small
        summary dict on success; raises DeltaBrokerError on failure."""
        balances = self.get_balances()
        return {
            "connected": True,
            "environment": self.environment,
            "asset_count": len(balances) if isinstance(balances, list) else None,
        }

    # ---- Trading endpoints ----
    def place_order(self, product_id, size, side, order_type="market_order",
                     limit_price=None, reduce_only=False, time_in_force="gtc"):
        body = {
            "product_id": product_id,
            "size": size,
            "side": side,
            "order_type": order_type,
            "reduce_only": reduce_only,
        }
        if order_type == "limit_order":
            if limit_price is None:
                raise ValueError("limit_price is required for limit_order")
            body["limit_price"] = self._on_tick(product_id, limit_price)
            body["time_in_force"] = time_in_force
        return self._request("POST", "/v2/orders", json_body=body)

    def set_leverage(self, product_id, leverage):
        """Sets the order leverage for a product (Delta: POST
        /v2/products/{id}/orders/leverage). Applies to new orders."""
        lev = int(leverage) if float(leverage).is_integer() else float(leverage)
        return self._request("POST", f"/v2/products/{product_id}/orders/leverage", json_body={"leverage": str(lev)})

    def place_stop_order(self, product_id, size, side, stop_price, order_type="market_order",
                          limit_price=None, reduce_only=True, stop_order_type="stop_loss_order",
                          stop_trigger_method="mark_price", client_order_id=None):
        """Places a stop order (the mandatory stop-loss attached to every live
        entry, and the option-leg SL / target orders - reduce_only defaults to
        True so it can never accidentally open/flip a position).
        stop_order_type: "stop_loss_order" / "take_profit_order". Always sent: in Delta's API an order without
        it is not a stop order, so a market "stop" would close the position at once.
        stop_trigger_method: "mark_price" (what the app watches) / "last_traded_price" / "spot_price".
        client_order_id: our own id for the order (max 32 characters, unique among the open orders).
        The stop price goes on Delta's price step, away from the market (at most one step)."""
        body = {
            "product_id": product_id,
            "size": size,
            "side": side,
            "order_type": order_type,
            "stop_order_type": stop_order_type,
            "stop_price": self._on_tick(product_id, stop_price, self._stop_rounding(side, stop_order_type)),
            "stop_trigger_method": stop_trigger_method,
            "reduce_only": reduce_only,
        }
        if client_order_id:
            body["client_order_id"] = client_order_id
        if order_type == "limit_order":
            if limit_price is None:
                raise ValueError("limit_price is required for a stop-limit order")
            body["limit_price"] = self._on_tick(product_id, limit_price)
        return self._request("POST", "/v2/orders", json_body=body)

    @staticmethod
    def _stop_rounding(side, stop_order_type):
        """Away from the market: a sell stop-loss is below it and a buy one above it; a target the other way."""
        below = (side == "sell") == (stop_order_type != "take_profit_order")
        return ROUND_FLOOR if below else ROUND_CEILING

    def _accepted_order(self, client_order_id):
        """The order Delta holds under our id, or None: not there, cancelled, or it couldn't be read. A closed stop
        counts as accepted: it has already triggered."""
        try:
            order = self._request("GET", f"/v2/orders/client_order_id/{client_order_id}")
        except DeltaBrokerError:
            return None
        return order if isinstance(order, dict) and order.get("state") in ("open", "pending", "closed") else None

    def _stop_after_entry(self, product_id, size, side, stop_price):
        """The stop-loss right after an entry. An error doesn't always mean Delta has no stop (a timeout can hit after
        it was accepted), so on an error Delta is asked first and the stop is sent once more only if it isn't there.
        Both tries carry the same id: Delta refuses a second open order with it, so there are never two stops.
        Raises the last error if there is still no stop."""
        oid = f"sl-{uuid.uuid4().hex[:24]}"
        for attempt in (1, 2):
            try:
                return self.place_stop_order(product_id=product_id, size=size, side=side, stop_price=stop_price,
                                             order_type="market_order", reduce_only=True, client_order_id=oid)
            except Exception as e:
                error = e
            time.sleep(STOP_RETRY_WAIT)
            order = self._accepted_order(oid)
            if order is not None:
                return order
        raise error

    def cancel_order(self, product_id, order_id):
        body = {"product_id": product_id, "id": order_id}
        return self._request("DELETE", "/v2/orders", json_body=body)

    def place_bracket_entry(self, product_id, size, side, entry_type, stop_loss_price,
                             take_profit_price, limit_price=None):
        """Places the entry order, then the two REQUIRED child orders (stop-
        loss and take-profit), both reduce_only so they can only close the
        position, never open/flip it. Returns a dict with all 3 order
        responses. If the stop-loss can't be placed (_stop_after_entry: one retry), the entry is
        immediately closed out (best-effort) rather than left unprotected -
        a position without a stop-loss is never an acceptable end state
        for this system.
        """
        opposite_side = "sell" if side == "buy" else "buy"

        self._need_tick(product_id)
        entry_resp = self.place_order(
            product_id=product_id, size=size, side=side,
            order_type=entry_type, limit_price=limit_price,
        )

        try:
            sl_resp = self._stop_after_entry(product_id, size, opposite_side, stop_loss_price)
        except Exception as e:
            # Safety-critical: never leave a live position without its stop-loss.
            # Best-effort emergency close, then re-raise so the caller marks
            # this cycle as FAILED and alerts rather than silently continuing.
            try:
                self.place_order(product_id=product_id, size=size, side=opposite_side,
                                  order_type="market_order", reduce_only=True)
            except Exception:
                pass
            raise DeltaBrokerError(
                f"Stop-loss placement FAILED twice after entry filled - emergency close attempted. "
                f"Original error: {e}"
            ) from e

        try:
            tp_resp = self.place_order(
                product_id=product_id, size=size, side=opposite_side,
                order_type="limit_order", limit_price=take_profit_price, reduce_only=True,
            )
        except Exception as e:
            # Take-profit is a convenience, not a safety requirement (the
            # position is already protected by the stop-loss placed above),
            # so we log but do not unwind the position for this failure.
            tp_resp = {"error": str(e)}

        return {"entry": entry_resp, "stop_loss": sl_resp, "take_profit": tp_resp}

    # ---- Three-target exits (trade_rules.py) ----
    def place_multi_target_entry(self, product_id, size, side, entry_type, stop_loss_price, targets,
                                 limit_price=None):
        """Entry + a full-size reduce-only stop-loss + one reduce-only limit
        take-profit per target. `targets` = [(price, contracts), ...] (parts
        with 0 contracts are skipped). Same safety rule as
        place_bracket_entry: if the stop-loss can't be placed, also not on a
        second try, the position is closed immediately. Returns {"entry", "stop_loss", "targets":
        [{"price", "size", "order"}], "multi_target": True}."""
        opposite = "sell" if side == "buy" else "buy"
        self._need_tick(product_id)   # before the entry, so the stop follows it without a wait
        entry_resp = self.place_order(product_id=product_id, size=size, side=side,
                                      order_type=entry_type, limit_price=limit_price)
        try:
            sl_resp = self._stop_after_entry(product_id, size, opposite, stop_loss_price)
        except Exception as e:
            try:
                self.place_order(product_id=product_id, size=size, side=opposite,
                                 order_type="market_order", reduce_only=True)
            except Exception:
                pass
            raise DeltaBrokerError(f"Stop-loss placement FAILED twice after entry filled - emergency close attempted. "
                                   f"Original error: {e}") from e
        target_orders = []
        for price, lots in targets:
            if not lots:
                target_orders.append({"price": price, "size": 0, "order": None})
                continue
            try:
                resp = self.place_order(product_id=product_id, size=lots, side=opposite,
                                        order_type="limit_order", limit_price=price, reduce_only=True)
            except Exception as e:
                # The stop protects the position; a missing take-profit is
                # reported, not unwound (same as place_bracket_entry).
                resp = {"error": str(e)}
            target_orders.append({"price": price, "size": lots, "order": resp})
        return {"entry": entry_resp, "stop_loss": sl_resp, "targets": target_orders, "multi_target": True}

    def replace_stop(self, product_id, old_order_id, size, side_of_position, stop_price):
        """Moves the protective stop: cancels the old stop order and places a
        new reduce-only one for `size`. If the new stop can't be placed after
        one retry, the remaining position is closed at market - a live
        position is never left without a stop. Returns the new order (or
        raises DeltaBrokerError after the emergency close)."""
        opposite = "sell" if side_of_position == "buy" else "buy"
        self._need_tick(product_id)
        if old_order_id:
            try:
                self.cancel_order(product_id, old_order_id)
            except DeltaBrokerError:
                pass  # already filled/cancelled - the new stop below still applies
        last_error = None
        for _ in range(2):
            try:
                return self.place_stop_order(product_id=product_id, size=size, side=opposite,
                                             stop_price=stop_price, order_type="market_order", reduce_only=True)
            except Exception as e:
                last_error = e
        close_order = None
        try:
            close_order = self.place_order(product_id=product_id, size=size, side=opposite,
                                           order_type="market_order", reduce_only=True)
        except Exception:
            pass
        err = DeltaBrokerError(f"Could not move the stop-loss to {stop_price} - remaining position closed at "
                               f"market. Error: {last_error}")
        err.close_order = close_order   # the emergency close (None if it failed too): its fill and commission
        raise err
