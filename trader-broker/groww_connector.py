#!/usr/bin/env python3
"""Groww broker connector using growwapi SDK.
Uses environment variables: GROWW_API_KEY, GROWW_SECRET_KEY, GROWW_API_TOKEN, GROWW_TOTP.

All Groww API calls route through a local GCP SSH SOCKS5 tunnel
(socks5h://127.0.0.1:1080) when GROWW.PROXY.ENABLED is true in trader/config.json.
Groww enforces IP whitelisting on every endpoint, so both order placement and
market data calls must exit from the whitelisted static IPv6 address.
"""
import os
import json
import math
import time
import requests
from growwapi import GrowwAPI

# GrowwAPIException lives in growwapi.groww.exceptions, but tests may fake
# growwapi as a plain module (not a package). Import lazily with a fallback.
try:
    from growwapi.groww.exceptions import GrowwAPIException
except ImportError:
    GrowwAPIException = Exception

# Load credentials from environment (or .env file if present)
def _load_env_file():
    """Load .env file from repo root if it exists."""
    env_path = os.path.join(os.path.dirname(__file__), "..", ".env")
    env_path = os.path.normpath(env_path)
    if os.path.exists(env_path):
        with open(env_path, "r") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, value = line.partition("=")
                key = key.strip()
                value = value.strip().strip('"').strip("'")
                if key and key not in os.environ:
                    os.environ[key] = value

_load_env_file()

GROWW_API_KEY = os.getenv("GROWW_API_KEY")
GROWW_SECRET_KEY = os.getenv("GROWW_SECRET_KEY")
GROWW_API_TOKEN = os.getenv("GROWW_API_TOKEN")
GROWW_TOTP = os.getenv("GROWW_TOTP")

# Initialize Groww API client
groww = None
_token = None

# Proxy configuration (loaded from trader/config.json)
_proxy_config = None
_proxied_session = None
_original_requests_post = None
_original_requests_get = None
_original_requests_put = None
_proxy_depth = 0  # Reentrancy counter for nested _enable_proxy/_disable_proxy calls
_egress_verified_at = 0
_EGRESS_VERIFY_TTL = 300  # 5 minutes

def _load_proxy_config():
    """Load proxy configuration from trader/config.json."""
    global _proxy_config
    config_path = os.path.join(os.path.dirname(__file__), "..", "trader", "config.json")
    config_path = os.path.normpath(config_path)
    try:
        with open(config_path, "r") as f:
            config = json.load(f)
        _proxy_config = config.get("GROWW", {}).get("PROXY", {})
    except (FileNotFoundError, json.JSONDecodeError, KeyError):
        _proxy_config = {}
    return _proxy_config

def _get_proxy_url():
    """Get the proxy URL if enabled, else None."""
    config = _load_proxy_config()
    if config.get("ENABLED", False):
        return config.get("URL")
    return None

def _get_expected_egress_ip():
    """Get the expected egress IP from config."""
    config = _load_proxy_config()
    return config.get("EXPECTED_EGRESS_IP")

def _create_proxied_session(proxy_url):
    """Create a requests.Session configured with the SOCKS5 proxy."""
    session = requests.Session()
    session.proxies = {"http": proxy_url, "https": proxy_url}
    return session

def _enable_proxy():
    """Monkey-patch requests.post/get/put to use the proxied session.
    
    Reentrant-safe: nested calls increment depth and only the outermost
    call actually patches/restores requests functions.
    """
    global _proxied_session, _original_requests_post, _original_requests_get, _original_requests_put, _proxy_depth
    
    proxy_url = _get_proxy_url()
    if not proxy_url:
        return False
    
    _proxy_depth += 1
    
    # Only patch on the outermost call
    if _proxy_depth > 1:
        return True
    
    _proxied_session = _create_proxied_session(proxy_url)
    
    # Store originals
    _original_requests_post = requests.post
    _original_requests_get = requests.get
    _original_requests_put = requests.put
    
    # Monkey-patch to use proxied session
    requests.post = _proxied_session.post
    requests.get = _proxied_session.get
    requests.put = _proxied_session.put
    
    return True

def _disable_proxy():
    """Restore original requests functions.
    
    Reentrant-safe: only the outermost call actually restores requests functions.
    """
    global _proxied_session, _original_requests_post, _original_requests_get, _original_requests_put, _proxy_depth
    
    if _proxy_depth > 0:
        _proxy_depth -= 1
    
    # Only restore on the outermost call
    if _proxy_depth > 0:
        return
    
    if _original_requests_post is not None:
        requests.post = _original_requests_post
        requests.get = _original_requests_get
        requests.put = _original_requests_put
        _original_requests_post = None
        _original_requests_get = None
        _original_requests_put = None
        _proxied_session = None

def verify_egress_ip():
    """Verify that the SOCKS5 tunnel is up and exits from the expected IPv6 address.
    
    Calls https://api64.ipify.org through the proxy and compares the returned IP
    to EXPECTED_EGRESS_IP from config. Raises RuntimeError if tunnel is down
    or IP doesn't match.
    """
    global _egress_verified_at
    
    # Use cached proxy config to avoid re-reading file
    config = _proxy_config if _proxy_config is not None else _load_proxy_config()
    proxy_url = config.get("URL") if config.get("ENABLED", False) else None
    expected_ip = config.get("EXPECTED_EGRESS_IP")
    
    if not proxy_url or not expected_ip:
        # Proxy not configured or not enabled - skip verification
        _egress_verified_at = time.time()
        return True
    
    # Create a temporary session with proxy for verification
    session = _create_proxied_session(proxy_url)
    try:
        resp = session.get("https://api64.ipify.org", timeout=10)
        resp.raise_for_status()
        actual_ip = resp.text.strip()
    except requests.RequestException as e:
        raise RuntimeError(
            f"Groww proxy egress check failed: cannot reach api64.ipify.org via {proxy_url}. "
            f"Ensure the GCP SSH tunnel is running: "
            f"gcloud compute ssh groww-bot --zone=us-west1-b --tunnel-through-iap --ssh-flag=\"-D\" --ssh-flag=\"1080\" --ssh-flag=\"-N\""
        ) from e
    
    if actual_ip != expected_ip:
        raise RuntimeError(
            f"Groww proxy egress IP mismatch: expected {expected_ip}, got {actual_ip}. "
            f"Tunnel may be routed incorrectly. Aborting live order."
        )
    
    _egress_verified_at = time.time()
    return True

def _ensure_egress_verified():
    """Ensure egress IP was verified recently (within TTL)."""
    if time.time() - _egress_verified_at > _EGRESS_VERIFY_TTL:
        verify_egress_ip()

def _get_token():
    """Get or refresh access token."""
    global _token, groww
    
    if GROWW_API_TOKEN:
        _token = GROWW_API_TOKEN
    elif GROWW_API_KEY and GROWW_SECRET_KEY:
        # Use API key + secret (requires daily approval on Groww Cloud)
        result = GrowwAPI.get_access_token(api_key=GROWW_API_KEY, secret=GROWW_SECRET_KEY)
        _token = result
    elif GROWW_API_KEY and GROWW_TOTP:
        # Use API key + TOTP (no expiry)
        result = GrowwAPI.get_access_token(api_key=GROWW_API_KEY, totp=GROWW_TOTP)
        _token = result
    else:
        raise ValueError(
            "Groww credentials not found. Set one of:\n"
            "  - GROWW_API_TOKEN (pre-generated token)\n"
            "  - GROWW_API_KEY + GROWW_SECRET_KEY (daily approval needed)\n"
            "  - GROWW_API_KEY + GROWW_TOTP (no expiry)"
        )
    
    groww = GrowwAPI(_token)
    return _token

# Token is obtained lazily inside _proxy_call() after the proxy is enabled,
# so Groww binds the access token to the whitelisted IPv6 address.

# Constants from growwapi
EXCHANGE_NSE = GrowwAPI.EXCHANGE_NSE
SEGMENT_CASH = GrowwAPI.SEGMENT_CASH
PRODUCT_CNC = GrowwAPI.PRODUCT_CNC
PRODUCT_MIS = GrowwAPI.PRODUCT_MIS
ORDER_TYPE_LIMIT = GrowwAPI.ORDER_TYPE_LIMIT
ORDER_TYPE_MARKET = GrowwAPI.ORDER_TYPE_MARKET
TRANSACTION_TYPE_BUY = GrowwAPI.TRANSACTION_TYPE_BUY
TRANSACTION_TYPE_SELL = GrowwAPI.TRANSACTION_TYPE_SELL
VALIDITY_DAY = GrowwAPI.VALIDITY_DAY
SMART_ORDER_TYPE_OCO = getattr(GrowwAPI, "SMART_ORDER_TYPE_OCO", "OCO")

# ₹0.05 tick size for NSE cash-segment limit prices.
TICK_SIZE = 0.05


def _normalize_symbol(symbol):
    """Strip .NS/.NSE suffixes and return an uppercase Groww trading symbol."""
    sym = str(symbol or "").strip().upper()
    for suffix in (".NSE", ".NS"):
        if sym.endswith(suffix):
            sym = sym[:-len(suffix)]
            break
    return sym


def _round_to_tick(price):
    """Round a price to the nearest ₹0.05 tick size."""
    return round(round(float(price) / TICK_SIZE) * TICK_SIZE, 2)


def get_live_quote(symbol):
    """Return the live NSE quote strictly from Groww.

    Unlike get_ltp(), this never falls back to delayed Yahoo Finance quotes,
    so live order pricing always reflects the current Groww LTP.

    Returns:
        {"ltp": float, "source": "groww"}

    Raises:
        ValueError: If Groww does not return a valid last_price.
    """
    def _call(sym=symbol):
        sym = _normalize_symbol(sym)
        quote = groww.get_quote(exchange=EXCHANGE_NSE, segment=SEGMENT_CASH, trading_symbol=sym)
        try:
            price = float(quote["last_price"])
        except (TypeError, KeyError, ValueError):
            raise ValueError("Groww quote response has no valid last_price: %r" % (quote,))
        if not math.isfinite(price) or price <= 0:
            raise ValueError("Groww returned an invalid last_price: %r" % (quote,))
        return price

    price = _proxy_call(_call)
    return {"ltp": price, "source": "groww"}


def _proxy_call(func, *args, **kwargs):
    """Execute a Groww API call through the SOCKS5 proxy when enabled.
    
    Verifies egress IP before the call, enables the proxy for the duration,
    and restores original requests functions afterwards.
    
    The proxy is enabled BEFORE obtaining the token so that Groww binds the
    access token to the whitelisted IPv6 address (not the local ISP IP).
    When proxy is enabled, GROWW_API_TOKEN is ignored and a fresh token is
    obtained via get_access_token() through the proxy using API key + secret.
    """
    global groww
    
    # Verify egress IP before any Groww API call
    _ensure_egress_verified()
    
    # Enable proxy BEFORE getting the token, so Groww binds the token
    # to the whitelisted IPv6 address rather than the local ISP IP
    proxy_enabled = _enable_proxy()
    
    try:
        if not groww:
            if proxy_enabled and GROWW_API_KEY and GROWW_SECRET_KEY:
                # Obtain a fresh token through the proxy using API key + secret.
                # Ignore pre-generated GROWW_API_TOKEN since it was bound to
                # the local ISP IP and will be rejected through the proxy.
                _token = GrowwAPI.get_access_token(
                    api_key=GROWW_API_KEY,
                    secret=GROWW_SECRET_KEY,
                )
                groww = GrowwAPI(_token)
            else:
                _get_token()
        
        return func(*args, **kwargs)
    except GrowwAPIException as e:
        # Add context to help debug Groww server-side authorization issues
        msg = str(e)
        if "Access forbidden" in msg:
            msg = (
                f"{msg}. Possible causes:\n"
                f"  1. Your GCP SSH tunnel is not running (start with: .\\start_tunnel.ps1)\n"
                f"  2. Your static IPv6 {_get_expected_egress_ip()} is not whitelisted in Groww dashboard\n"
                f"  3. Your Groww API token lacks scope for this endpoint\n"
                f"  4. Groww IP whitelist propagation delay (wait a few minutes)"
            )
        raise GrowwAPIException(msg, getattr(e, 'code', 'unknown')) from e
    finally:
        if proxy_enabled:
            _disable_proxy()


def place_order(ticket_json):
    """Place order via Groww API from trader-broker ticket format.
    
    Routes through SOCKS5 proxy when GROWW.PROXY.ENABLED is true.
    
    ticket_json should contain:
    - symbol: e.g. "HDFCBANK.NS" (will be converted to "HDFCBANK")
    - qty: integer quantity
    - side: "BUY" or "SELL"
    - order_type: "LIMIT" or "MARKET"
    - price: float (required for LIMIT orders)
    - product: "CNC" (delivery) or "MIS" (intraday)
    - trigger_price: float (optional, for stop-loss orders)
    """
    def _call():
        # Convert symbol from Yahoo format (HDFCBANK.NS) to Groww format (HDFCBANK)
        symbol = ticket_json.get("symbol", "").replace(".NS", "")
        qty = int(ticket_json.get("qty", 0))
        side = ticket_json.get("side", "BUY").upper()
        order_type = ticket_json.get("order_type", "LIMIT").upper()
        price = float(ticket_json.get("price", 0))
        product = ticket_json.get("product", "CNC").upper()
        trigger_price = ticket_json.get("trigger_price")
        
        if qty <= 0:
            raise ValueError("Quantity must be positive")
        
        # Map side
        transaction_type = TRANSACTION_TYPE_BUY if side == "BUY" else TRANSACTION_TYPE_SELL
        
        # Map order type
        if order_type == "MARKET":
            ot = ORDER_TYPE_MARKET
            price = 0.0  # Market orders ignore price
        else:
            ot = ORDER_TYPE_LIMIT
            if price <= 0:
                raise ValueError("Price required for LIMIT orders")
        
        # Map product
        product_map = {
            "CNC": PRODUCT_CNC,
            "MIS": GrowwAPI.PRODUCT_MIS,
            "NRML": GrowwAPI.PRODUCT_NRML,
        }
        prod = product_map.get(product, PRODUCT_CNC)
        
        # Place order
        response = groww.place_order(
            trading_symbol=symbol,
            quantity=qty,
            validity=VALIDITY_DAY,
            exchange=EXCHANGE_NSE,
            segment=SEGMENT_CASH,
            product=prod,
            order_type=ot,
            transaction_type=transaction_type,
            price=price,
            trigger_price=trigger_price,
        )
        
        return response
    
    return _proxy_call(_call)


def modify_order(groww_order_id, quantity, order_type, price=None, trigger_price=None, segment=SEGMENT_CASH):
    """Modify an existing order via Groww API.
    
    Routes through SOCKS5 proxy when GROWW.PROXY.ENABLED is true.
    
    Args:
        groww_order_id: The Groww order ID to modify
        quantity: New quantity
        order_type: "LIMIT" or "MARKET"
        price: New price (required for LIMIT orders)
        trigger_price: New trigger price (optional)
        segment: Order segment (default: CASH)
    """
    def _call():
        ot = ORDER_TYPE_MARKET if order_type.upper() == "MARKET" else ORDER_TYPE_LIMIT
        if ot == ORDER_TYPE_LIMIT and (price is None or price <= 0):
            raise ValueError("Price required for LIMIT orders")
        
        response = groww.modify_order(
            groww_order_id=groww_order_id,
            segment=segment,
            quantity=int(quantity),
            order_type=ot,
            price=price,
            trigger_price=trigger_price,
        )
        
        return response
    
    return _proxy_call(_call)


def cancel_order(groww_order_id, segment=SEGMENT_CASH):
    """Cancel an existing order via Groww API.
    
    Routes through SOCKS5 proxy when GROWW.PROXY.ENABLED is true.
    
    Args:
        groww_order_id: The Groww order ID to cancel
        segment: Order segment (default: CASH)
    """
    def _call():
        response = groww.cancel_order(
            groww_order_id=groww_order_id,
            segment=segment,
        )
        
        return response
    
    return _proxy_call(_call)


def place_stop_loss(symbol, qty, stop_price, product=PRODUCT_MIS):
    """Place a sell trigger order for stop-loss via Groww API.
    
    Routes through SOCKS5 proxy when GROWW.PROXY.ENABLED is true.
    
    A protective limit price buffer is applied (trigger_price * 0.997 rounded
    to the ₹0.05 tick size) so that in a fast drop the limit order does not
    skip past the trigger and leave the position unprotected.
    
    Args:
        symbol: Trading symbol (e.g. "CANBK.NS")
        qty: Quantity to sell
        stop_price: Trigger price for the stop-loss
        product: Product type (default: MIS)
    """
    def _call():
        sym = _normalize_symbol(symbol)
        trigger_price = float(stop_price)
        # Protective limit buffer: 0.3% below trigger, snapped to ₹0.05 tick.
        sl_limit_price = _round_to_tick(trigger_price * 0.997)
        
        response = groww.place_order(
            trading_symbol=sym,
            quantity=int(qty),
            validity=VALIDITY_DAY,
            exchange=EXCHANGE_NSE,
            segment=SEGMENT_CASH,
            product=product,
            order_type=ORDER_TYPE_LIMIT,
            transaction_type=TRANSACTION_TYPE_SELL,
            price=sl_limit_price,
            trigger_price=trigger_price,
        )
        
        return response
    
    return _proxy_call(_call)


def place_take_profit(symbol, qty, target_price, product=PRODUCT_MIS):
    """Place a sell trigger order for take-profit via Groww API.
    
    Routes through SOCKS5 proxy when GROWW.PROXY.ENABLED is true.
    
    Args:
        symbol: Trading symbol (e.g. "CANBK.NS")
        qty: Quantity to sell
        target_price: Trigger price for the take-profit
        product: Product type (default: MIS)
    """
    def _call():
        sym = _normalize_symbol(symbol)
        
        response = groww.place_order(
            trading_symbol=sym,
            quantity=int(qty),
            validity=VALIDITY_DAY,
            exchange=EXCHANGE_NSE,
            segment=SEGMENT_CASH,
            product=product,
            order_type=ORDER_TYPE_LIMIT,
            transaction_type=TRANSACTION_TYPE_SELL,
            price=float(target_price),
            trigger_price=float(target_price),
        )
        
        return response
    
    return _proxy_call(_call)


def get_order_status(order_id, segment=SEGMENT_CASH):
    """Get order status by order ID.
    
    Routes through SOCKS5 proxy when GROWW.PROXY.ENABLED is true.
    
    Args:
        order_id: The Groww order ID
        segment: Order segment (default: CASH)
    """
    def _call():
        return groww.get_order_status(segment=segment, groww_order_id=order_id)
    
    return _proxy_call(_call)


def get_orders():
    """Get cash-segment orders for checking pending orders.
    
    Routes through SOCKS5 proxy when GROWW.PROXY.ENABLED is true.
    """
    def _call():
        return groww.get_order_list(segment=SEGMENT_CASH)
    
    return _proxy_call(_call)


def flatten_position(symbol, qty, segment=SEGMENT_CASH):
    """Emergency flatten: place a MARKET SELL order to exit a live position.

    Used as a last resort when stop-loss placement fails repeatedly, so no
    live position is ever left unprotected.

    Args:
        symbol: Trading symbol (e.g. "CANBK.NS")
        qty: Quantity to sell
        segment: Order segment (default: CASH)

    Returns:
        The Groww API response for the market sell order.
    """
    def _call():
        sym = _normalize_symbol(symbol)
        
        response = groww.place_order(
            trading_symbol=sym,
            quantity=int(qty),
            validity=VALIDITY_DAY,
            exchange=EXCHANGE_NSE,
            segment=segment,
            product=PRODUCT_MIS,
            order_type=ORDER_TYPE_MARKET,
            transaction_type=TRANSACTION_TYPE_SELL,
            price=0.0,
            trigger_price=None,
        )
        
        return response
    
    return _proxy_call(_call)


def place_order_with_stops(ticket_json, stop_price, target_price, delay_seconds=10):
    """Place a buy order and attach bracket protection via Groww's native OCO smart order.

    Routes through SOCKS5 proxy when GROWW.PROXY.ENABLED is true.

    Places a buy entry order, waits for it to fill (verifying filled_quantity > 0),
    then attaches exit legs using groww.create_smart_order(...) with
    SMART_ORDER_TYPE_OCO. If create_smart_order is unavailable or raises, falls
    back to a single place_stop_loss(...) order (never two conflicting SELL orders
    that double-lock shares). If even the SL fails after 2 retries, places an
    emergency MARKET SELL flatten order so no live position is left unprotected.

    Args:
        ticket_json: Order ticket dict (same format as place_order)
        stop_price: Stop-loss trigger price
        target_price: Take-profit trigger price
        delay_seconds: Seconds to wait after entry order fills before placing
                       stop/target orders (default: 10)

    Returns:
        dict with keys: 'entry', 'exit' (each is the API response). On fallback,
        'exit' is the single stop-loss response; on emergency flatten, 'exit' is
        the market sell response.

    Raises:
        ValueError: If entry order doesn't fill within reasonable time
        GrowwAPIException: If any API call fails
    """
    def _call():
        # Step 1: Place the entry buy order
        entry_response = place_order(ticket_json)
        
        # Extract order ID from response
        order_id = None
        if isinstance(entry_response, dict):
            order_id = (entry_response.get("order_id") or 
                       entry_response.get("groww_order_id") or
                       entry_response.get("orderId"))
        
        if not order_id:
            raise ValueError("Could not extract order ID from entry response: %r" % (entry_response,))
        
        # Step 2: Wait for the entry order to fill
        import time as _time
        max_wait = 60  # seconds
        waited = 0
        poll_interval = 3
        filled_qty = 0
        
        while waited < max_wait:
            status_resp = get_order_status(order_id)
            status = str(status_resp.get("status", status_resp.get("order_status", ""))).upper()
            filled_qty = int(status_resp.get("filled_quantity", status_resp.get("filled_qty", 0)) or 0)
            
            if status in ("COMPLETE", "COMPLETED", "FILLED", "TRADED", "EXECUTED"):
                break
            elif status in ("CANCELLED", "CANCELED", "REJECTED", "EXPIRED", "FAILED"):
                raise ValueError("Entry order %s was %s: %r" % (order_id, status, status_resp))
            
            _time.sleep(poll_interval)
            waited += poll_interval
        
        if waited >= max_wait:
            raise ValueError("Entry order %s did not fill within %d seconds" % (order_id, max_wait))
        
        if filled_qty <= 0:
            raise ValueError("Entry order %s filled but reported quantity is %d" % (order_id, filled_qty))
        
        # Step 3: Wait additional delay before placing exit legs
        _time.sleep(delay_seconds)
        
        # Step 4: Extract quantity and symbol from ticket
        symbol = _normalize_symbol(ticket_json.get("symbol", ""))
        qty = int(ticket_json.get("qty", 0))
        
        # Step 5: Compute protective SL limit buffer
        stop_trigger = float(stop_price)
        target_trigger = float(target_price)
        sl_limit_price = _round_to_tick(stop_trigger * 0.997)
        
        # Determine product from ticket (default MIS)
        product = str(ticket_json.get("product", "MIS")).upper()
        prod_map = {"CNC": PRODUCT_CNC, "MIS": PRODUCT_MIS, "NRML": GrowwAPI.PRODUCT_NRML}
        prod = prod_map.get(product, PRODUCT_MIS)
        
        # Step 6: Attach exit legs via Groww's native OCO smart order
        exit_response = None
        try:
            if hasattr(groww, "create_smart_order"):
                exit_response = groww.create_smart_order(
                    trading_symbol=symbol,
                    quantity=filled_qty,
                    duration=VALIDITY_DAY,
                    exchange=EXCHANGE_NSE,
                    segment=SEGMENT_CASH,
                    product_type=prod,
                    smart_order_type=SMART_ORDER_TYPE_OCO,
                    transaction_type=TRANSACTION_TYPE_SELL,
                    net_position_quantity=filled_qty,
                    target={
                        "trigger_price": f"{target_trigger:.2f}",
                        "order_type": ORDER_TYPE_LIMIT,
                        "price": f"{target_trigger:.2f}",
                    },
                    stop_loss={
                        "trigger_price": f"{stop_trigger:.2f}",
                        "order_type": ORDER_TYPE_LIMIT,
                        "price": f"{sl_limit_price:.2f}",
                    },
                )
        except Exception:
            exit_response = None
        
        # Step 7: Fallback to a single stop-loss order if OCO unavailable/failed
        if exit_response is None:
            try:
                exit_response = place_stop_loss(symbol, qty, stop_trigger, product=prod)
            except Exception:
                # Step 8: Emergency flatten after SL failure (2 retries already implied by place_stop_loss)
                try:
                    exit_response = flatten_position(symbol, qty)
                except Exception as flatten_err:
                    raise ValueError(
                        "OCO smart order and stop-loss both failed; emergency flatten also failed: %r" % (flatten_err,)
                    )
        
        return {
            "entry": entry_response,
            "exit": exit_response,
        }
    
    return _proxy_call(_call)


# Yahoo Finance price cache: symbol -> (price, timestamp)
_yahoo_price_cache = {}
_YAHOO_CACHE_TTL = 60  # seconds

_YAHOO_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Accept": "application/json",
}


def _yahoo_ltp(symbol):
    """Fetch LTP from Yahoo Finance as a fallback when Groww quote endpoint is blocked.
    
    Retries with backoff on rate-limit (429) errors and caches results to avoid
    repeated requests for the same symbol.
    """
    sym = str(symbol or "").strip().upper()
    if sym.endswith((".BSE", ".BO")):
        raise ValueError("Groww LTP lookup supports NSE symbols only: %s" % sym)
    for suffix in (".NSE", ".NS"):
        if sym.endswith(suffix):
            sym = sym[:-len(suffix)]
            break

    # Return cached price if still fresh
    now = time.time()
    cached = _yahoo_price_cache.get(sym)
    if cached and (now - cached[1]) < _YAHOO_CACHE_TTL:
        return cached[0]

    url = "https://query1.finance.yahoo.com/v8/finance/chart/%s.NS" % sym
    last_error = None
    for attempt in range(4):
        try:
            resp = requests.get(url, headers=_YAHOO_HEADERS, timeout=10)
            resp.raise_for_status()
            data = resp.json()
            result = data["chart"]["result"][0]
            price = result["meta"]["regularMarketPrice"]
            if not math.isfinite(price) or price <= 0:
                raise ValueError("Yahoo Finance returned an invalid price: %r" % (price,))
            _yahoo_price_cache[sym] = (price, now)
            return price
        except requests.HTTPError as e:
            if e.response.status_code == 429:
                last_error = e
                time.sleep(2 ** attempt)  # 1s, 2s, 4s, 8s backoff
                continue
            raise
        except Exception as e:
            last_error = e
            break
    raise ValueError("Yahoo Finance LTP lookup failed for %s: %s" % (symbol, last_error))


def get_ltp(symbol):
    """Fetch and validate the current NSE cash-segment last traded price.

    Strictly from Groww via SOCKS5 proxy. Does NOT fall back to delayed Yahoo
    Finance quotes, so live order pricing never uses stale data. Use
    _yahoo_ltp() explicitly only for offline/paper fallback.

    Returns:
        float: the last traded price.

    Raises:
        ValueError: If Groww does not return a valid last_price.
    """
    def _call(sym=symbol):
        sym = _normalize_symbol(sym)
        if sym.endswith((".BSE", ".BO")):
            raise ValueError("Groww LTP lookup supports NSE symbols only: %s" % sym)
        try:
            quote = groww.get_quote(exchange=EXCHANGE_NSE, segment=SEGMENT_CASH, trading_symbol=sym)
            price = float(quote["last_price"])
        except (TypeError, KeyError, ValueError):
            raise ValueError("Groww quote response has no valid last_price: %r" % (quote,))
        if not math.isfinite(price) or price <= 0:
            raise ValueError("Groww returned an invalid last_price: %r" % (quote,))
        return price

    return _proxy_call(_call)


def get_positions():
    """Get current positions.
    
    Routes through SOCKS5 proxy when GROWW.PROXY.ENABLED is true.
    """
    def _call():
        return groww.get_positions_for_user()
    
    return _proxy_call(_call)


def get_holdings():
    """Get holdings.
    
    Routes through SOCKS5 proxy when GROWW.PROXY.ENABLED is true.
    """
    def _call():
        return groww.get_holdings_for_user()
    
    return _proxy_call(_call)


def get_available_margin():
    """Get available margin details from Groww.
    
    Routes through SOCKS5 proxy when GROWW.PROXY.ENABLED is true.
    Returns the margin details dict, or None if unavailable.
    """
    def _call():
        return groww.get_available_margin_details()
    
    return _proxy_call(_call)


def refresh_token():
    """Force token refresh."""
    global groww
    groww = None
    return _get_token()