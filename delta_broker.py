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
import json
import requests

BASE_URLS = {
    "production": "https://api.india.delta.exchange",
    "testnet": "https://cdn-ind.testnet.deltaex.org",
}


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

    def _request(self, method, path, params=None, json_body=None):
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
            self._log_failure(method, path, query_string, None, f"{type(e).__name__}: {e}", started)
            raise DeltaBrokerError(f"Delta API request failed on {method} {path}: {e}") from e
        try:
            data = resp.json()
        except ValueError:
            self._log_failure(method, path, query_string, resp.status_code,
                              f"Non-JSON response: {resp.text[:300]}", started)
            raise DeltaBrokerError(f"Non-JSON response ({resp.status_code}): {resp.text[:300]}")
        if not data.get("success"):
            self._log_failure(method, path, query_string, resp.status_code, data.get("error"), started)
            raise DeltaBrokerError(f"Delta API error on {method} {path} (HTTP {resp.status_code}): {data.get('error')}")
        return data["result"]

    def _log_failure(self, method, path, query_string, status_code, error, started):
        """Records a failed Delta Exchange call in the app log (source
        "delta_api"). Never includes the API key, signature or request body,
        which may carry order details."""
        try:
            import app_logger  # local import: keeps this module usable standalone
            app_logger.log_error(
                "delta_api",
                f"Delta {method} {path} -> {status_code or 'no response'}: {error}",
                {
                    "method": method,
                    "path": path,
                    "query": query_string.lstrip("?") or None,
                    "status_code": status_code,
                    "error": error,
                    "environment": self.environment,
                    "duration_ms": round((time.perf_counter() - started) * 1000, 1),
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
        return self._request("GET", f"/v2/products/{symbol}")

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
            body["limit_price"] = str(limit_price)
            body["time_in_force"] = time_in_force
        return self._request("POST", "/v2/orders", json_body=body)

    def place_stop_order(self, product_id, size, side, stop_price, order_type="market_order",
                          limit_price=None, reduce_only=True):
        """Places a stop order (used here exclusively as the mandatory
        stop-loss attached to every live entry - reduce_only defaults to
        True so it can never accidentally open/flip a position)."""
        body = {
            "product_id": product_id,
            "size": size,
            "side": side,
            "order_type": order_type,
            "stop_price": str(stop_price),
            "reduce_only": reduce_only,
        }
        if order_type == "limit_order":
            if limit_price is None:
                raise ValueError("limit_price is required for a stop-limit order")
            body["limit_price"] = str(limit_price)
        return self._request("POST", "/v2/orders", json_body=body)

    def cancel_order(self, product_id, order_id):
        body = {"product_id": product_id, "id": order_id}
        return self._request("DELETE", "/v2/orders", json_body=body)

    def place_bracket_entry(self, product_id, size, side, entry_type, stop_loss_price,
                             take_profit_price, limit_price=None):
        """Places the entry order, then the two REQUIRED child orders (stop-
        loss and take-profit), both reduce_only so they can only close the
        position, never open/flip it. Returns a dict with all 3 order
        responses. If the stop-loss placement fails, the entry is
        immediately closed out (best-effort) rather than left unprotected -
        a position without a stop-loss is never an acceptable end state
        for this system.
        """
        opposite_side = "sell" if side == "buy" else "buy"

        entry_resp = self.place_order(
            product_id=product_id, size=size, side=side,
            order_type=entry_type, limit_price=limit_price,
        )

        try:
            sl_resp = self.place_stop_order(
                product_id=product_id, size=size, side=opposite_side,
                stop_price=stop_loss_price, order_type="market_order", reduce_only=True,
            )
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
                f"Stop-loss placement FAILED after entry filled - emergency close attempted. "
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
        place_bracket_entry: if the stop-loss can't be placed the position is
        closed immediately. Returns {"entry", "stop_loss", "targets":
        [{"price", "size", "order"}], "multi_target": True}."""
        opposite = "sell" if side == "buy" else "buy"
        entry_resp = self.place_order(product_id=product_id, size=size, side=side,
                                      order_type=entry_type, limit_price=limit_price)
        try:
            sl_resp = self.place_stop_order(product_id=product_id, size=size, side=opposite,
                                            stop_price=stop_loss_price, order_type="market_order", reduce_only=True)
        except Exception as e:
            try:
                self.place_order(product_id=product_id, size=size, side=opposite,
                                 order_type="market_order", reduce_only=True)
            except Exception:
                pass
            raise DeltaBrokerError(f"Stop-loss placement FAILED after entry filled - emergency close attempted. "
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
        try:
            self.place_order(product_id=product_id, size=size, side=opposite,
                             order_type="market_order", reduce_only=True)
        except Exception:
            pass
        raise DeltaBrokerError(f"Could not move the stop-loss to {stop_price} - remaining position closed at "
                               f"market. Error: {last_error}")
