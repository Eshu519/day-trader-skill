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
    """Monkey-patch requests.post/get/put to use the proxied session."""
    global _proxied_session, _original_requests_post, _original_requests_get, _original_requests_put
    
    proxy_url = _get_proxy_url()
    if not proxy_url:
        return False
    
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
    """Restore original requests functions."""
    global _proxied_session, _original_requests_post, _original_requests_get, _original_requests_put
    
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

# Initialize on import
try:
    _get_token()
except Exception as e:
    print(f"Warning: Groww client not initialized: {e}")

# Constants from growwapi
EXCHANGE_NSE = GrowwAPI.EXCHANGE_NSE
SEGMENT_CASH = GrowwAPI.SEGMENT_CASH
PRODUCT_CNC = GrowwAPI.PRODUCT_CNC
ORDER_TYPE_LIMIT = GrowwAPI.ORDER_TYPE_LIMIT
ORDER_TYPE_MARKET = GrowwAPI.ORDER_TYPE_MARKET
TRANSACTION_TYPE_BUY = GrowwAPI.TRANSACTION_TYPE_BUY
TRANSACTION_TYPE_SELL = GrowwAPI.TRANSACTION_TYPE_SELL
VALIDITY_DAY = GrowwAPI.VALIDITY_DAY

def _proxy_call(func, *args, **kwargs):
    """Execute a Groww API call through the SOCKS5 proxy when enabled.
    
    Verifies egress IP before the call, enables the proxy for the duration,
    and restores original requests functions afterwards.
    """
    global groww
    if not groww:
        _get_token()
    
    # Verify egress IP before any Groww API call
    _ensure_egress_verified()
    
    # Enable proxy for this call
    proxy_enabled = _enable_proxy()
    
    try:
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


def get_order_status(order_id):
    """Get order status by order ID.
    
    Routes through SOCKS5 proxy when GROWW.PROXY.ENABLED is true.
    """
    def _call():
        return groww.get_order_status(order_id)
    
    return _proxy_call(_call)


def get_orders():
    """Get cash-segment orders for checking pending orders.
    
    Routes through SOCKS5 proxy when GROWW.PROXY.ENABLED is true.
    """
    def _call():
        return groww.get_order_list(segment=SEGMENT_CASH)
    
    return _proxy_call(_call)


def get_ltp(symbol):
    """Fetch and validate the current NSE cash-segment last traded price.
    
    Routes through SOCKS5 proxy when GROWW.PROXY.ENABLED is true.
    Groww enforces IP whitelisting on all endpoints, so market data calls
    must also exit from the whitelisted static IPv6 address.
    """
    def _call(sym=symbol):
        sym = str(sym or "").strip().upper()
        if sym.endswith((".BSE", ".BO")):
            raise ValueError("Groww LTP lookup supports NSE symbols only: %s" % sym)
        for suffix in (".NSE", ".NS"):
            if sym.endswith(suffix):
                sym = sym[:-len(suffix)]
                break
        quote = groww.get_quote(exchange=EXCHANGE_NSE, segment=SEGMENT_CASH, trading_symbol=sym)
        try:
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


def refresh_token():
    """Force token refresh."""
    global groww
    groww = None
    return _get_token()