#!/usr/bin/env python3
"""Auto-signal loop: trader-scanner -> trader-news -> trader-exit -> trader-budget -> trader-risk -> broker.
Runs every 10 min until interrupted. Places orders via the broker in trader/config.json
("megabull" paper by default, or "groww") after risk checks. Daily scanner closes select
signals; the broker's current LTP is used for the plan entry and sizing."""
import datetime, time, subprocess, sys, os, json
import math
sys.path.insert(0, os.path.dirname(__file__))

INTERVAL = 600  # 10 min
SKILL_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PYTHON = sys.executable

# IST market-hours / entry-window gate constants (Asia/Kolkata)
MARKET_OPEN = "09:15"
MARKET_CLOSE = "15:30"
ENTRY_START = "09:35"
ENTRY_END = "14:30"
SQUARE_OFF = "15:10"
TRADED_TODAY_PATH = os.path.join("trader", "state", "traded_today.json")

# Load NSE holidays from trader-alerts for strict session gating.
try:
    sys.path.insert(0, os.path.join(SKILL_DIR, "trader-alerts"))
    from alerts import NSE_HOLIDAYS  # noqa: E402
except Exception:
    NSE_HOLIDAYS = {}

# Nifty 50 intraday regime gate.
try:
    sys.path.insert(0, os.path.join(SKILL_DIR, "trader"))
    from regime import regime as nifty_regime, passes_relative_strength, fetch_nifty_bars  # noqa: E402
except Exception:
    nifty_regime = None
    passes_relative_strength = None
    fetch_nifty_bars = None

# Anti-chase price-drift guard (vs scanner daily close signal price).
# Read from trader/config.json with these defaults; tunable for market conditions.
PRICE_DRIFT_MAX_UP = 1.50   # skip if LTP is more than +1.5% above signal_price
PRICE_DRIFT_MAX_DOWN = -0.75  # skip if LTP is more than -0.75% below signal_price


def _price_drift_max_up():
    try:
        with open("trader/config.json", "r") as f:
            return float(json.load(f).get("price_drift_max_up", PRICE_DRIFT_MAX_UP))
    except Exception:
        return PRICE_DRIFT_MAX_UP


def _price_drift_max_down():
    try:
        with open("trader/config.json", "r") as f:
            return float(json.load(f).get("price_drift_max_down", PRICE_DRIFT_MAX_DOWN))
    except Exception:
        return PRICE_DRIFT_MAX_DOWN

# Relative strength: stock must beat Nifty 50 intraday % change by this much.
RELATIVE_STRENGTH_PCT = 0.30

# High-risk news tags that block new entries.
NEWS_BLOCK_TAGS = {"earnings", "halt", "legal", "risk"}


def current_ist_datetime():
    """Current wall-clock datetime in Asia/Kolkata (IST), naive."""
    try:
        from zoneinfo import ZoneInfo
        return datetime.datetime.now(ZoneInfo("Asia/Kolkata")).replace(tzinfo=None)
    except ImportError:
        # Fallback: fixed UTC+5:30 offset (IST has no DST)
        return (datetime.datetime.now(datetime.timezone.utc)
                + datetime.timedelta(hours=5, minutes=30)).replace(tzinfo=None)


def ist_date_str(ist_time=None):
    """Return IST date as YYYY-MM-DD."""
    return (ist_time or current_ist_datetime()).strftime("%Y-%m-%d")


def _ist_time(ist_time, hour, minute):
    """Build an IST time at hour:minute on the same day as ist_time."""
    base = ist_time or current_ist_datetime()
    return base.replace(hour=hour, minute=minute, second=0, microsecond=0)


def is_trading_day(ist_time=None):
    """True if the IST date is a weekday and not an NSE holiday."""
    t = ist_time or current_ist_datetime()
    if t.weekday() >= 5:  # Saturday=5, Sunday=6
        return False
    return t.strftime("%Y-%m-%d") not in NSE_HOLIDAYS


def is_market_hours(ist_time=None):
    """True if within NSE regular session (09:15-15:30 IST, Mon-Fri, non-holiday)."""
    t = ist_time or current_ist_datetime()
    if not is_trading_day(t):
        return False
    open_t = _ist_time(t, 9, 15)
    close_t = _ist_time(t, 15, 30)
    return open_t <= t <= close_t


def is_entry_window_open(ist_time=None):
    """True if within the new-entry window (09:35-14:30 IST, trading day only)."""
    t = ist_time or current_ist_datetime()
    if not is_trading_day(t):
        return False
    start_t = _ist_time(t, 9, 35)
    end_t = _ist_time(t, 14, 30)
    return start_t <= t <= end_t


def load_traded_today():
    """Return the list of symbols already traded today (IST date)."""
    try:
        with open(TRADED_TODAY_PATH, "r") as f:
            data = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return []
    today = ist_date_str()
    return data.get(today, [])


def save_traded_today(symbols):
    """Persist the list of symbols traded today, keyed by IST date."""
    os.makedirs(os.path.dirname(TRADED_TODAY_PATH), exist_ok=True)
    try:
        with open(TRADED_TODAY_PATH, "r") as f:
            data = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        data = {}
    data[ist_date_str()] = symbols
    with open(TRADED_TODAY_PATH, "w") as f:
        json.dump(data, f, indent=2)


def is_symbol_traded_today(symbol):
    """True if the symbol was already traded today (even if the position closed)."""
    traded = {normalize_symbol(s) for s in load_traded_today()}
    return normalize_symbol(symbol) in traded


def record_traded_today(symbol):
    """Record that a symbol was traded today."""
    symbols = load_traded_today()
    norm = normalize_symbol(symbol)
    if norm not in symbols:
        symbols.append(norm)
        save_traded_today(symbols)


def current_broker():
    """The broker named in trader/config.json (default: megabull, the paper account)."""
    try:
        with open("trader/config.json", "r") as f:
            return str(json.load(f).get("broker", "megabull")).lower()
    except Exception:
        return "megabull"


def load_connector(name):
    import importlib.util
    path = os.path.join(SKILL_DIR, "trader-megabull" if name == "megabull" else "trader-broker",
                        "megabull_connector.py" if name == "megabull" else "groww_connector.py")
    spec = importlib.util.spec_from_file_location(name + "_connector", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def normalize_symbol(value):
    symbol = str(value or "").strip().upper()
    for suffix in (".NSE", ".BSE", ".NS", ".BO"):
        if symbol.endswith(suffix):
            return symbol[:-len(suffix)]
    return symbol


def response_records(data, keys, description):
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for key in keys:
            if key not in data:
                continue
            value = data[key]
            if isinstance(value, list):
                return value
            if isinstance(value, dict):
                return response_records(value, keys, description)
            raise ValueError("%s response field %s is not a list" % (description, key))
        for key in ("data", "result"):
            if isinstance(data.get(key), (dict, list)):
                return response_records(data[key], keys, description)
        if any(data.get(key) for key in ("symbol", "trading_symbol", "tradingSymbol",
                                         "instrumentName", "instrument_name", "ticker")):
            return [data]
        if not data:
            return []
    raise ValueError("unexpected %s response: %r" % (description, data))


def record_symbol(record):
    for key in ("symbol", "trading_symbol", "tradingSymbol", "instrumentName",
                "instrument_name", "ticker", "name"):
        if record.get(key):
            return normalize_symbol(record[key])
    return ""


def record_matches_symbol(record, wanted, instrument_token=None):
    if record_symbol(record) == wanted:
        return True
    token = record.get("instrumentToken") or record.get("instrument_token")
    return instrument_token is not None and str(token) == str(instrument_token)


def order_is_active(order):
    status = str(order.get("status") or order.get("order_status") or order.get("orderStatus") or "").upper()
    terminal = {"COMPLETE", "COMPLETED", "FILLED", "TRADED", "EXECUTED",
                "CANCELLED", "CANCELED", "REJECTED", "EXPIRED", "FAILED"}
    return status not in terminal


def position_is_open(position):
    for key in ("net_quantity", "netQuantity", "net_qty", "netQty", "qty", "quantity"):
        if key in position:
            try:
                return float(position[key] or 0) != 0
            except (TypeError, ValueError):
                return True
    return True


def has_in_progress_order(symbol, broker=None):
    """Return whether the configured broker has an active order or position for this symbol."""
    broker = (broker or current_broker()).lower()
    if broker == "megabull":
        connector = load_connector("megabull")
        instrument_token = connector.resolve_token(symbol)
        orders = connector.get_orders()
        positions = connector.get_positions()
        holdings = connector.get_holdings()
        active_orders = response_records(orders, ("open", "orders", "order_list"), "MegaBull orders")
    elif broker == "groww":
        connector = load_connector("groww")
        instrument_token = None
        orders = connector.get_orders()
        positions = connector.get_positions()
        holdings = connector.get_holdings()
        active_orders = response_records(orders, ("order_list", "orders", "open"), "Groww orders")
    else:
        raise ValueError("duplicate-order check does not support broker %r" % broker)

    wanted = normalize_symbol(symbol)
    for order in active_orders:
        if record_matches_symbol(order, wanted, instrument_token) and order_is_active(order):
            return True, "an active broker order"

    for description, response_name, data, keys in (
            ("position", "positions", positions, ("positions", "position_list", "net_positions")),
            ("holding", "holdings", holdings, ("holdings", "holding_list"))):
        records = response_records(data, keys, "%s %s" % (broker, response_name))
        for record in records:
            if record_matches_symbol(record, wanted, instrument_token) and position_is_open(record):
                return True, "an open broker %s" % description
    return False, ""


def get_broker_ltp(symbol, broker=None):
    broker = (broker or current_broker()).lower()
    if broker == "megabull":
        connector = load_connector("megabull")
        token = connector.resolve_token(symbol)
        return connector.current_ltp_price(token)
    if broker == "groww":
        connector = load_connector("groww")
        return connector.get_ltp(symbol)
    raise ValueError("live price lookup does not support broker %r" % broker)


def record_broker_ltp(symbol, price, broker, path="trader/prices.json"):
    """Merge a broker quote into the prices file as a fresh sizing/risk input."""
    if os.path.exists(path):
        with open(path, "r") as f:
            doc = json.load(f)
    else:
        doc = {}
    if not isinstance(doc, dict):
        raise ValueError("%s must contain a JSON object" % path)
    prices = doc.setdefault("prices", {})
    detail = doc.setdefault("detail", {})
    if not isinstance(prices, dict) or not isinstance(detail, dict):
        raise ValueError("%s must contain object-valued prices and detail fields" % path)

    try:
        price = float(price)
    except (TypeError, ValueError):
        raise ValueError("broker returned an invalid LTP for %s: %r" % (symbol, price))
    if not math.isfinite(price) or price <= 0:
        raise ValueError("broker returned an invalid LTP for %s: %r" % (symbol, price))

    fetched = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat()
    fetched = fetched.replace("+00:00", "Z")
    key = str(symbol).upper()
    has_existing_prices = bool(prices)
    prices[key] = price
    detail[key] = {"time": fetched, "fetched": fetched, "source": broker}
    if not has_existing_prices and "as_of" not in doc:
        doc["as_of"] = fetched
    temp = path + ".tmp"
    with open(temp, "w") as f:
        json.dump(doc, f, indent=2)
    os.replace(temp, path)


def refresh_signal_price(symbol, broker):
    price = get_broker_ltp(symbol, broker)
    record_broker_ltp(symbol, price, broker)
    return price


def run(cmd):
    return subprocess.run(cmd, shell=True, capture_output=True, text=True)

def scan_universe(universe_file, limit=500):
    """Run daily scan on a universe file and return hits."""
    cmd = f"{PYTHON} {SKILL_DIR}/trader-scanner/scan.py daily --watchlist {universe_file} --limit {limit}"
    result = run(cmd)
    if result.returncode not in (0, 1):
        print(f"Scan failed: {result.stderr}")
        return []
    
    # Read watchlist.json
    try:
        with open("trader/watchlist.json", "r") as f:
            data = json.load(f)
        return data.get("hits", [])
    except Exception as e:
        print(f"Failed to read watchlist: {e}")
        return []

# Setup-specific RSI bands for automated intraday entries.
MOMENTUM_SETUPS = {"breakout_20d", "bull_flag", "reclaim_ma20"}
MOMENTUM_RSI_MIN = 50.0
MOMENTUM_RSI_MAX = 68.0
OVERSOLD_SETUPS = {"oversold", "oversold_bounce"}


def _setup_quality(h):
    """Quality boost for momentum setups; oversold setups score lowest."""
    setups = set(h.get("setups", []) or [])
    if setups & MOMENTUM_SETUPS:
        return 1.0
    if setups & OVERSOLD_SETUPS:
        return 0.25
    return 0.5


def _rsi_ok(h):
    """Enforce setup-specific RSI bounds."""
    setups = set(h.get("setups", []) or [])
    rsi = h.get("rsi", 50)
    try:
        rsi = float(rsi)
    except (TypeError, ValueError):
        rsi = 50.0
    if setups & MOMENTUM_SETUPS:
        return MOMENTUM_RSI_MIN <= rsi <= MOMENTUM_RSI_MAX
    return True


def rank_hits(hits):
    """Rank hits by rupee turnover (price * volume) weighted by relative
    volume and setup quality. Best first.

    Rejects momentum setups with RSI > 68 (exhausted tops) and scores
    oversold setups low (falling-knife risk).
    """
    if not hits:
        return []
    volumes = [float(h.get("volume") or 0) for h in hits]
    avg_vol = sum(volumes) / len(volumes) if volumes else 0.0
    def score(h):
        vol = float(h.get("volume") or 0)
        price = float(h.get("price") or 0)
        turnover = price * vol if price > 0 else vol  # fall back to volume when price unknown
        rvol = (vol / avg_vol) if avg_vol > 0 else 1.0
        rsi = h.get("rsi", 50)
        try:
            rsi = float(rsi)
        except (TypeError, ValueError):
            rsi = 50.0
        rsi_penalty = abs(rsi - 50) / 50
        return turnover * rvol * _setup_quality(h) * (1 - rsi_penalty * 0.5)
    return sorted(hits, key=score, reverse=True)

def pick_best_hit(hits):
    """Pick the best hit based on volume and RSI."""
    ranked = rank_hits(hits)
    return ranked[0] if ranked else None

def _max_daily_entries():
    """Read max_trades_per_day from trader/config.json (default 3)."""
    try:
        with open("trader/config.json", "r") as f:
            return int(json.load(f).get("max_trades_per_day", 3))
    except Exception:
        return 3


def select_signal(hits, broker, top_n=3):
    """Walk the top-N ranked hits and return the first whose instrument has no
    active order/position and has not been traded today. Returns (candidate,
    skipped). candidate is None when every top-N signal is unavailable or the
    daily entry cap is reached."""
    ranked = rank_hits(hits)
    skipped = []
    traded_today = load_traded_today()
    max_entries = _max_daily_entries()
    if len(traded_today) >= max_entries:
        skipped.append({"symbol": None, "reason": "daily entry cap (%d) reached" % max_entries})
        return None, skipped
    for candidate in ranked[:top_n]:
        symbol = candidate["symbol"]
        if is_symbol_traded_today(symbol):
            print("Skipping %s: already traded today (same-day cooldown)." % symbol)
            skipped.append({"symbol": symbol, "reason": "same-day cooldown"})
            continue
        try:
            active, reason = has_in_progress_order(symbol, broker)
        except Exception as e:
            print("Could not verify existing %s orders/positions for %s; trying next signal: %s: %s"
                  % (broker, symbol, type(e).__name__, e))
            log_entry = {"t": time.strftime("%Y-%m-%d %H:%M"), "symbol": symbol,
                         "status": "active_order_check_failed"}
            os.makedirs("trader/state", exist_ok=True)
            with open("trader/state/auto.json", "a") as f:
                f.write(json.dumps(log_entry) + "\n")
            skipped.append({"symbol": symbol, "reason": "check failed: %s" % e})
            continue
        if active:
            print("Skipping %s: %s already exists." % (symbol, reason))
            log_entry = {"t": time.strftime("%Y-%m-%d %H:%M"), "symbol": symbol,
                         "status": "active_order_skipped", "reason": reason}
            os.makedirs("trader/state", exist_ok=True)
            with open("trader/state/auto.json", "a") as f:
                f.write(json.dumps(log_entry) + "\n")
            skipped.append({"symbol": symbol, "reason": reason})
            continue
        return candidate, skipped
    return None, skipped

def check_news(symbol):
    """Run trader-news on a symbol and parse --json output.

    Returns (stdout, ok, blocked) where blocked is True if breaking headlines
    today contain high-risk tags (earnings, halt, legal, risk) or negative
    corporate shocks.
    """
    cmd = f"{PYTHON} {SKILL_DIR}/trader-news/news.py --tickers {symbol} --json"
    result = run(cmd)
    blocked = False
    try:
        doc = json.loads(result.stdout)
        for it in doc.get("items", []):
            tags = set(it.get("tags", []) or [])
            if tags & NEWS_BLOCK_TAGS:
                blocked = True
                break
    except Exception:
        blocked = False
    return result.stdout, result.returncode == 0, blocked

def run_entry_check(symbol, price, setups):
    """Run trader-entry/entry.py check for intraday VWAP/EMA confirmation.

    Returns (ok, message, status) where ok is True when the setup triggered.
    status is one of: triggered, waiting, expired, no-data, error.
    """
    setup = "intraday_momentum" if setups and any(s in setups for s in MOMENTUM_SETUPS) else "orb"
    cmd = (f"{PYTHON} {SKILL_DIR}/trader-entry/entry.py check {symbol} "
           f"--setup {setup} --interval 5m --min-volume-x 1.0 --require-vwap "
           f"--price {price} --write trader/entry.json --json")
    result = run(cmd)
    try:
        doc = json.loads(result.stdout)
        status = doc.get("status", "error")
        trigger = doc.get("trigger") or {}
        if status == "triggered":
            return True, "entry triggered at %s" % trigger.get("price", price), status
        return False, doc.get("reason", "entry not triggered"), status
    except Exception:
        return False, "entry check failed: %s" % result.stderr.strip()[:200], "error"


def create_plan(symbol, entry_price):
    """Create exit plan via trader-exit: ATR stop, 2R target, flat by 15:10 IST.

    Uses the confirmed trader/entry.json. Falls back to a 1.5% percentage stop
    only when intraday bars are unavailable for the ATR stop. Passes --entry so
    the plan can be created ahead even when entry.json is still "waiting".
    """
    cmd = (f"{PYTHON} {SKILL_DIR}/trader-exit/exit.py plan --from trader/entry.json "
           f"--entry {entry_price} --stop atr:1.5 --target 2R --flat-by 15:10 --write trader/plan.json")
    result = run(cmd)
    if result.returncode == 0:
        return True, result.stdout
    # Intraday bars unavailable: fall back to a percentage stop.
    cmd = (f"{PYTHON} {SKILL_DIR}/trader-exit/exit.py plan --from trader/entry.json "
           f"--entry {entry_price} --stop pct:1.5 --target 2R --flat-by 15:10 --write trader/plan.json")
    result = run(cmd)
    return result.returncode == 0, result.stdout

def add_alerts():
    """Add alerts from plan via trader-alerts."""
    cmd = f"{PYTHON} {SKILL_DIR}/trader-alerts/alerts.py add --from-plan"
    result = run(cmd)
    return result.returncode == 0, result.stdout

def fetch_balance():
    """Fetch available balance from the configured broker and write to trader/portfolio.json."""
    broker = current_broker()
    try:
        if broker == "megabull":
            mb = load_connector("megabull")
            bal = mb.get_balance()
            available_cash = float(bal.get("virtualMoneyLeft") or 0)
            source = "megabull"
        else:
            gw = load_connector("groww")
            margin = gw.get_available_margin()
            if margin:
                equity_margin = margin.get("equity_margin_details", {})
                # Intraday (MIS) available equity margin; fall back through known
                # field names if the connector uses a different one.
                available_cash = (equity_margin.get("mis_balance_available")
                                  or equity_margin.get("net_cash_available")
                                  or equity_margin.get("cnc_balance_available")
                                  or 0)
            else:
                available_cash = 0
            source = "groww"

        portfolio = {
            "cash": available_cash,
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "source": source
        }
        os.makedirs("trader", exist_ok=True)
        with open("trader/portfolio.json", "w") as f:
            json.dump(portfolio, f, indent=2)

        print(f"Fetched {source} balance: Rs{available_cash:.2f} available")
        return True, available_cash
    except Exception as e:
        print(f"Failed to fetch {broker} balance: {type(e).__name__}: {e}")
        return False, 0

def run_budget():
    """Run trader-budget to size the position."""
    cmd = f"{PYTHON} {SKILL_DIR}/trader-budget/size.py --write"
    result = run(cmd)
    out = result.stdout.strip()
    if result.returncode != 0:
        # size.py prints its refusal to stdout, but a crash (e.g. a syntax error)
        # only shows up on stderr; surface both so the failure is never blank.
        err = result.stderr.strip()
        if err:
            out = (out + "\n" + err).strip() if out else err
    return result.returncode == 0, out

def run_risk():
    """Run trader-risk check."""
    cmd = f"{PYTHON} {SKILL_DIR}/trader-risk/check.py"
    result = run(cmd)
    return result.returncode == 0, result.stdout

def place_order():
    """Place order via the configured broker (megabull paper or groww)."""
    broker = current_broker()
    try:
        with open("trader/orders.json", "r") as f:
            orders_data = json.load(f)
        orders = orders_data.get("orders", [])
        if not orders:
            return False, "No orders in trader/orders.json"
        order = orders[0]  # Take first order
    except Exception as e:
        return False, f"Failed to read orders: {e}"

    stop_price = (order.get("stop_loss_stop_price")
                  or order.get("stop_price")
                  or order.get("plan", {}).get("stop"))
    target_price = (order.get("take_profit_limit_price")
                    or order.get("target_price")
                    or order.get("plan", {}).get("target"))

    if broker == "megabull":
        ticket = {
            'symbol': order.get('symbol'),
            'qty': int(float(order.get('qty', 0))),
            'side': order.get('side', 'buy').upper(),
            'type': order.get('type', 'market'),
            'limit_price': order.get('limit_price'),
            'trigger_price': order.get('trigger_price') or order.get('stop_price'),
            'product': 'MIS',
        }
        try:
            mb = load_connector("megabull")
            result = mb.place_order(ticket, product='MIS')
            result_data = result if isinstance(result, dict) else {}
            recorded_ticket = dict(ticket)
            recorded_ticket["price"] = (result_data.get("price")
                                        or ticket.get("limit_price")
                                        or 0)
            execution_meta = {
                "ticket": recorded_ticket,
                "stop_price": stop_price,
                "target_price": target_price,
                "raw_result": result,
            }
            return True, "MegaBull order placed", execution_meta
        except Exception as e:
            return False, f"MegaBull order failed: {type(e).__name__}: {e}", {}

    ticket = {
        'symbol': order.get('symbol'),
        'qty': int(float(order.get('qty', 0))),
        'side': order.get('side', 'buy').upper(),
        'order_type': order.get('type', 'market').upper(),
        'price': float(order.get('limit_price', 0)) if order.get('limit_price') else 0,
        'product': 'MIS'
    }
    try:
        gw = load_connector("groww")
        # Read stop/target prices from the bracket-order schema fields, falling
        # back to the plan object. Abort if either price is missing or <= 0
        # rather than computing 0 * 0.99 / 0 * 1.01.
        try:
            stop_price = float(stop_price)
        except (TypeError, ValueError):
            stop_price = 0.0
        try:
            target_price = float(target_price)
        except (TypeError, ValueError):
            target_price = 0.0
        if stop_price <= 0:
            return False, "Aborting Groww order: stop_price must be > 0 (got %r)" % stop_price, {}
        if target_price <= 0:
            return False, "Aborting Groww order: target_price must be > 0 (got %r)" % target_price, {}
        # Place entry order with stop-loss and take-profit trigger orders
        result = gw.place_order_with_stops(
            ticket_json=ticket,
            stop_price=stop_price,
            target_price=target_price,
            delay_seconds=10,
        )
        execution_meta = {
            "ticket": ticket,
            "stop_price": stop_price,
            "target_price": target_price,
            "raw_result": result,
        }
        return True, "Groww order placed", execution_meta
    except Exception as e:
        return False, f"Groww order failed: {type(e).__name__}: {e}", {}

def record_broker_result(success, broker_id, filled_qty=0, filled_price=0):
    """Record order result via ticket.py."""
    status = "placed" if success else "failed"
    cmd = f"{PYTHON} {SKILL_DIR}/trader-broker/ticket.py result --index 1 --status {status}"
    if broker_id:
        cmd += f" --broker-id {broker_id}"
    if filled_qty:
        cmd += f" --filled-qty {filled_qty}"
    if filled_price:
        cmd += f" --filled-price {filled_price}"
    result = run(cmd)
    return result.returncode == 0, result.stdout

def manage_open_positions(broker):
    """Check open positions at the start of every cycle:
    - Trail the stop to breakeven + 0.15% once unrealized profit >= 1.0R.
    - Flatten all MIS positions at/after 15:10 IST (avoid Groww 15:15-15:20 penalty).
    Manages positions from trader/plan.json (positions array), trader/orders.json,
    and live broker positions.
    """
    now_ist = current_ist_datetime()
    print(f"Managing open positions at {now_ist.strftime('%H:%M')} IST...")

    # 15:10 IST mandatory MIS square-off.
    square_off_t = _ist_time(now_ist, 15, 10)
    if now_ist >= square_off_t:
        square_off_open_positions(broker)
        return

    # Gather symbols to manage: from plan.json positions array first, then from live
    # broker positions so positions opened in earlier cycles are still managed.
    symbols = set()
    plan = {}
    plan_path = os.path.join(SKILL_DIR, "trader", "plan.json")
    if os.path.exists(plan_path):
        try:
            with open(plan_path, "r") as f:
                plan = json.load(f)
        except Exception:
            plan = {}
    positions = plan.get("positions", [])
    for pos in positions:
        sym = pos.get("symbol")
        if sym:
            symbols.add(normalize_symbol(sym))
    # Backward compat: top-level symbol.
    if plan.get("symbol"):
        symbols.add(normalize_symbol(plan["symbol"]))

    # Fallback: read plan data from trader/orders.json (each order embeds its plan).
    orders_path = os.path.join(SKILL_DIR, "trader", "orders.json")
    orders_plan = {}
    if os.path.exists(orders_path):
        try:
            with open(orders_path, "r") as f:
                orders_doc = json.load(f)
        except Exception:
            orders_doc = {}
        for order in orders_doc.get("orders", []):
            sym = order.get("symbol") or order.get("symbol_name") or ""
            if not sym:
                p = order.get("plan") or {}
                sym = p.get("symbol", "")
            if not sym:
                continue
            sym = normalize_symbol(sym)
            symbols.add(sym)
            # Use the first matching order's plan data for stop/entry/risk.
            if not orders_plan.get("symbol"):
                p = order.get("plan") or {}
                orders_plan = {
                    "symbol": sym,
                    "entry": p.get("entry"),
                    "stop": p.get("stop"),
                    "risk_per_share": p.get("risk_per_share"),
                    "target": p.get("target"),
                    "orders": [
                        {"type": "ENTRY", "qty": order.get("qty"), "order_id": order.get("order_id") or ""},
                        {"type": "STOP_LOSS", "qty": order.get("qty"), "order_id": "",
                         "price": p.get("stop")},
                        {"type": "TAKE_PROFIT", "qty": order.get("qty"), "order_id": "",
                         "price": p.get("target")},
                    ],
                }

    # Merge: plan.json takes precedence; orders.json fills gaps.
    if not positions and not plan.get("symbol") and orders_plan.get("symbol"):
        plan = orders_plan
        positions = plan.get("positions", [])
        if plan.get("symbol"):
            symbols.add(normalize_symbol(plan["symbol"]))

    # Add any open broker positions not already covered by the plan.
    try:
        connector = load_connector(broker)
        positions_broker = connector.get_positions()
    except Exception:
        positions_broker = []
    pos_records = response_records(positions_broker, ("positions", "position_list", "net_positions"),
                                   "%s positions" % broker)
    open_symbols = set()
    for rec in pos_records:
        if position_is_open(rec):
            sym = record_symbol(rec)
            if sym:
                open_symbols.add(normalize_symbol(sym))
                symbols.add(sym)

    # Remove stale positions from plan.json that are no longer open in the broker.
    if positions:
        live_positions = [p for p in positions if normalize_symbol(p.get("symbol", "")) in open_symbols]
        if len(live_positions) != len(positions):
            plan["positions"] = live_positions
            try:
                with open(plan_path, "w") as f:
                    json.dump(plan, f, indent=2)
            except Exception:
                pass

    if not symbols:
        print("No open positions to manage.")
        return

    for symbol in sorted(symbols):
        # Find plan data for this symbol from the positions array.
        pos_plan = None
        for pos in positions:
            if normalize_symbol(pos.get("symbol", "")) == symbol:
                pos_plan = pos
                break
        # Backward compat: top-level plan.
        if pos_plan is None and normalize_symbol(plan.get("symbol", "")) == symbol:
            pos_plan = plan

        entry = None
        risk = None
        stop_order_id = None
        stop_qty = 0
        stop_px = None
        target_px = None
        if pos_plan:
            entry = pos_plan.get("entry")
            risk = pos_plan.get("risk_per_share")
            stop_px = pos_plan.get("stop")
            target_px = pos_plan.get("target")
            for order in pos_plan.get("orders", []):
                if order.get("type") == "STOP_LOSS":
                    stop_order_id = order.get("order_id")
                    stop_qty = int(order.get("qty", 0) or 0)
                    try:
                        stop_px = float(order.get("price") or 0)
                    except (TypeError, ValueError):
                        stop_px = None
                    break
                if order.get("type") == "TAKE_PROFIT":
                    try:
                        target_px = float(order.get("price") or 0)
                    except (TypeError, ValueError):
                        target_px = None

        # Only manage while a position is open for this symbol.
        try:
            active, _ = has_in_progress_order(symbol, broker)
        except Exception:
            continue
        if not active:
            continue

        # Live LTP for the open position.
        try:
            ltp = get_broker_ltp(symbol, broker)
        except Exception:
            continue

        # Stop-loss hit: LTP at or below the stop price -> flatten immediately
        # with a MARKET SELL so the losing position is closed without waiting
        # for the broker's trigger or the 15:10 IST square-off.
        if stop_px and ltp <= stop_px:
            qty = 0
            if pos_plan:
                for order in pos_plan.get("orders", []):
                    if order.get("type") == "ENTRY":
                        qty = int(order.get("qty", 0) or 0)
                        break
            if not qty and pos_plan and pos_plan.get("qty") is not None:
                try:
                    qty = int(pos_plan.get("qty"))
                except (TypeError, ValueError):
                    qty = 0
            if qty:
                try:
                    if broker == "groww":
                        gw = load_connector("groww")
                        gw.flatten_position(symbol, qty)
                    elif broker == "megabull":
                        mb = load_connector("megabull")
                        mb.place_order({"symbol": symbol, "qty": qty, "side": "SELL",
                                        "type": "MARKET", "product": "MIS"})
                    print(f"Stop-loss hit for {symbol}: LTP Rs{ltp:.2f} <= stop Rs{stop_px:.2f}; "
                          f"MARKET SELL {qty} to flatten.")
                except Exception as e:
                    print(f"Failed to flatten {symbol} on stop-loss hit: {e}")
            continue

        # Take-profit hit: LTP at or above the target price -> flatten immediately
        if target_px and ltp >= target_px:
            qty = 0
            if pos_plan:
                for order in pos_plan.get("orders", []):
                    if order.get("type") == "ENTRY":
                        qty = int(order.get("qty", 0) or 0)
                        break
            if not qty and pos_plan and pos_plan.get("qty") is not None:
                try:
                    qty = int(pos_plan.get("qty"))
                except (TypeError, ValueError):
                    qty = 0
            if qty:
                try:
                    if broker == "groww":
                        gw = load_connector("groww")
                        gw.flatten_position(symbol, qty)
                    elif broker == "megabull":
                        mb = load_connector("megabull")
                        mb.place_order({"symbol": symbol, "qty": qty, "side": "SELL",
                                        "type": "MARKET", "product": "MIS"})
                    print(f"Take-profit hit for {symbol}: LTP Rs{ltp:.2f} >= target Rs{target_px:.2f}; "
                          f"MARKET SELL {qty} to flatten.")
                except Exception as e:
                    print(f"Failed to flatten {symbol} on take-profit hit: {e}")
            continue

        # 1.0R profit reached: trail the stop to breakeven + 0.15%
        # (covers round-trip NSE charges) so a winning trade never turns
        # into a loss. Needs entry + risk from the plan.
        if entry is not None and risk is not None and stop_order_id and stop_qty:
            entry = float(entry)
            risk = float(risk)
            if ltp >= entry + risk:
                new_stop = entry * 1.0015
                try:
                    if broker == "groww":
                        gw = load_connector("groww")
                        gw.modify_order(stop_order_id, stop_qty, "LIMIT",
                                        price=new_stop, trigger_price=new_stop)
                    elif broker == "megabull":
                        mb = load_connector("megabull")
                        mb.modify_order(stop_order_id, {"symbol": symbol, "qty": stop_qty,
                                                        "side": "SELL", "type": "LIMIT",
                                                        "price": new_stop, "product": "MIS"})
                    print(f"Trailed {symbol} stop to breakeven+0.15% = Rs{new_stop:.2f}"
                          f" (LTP Rs{ltp:.2f}, >= 1.0R)")
                except Exception as e:
                    print(f"Failed to trail stop for {symbol}: {e}")
        else:
            if pos_plan:
                print(f"Managing {symbol} at LTP Rs{ltp:.2f}: plan data exists but stop order not yet placed; "
                      f"will flatten at 15:10 IST.")
            else:
                print(f"Managing {symbol} at LTP Rs{ltp:.2f}: no plan data (entry/risk/stop order) "
                      f"available for breakeven trail; will flatten at 15:10 IST.")


def square_off_open_positions(broker):
    """At/after 15:10 IST: cancel pending SL/TP orders and submit MARKET SELL flatten.
    Gathers symbols from plan.json positions array, orders.json, and live broker positions.
    """
    now_ist = current_ist_datetime()
    square_off_t = _ist_time(now_ist, 15, 10)

    # Gather symbols from plan.json positions array, orders.json, and live broker positions.
    symbols = set()
    plan = {}
    plan_path = os.path.join(SKILL_DIR, "trader", "plan.json")
    if os.path.exists(plan_path):
        try:
            with open(plan_path, "r") as f:
                plan = json.load(f)
        except Exception:
            plan = {}
    positions = plan.get("positions", [])
    for pos in positions:
        sym = pos.get("symbol")
        if sym:
            symbols.add(normalize_symbol(sym))
    # Backward compat: top-level symbol.
    if plan.get("symbol"):
        symbols.add(normalize_symbol(plan["symbol"]))

    # Fallback: read plan data from trader/orders.json.
    orders_path = os.path.join(SKILL_DIR, "trader", "orders.json")
    if not positions and not plan.get("symbol") and os.path.exists(orders_path):
        try:
            with open(orders_path, "r") as f:
                orders_doc = json.load(f)
        except Exception:
            orders_doc = {}
        for order in orders_doc.get("orders", []):
            sym = order.get("symbol") or order.get("symbol_name") or ""
            if not sym:
                p = order.get("plan") or {}
                sym = p.get("symbol", "")
            if not sym:
                continue
            sym = normalize_symbol(sym)
            symbols.add(sym)
            if not plan.get("symbol"):
                p = order.get("plan") or {}
                plan = {
                    "symbol": sym,
                    "orders": [
                        {"type": "ENTRY", "qty": order.get("qty"), "order_id": order.get("order_id") or ""},
                        {"type": "STOP_LOSS", "qty": order.get("qty"), "order_id": "",
                         "price": p.get("stop")},
                        {"type": "TAKE_PROFIT", "qty": order.get("qty"), "order_id": "",
                         "price": p.get("target")},
                    ],
                }

    try:
        connector = load_connector(broker)
        positions_broker = connector.get_positions()
    except Exception:
        positions_broker = []
    pos_records = response_records(positions_broker, ("positions", "position_list", "net_positions"),
                                   "%s positions" % broker)
    for rec in pos_records:
        if position_is_open(rec):
            sym = record_symbol(rec)
            if sym:
                symbols.add(sym)

    if not symbols:
        print("No open positions to square off at 15:10 IST.")
        return

    for symbol in sorted(symbols):
        # Find plan data for this symbol from the positions array.
        pos_plan = None
        for pos in positions:
            if normalize_symbol(pos.get("symbol", "")) == symbol:
                pos_plan = pos
                break
        # Backward compat: top-level plan.
        if pos_plan is None and normalize_symbol(plan.get("symbol", "")) == symbol:
            pos_plan = plan

        stop_order_ids = []
        target_order_ids = []
        qty = 0
        if pos_plan:
            for order in pos_plan.get("orders", []):
                otype = order.get("type")
                oid = order.get("order_id")
                if oid:
                    if otype == "STOP_LOSS":
                        stop_order_ids.append(oid)
                    elif otype == "TAKE_PROFIT":
                        target_order_ids.append(oid)
                if otype == "ENTRY":
                    qty = int(order.get("qty", 0) or 0)

        # Fallback qty from orders.json.
        if not qty:
            try:
                with open(orders_path, "r") as f:
                    orders_doc = json.load(f)
                for order in orders_doc.get("orders", []):
                    sym = order.get("symbol") or order.get("symbol_name") or ""
                    if not sym:
                        p = order.get("plan") or {}
                        sym = p.get("symbol", "")
                    if normalize_symbol(sym) == symbol:
                        qty = int(order.get("qty", 0) or 0)
                        break
            except Exception:
                pass

        # Cancel pending stop-loss and take-profit orders.
        for order_id in stop_order_ids + target_order_ids:
            try:
                if broker == "groww":
                    gw = load_connector("groww")
                    gw.cancel_order(order_id)
                elif broker == "megabull":
                    mb = load_connector("megabull")
                    mb.cancel_orders([order_id])
                print(f"Cancelled {order_id} for {symbol} at 15:10 IST square-off.")
            except Exception as e:
                print(f"Failed to cancel order {order_id} for {symbol}: {e}")

        # Flatten the MIS position with a MARKET SELL.
        if qty:
            try:
                if broker == "groww":
                    gw = load_connector("groww")
                    gw.flatten_position(symbol, qty)
                elif broker == "megabull":
                    mb = load_connector("megabull")
                    mb.place_order({"symbol": symbol, "qty": qty, "side": "SELL",
                                    "type": "MARKET", "product": "MIS"})
                print(f"15:10 IST square-off: MARKET SELL {qty} {symbol} via {broker}")
            except Exception as e:
                print(f"Failed to flatten {symbol} at 15:10 IST: {e}")
        else:
            print(f"No entry qty in plan for {symbol}; cannot flatten at 15:10 IST.")


def main():
    # Position management interval (seconds): check open positions every 60s.
    MANAGE_INTERVAL = 60
    # Signal scan interval (seconds): scan for new signals every 10 min.
    SCAN_INTERVAL = 600
    last_manage_time = 0.0
    last_scan_time = 0.0

    while True:
        print(f"\n=== Auto-signal loop: {time.strftime('%Y-%m-%d %H:%M')} ===")

        # IST market-hours & entry-window gate: skip scans and broker APIs
        # outside NSE regular session (09:15-15:30 IST, Mon-Fri, non-holiday).
        now_ist = current_ist_datetime()
        if not is_market_hours(now_ist):
            print("Outside NSE market session (09:15-15:30 IST, Mon-Fri, non-holiday); sleeping.")
            time.sleep(MANAGE_INTERVAL)
            continue

        broker = current_broker()

        # Manage open positions every 60s: trail stop to breakeven at 1.0R,
        # flatten on stop-loss hit, and square off at 15:10 IST.
        now_ts = time.time()
        if now_ts - last_manage_time >= MANAGE_INTERVAL:
            try:
                manage_open_positions(broker)
            except Exception as e:
                print(f"Position management check failed: {type(e).__name__}: {e}")
            last_manage_time = now_ts

        india_hits = []
        just_scanned = False
        # Scan for new signals only every 10 min (SCAN_INTERVAL).
        if now_ts - last_scan_time >= SCAN_INTERVAL:
            india_hits = scan_universe("trader/universe_india.txt", limit=500)
            print(f"  India hits: {len(india_hits)}")
            print(f"Scanning runs in {SCAN_INTERVAL}s.....")
            last_scan_time = now_ts
            just_scanned = True

        broker = current_broker()
        best = None
        ranked = []
        skipped = []
        if just_scanned:
            ranked = rank_hits(india_hits)
            best, skipped = select_signal(india_hits, broker, top_n=3)
        else:
            # No new scan this cycle; only position management ran above.
            log_entry = {"t": time.strftime("%Y-%m-%d %H:%M"), "status": "no_scan_this_cycle"}
            os.makedirs("trader/state", exist_ok=True)
            with open("trader/state/auto.json", "a") as f:
                f.write(json.dumps(log_entry) + "\n")
            time.sleep(MANAGE_INTERVAL)
            continue

        if best:
            # Compute Nifty 50 regime once; shared across candidates.
            nifty_reg = None
            if nifty_regime and fetch_nifty_bars:
                try:
                    nifty_bars, nifty_meta = fetch_nifty_bars()
                    nifty_reg = nifty_regime(nifty_bars, nifty_meta)
                    print("Nifty 50 regime: %s (intraday %+.2f%%, above VWAP: %s)"
                          % (nifty_reg["regime"], nifty_reg["pct_chg"], nifty_reg["above_vwap"]))
                except Exception as e:
                    print("Could not determine Nifty 50 regime; proceeding without regime gate: %s: %s"
                          % (type(e).__name__, e))

            # Start with the candidate already vetted by select_signal (orders/cooldown).
            # When a post-selection check skips it, fall through to the next ranked hit.
            candidates = [best] + [c for c in ranked[:30] if c is not best]
            traded = False
            for candidate in candidates:
                symbol = candidate["symbol"]
                if candidate is not best:
                    # Re-vet subsequent candidates for orders/cooldown.
                    if is_symbol_traded_today(symbol):
                        print("Skipping %s: already traded today (same-day cooldown)." % symbol)
                        continue
                    try:
                        active, reason = has_in_progress_order(symbol, broker)
                    except Exception as e:
                        print("Could not verify existing %s orders/positions for %s; trying next signal: %s: %s"
                              % (broker, symbol, type(e).__name__, e))
                        continue
                    if active:
                        print("Skipping %s: %s already exists." % (symbol, reason))
                        continue

                price = candidate["price"]
                rsi = candidate.get("rsi", 0)
                setups = candidate.get("setups", [])
                print("\nBest available signal: %s (scanner daily close Rs%.2f; RSI %s, setups: %s)"
                      % (symbol, price, rsi, setups))

                print("Checking news...")
                news_out, news_ok, news_blocked = check_news(symbol)
                print(news_out.strip())
                if news_blocked:
                    print("Skipping %s: high-risk news catalyst today (earnings/halt/legal/risk)." % symbol)
                    log_entry = {"t": time.strftime("%Y-%m-%d %H:%M"), "symbol": symbol,
                                 "status": "news_blocked"}
                    os.makedirs("trader/state", exist_ok=True)
                    with open("trader/state/auto.json", "a") as f:
                        f.write(json.dumps(log_entry) + "\n")
                    continue

                if nifty_reg and nifty_reg["regime"] == "BEAR_REGIME":
                    print("Skipping %s: Nifty 50 in BEAR_REGIME (below VWAP and down %+.2f%%)."
                          % (symbol, nifty_reg["pct_chg"]))
                    log_entry = {"t": time.strftime("%Y-%m-%d %H:%M"), "symbol": symbol,
                                 "status": "bear_regime_blocked"}
                    os.makedirs("trader/state", exist_ok=True)
                    with open("trader/state/auto.json", "a") as f:
                        f.write(json.dumps(log_entry) + "\n")
                    continue

                signal_price = price
                try:
                    price = refresh_signal_price(symbol, broker)
                except Exception as e:
                    print("Could not get a fresh %s price for %s; trying next signal: %s: %s"
                          % (broker, symbol, type(e).__name__, e))
                    log_entry = {"t": time.strftime("%Y-%m-%d %H:%M"), "symbol": symbol,
                                 "status": "live_price_check_failed"}
                    os.makedirs("trader/state", exist_ok=True)
                    with open("trader/state/auto.json", "a") as f:
                        f.write(json.dumps(log_entry) + "\n")
                    continue

                try:
                    drift_pct = (price / signal_price - 1) * 100.0
                except (TypeError, ZeroDivisionError):
                    drift_pct = 0.0
                if drift_pct > _price_drift_max_up():
                    print("Skipping %s: price drift +%.2f%% above signal Rs%.2f (spike already extended)."
                          % (symbol, drift_pct, signal_price))
                    log_entry = {"t": time.strftime("%Y-%m-%d %H:%M"), "symbol": symbol,
                                 "status": "price_drift_skipped"}
                    os.makedirs("trader/state", exist_ok=True)
                    with open("trader/state/auto.json", "a") as f:
                        f.write(json.dumps(log_entry) + "\n")
                    continue
                if drift_pct < _price_drift_max_down():
                    print("Skipping %s: price drift %.2f%% below signal Rs%.2f (setup failing)."
                          % (symbol, drift_pct, signal_price))
                    log_entry = {"t": time.strftime("%Y-%m-%d %H:%M"), "symbol": symbol,
                                 "status": "price_drift_skipped"}
                    os.makedirs("trader/state", exist_ok=True)
                    with open("trader/state/auto.json", "a") as f:
                        f.write(json.dumps(log_entry) + "\n")
                    continue
                print("Scanner daily close: Rs%.2f; current %s LTP: Rs%.2f (drift %+.2f%%). Using LTP for plan and sizing."
                      % (signal_price, broker, price, drift_pct))

                if nifty_reg and passes_relative_strength:
                    if not passes_relative_strength(drift_pct, nifty_reg["pct_chg"]):
                        print("Skipping %s: no relative strength (stock %+.2f%% vs Nifty %+.2f%%, need +%.2f%%)."
                              % (symbol, drift_pct, nifty_reg["pct_chg"], RELATIVE_STRENGTH_PCT))
                        log_entry = {"t": time.strftime("%Y-%m-%d %H:%M"), "symbol": symbol,
                                     "status": "relative_strength_blocked"}
                        os.makedirs("trader/state", exist_ok=True)
                        with open("trader/state/auto.json", "a") as f:
                            f.write(json.dumps(log_entry) + "\n")
                        continue

                # Intraday 5-minute VWAP & structure confirmation before entry.
                # "waiting" means the VWAP/EMA confluence isn't perfectly confirmed yet,
                # but the stock has already passed price drift, relative strength, and news.
                # Do not block on waiting — proceed to plan and order; only hard failures skip.
                entry_ok, entry_out, entry_status = run_entry_check(symbol, price, setups)
                if entry_status in ("error", "expired", "no-data"):
                    print("Skipping %s: entry check %s (%s)." % (symbol, entry_status, entry_out))
                    log_entry = {"t": time.strftime("%Y-%m-%d %H:%M"), "symbol": symbol,
                                 "status": "entry_check_failed", "entry_status": entry_status}
                    os.makedirs("trader/state", exist_ok=True)
                    with open("trader/state/auto.json", "a") as f:
                        f.write(json.dumps(log_entry) + "\n")
                    continue
                if not entry_ok:
                    print("Warning: %s entry not confirmed (%s); proceeding anyway." % (symbol, entry_status))
                    log_entry = {"t": time.strftime("%Y-%m-%d %H:%M"), "symbol": symbol,
                                 "status": "entry_waiting_proceeding", "entry_status": entry_status}
                    os.makedirs("trader/state", exist_ok=True)
                    with open("trader/state/auto.json", "a") as f:
                        f.write(json.dumps(log_entry) + "\n")

                # All pre-trade checks passed for this candidate.
                traded = True
                break

            if not traded:
                log_entry = {"t": time.strftime("%Y-%m-%d %H:%M"), "status": "top_signals_unavailable",
                             "skipped": skipped}
                os.makedirs("trader/state", exist_ok=True)
                with open("trader/state/auto.json", "a") as f:
                    f.write(json.dumps(log_entry) + "\n")
                print(f"Managing runs in {MANAGE_INTERVAL}s......")
                time.sleep(MANAGE_INTERVAL)
                continue

            print("Creating exit plan...")
            # Preserve existing positions from plan.json because exit.py --write
            # overwrites the entire file with just the current symbol's plan.
            existing_positions = []
            plan_path = os.path.join(SKILL_DIR, "trader", "plan.json")
            if os.path.exists(plan_path):
                try:
                    with open(plan_path, "r") as f:
                        existing_plan = json.load(f)
                    existing_positions = existing_plan.get("positions", [])
                except Exception:
                    existing_positions = []
            plan_ok, plan_out = create_plan(symbol, price)
            if plan_ok:
                print(plan_out.strip())
            else:
                print(f"Plan failed: {plan_out}")
                log_entry = {"t": time.strftime("%Y-%m-%d %H:%M"), "symbol": symbol,
                             "status": "plan_failed"}
                os.makedirs("trader/state", exist_ok=True)
                with open("trader/state/auto.json", "a") as f:
                    f.write(json.dumps(log_entry) + "\n")
                time.sleep(MANAGE_INTERVAL)
                continue

            print("Adding alerts...")
            alerts_ok, alerts_out = add_alerts()
            if alerts_ok:
                print(alerts_out.strip())

            print(f"Fetching {broker} balance...")
            balance_ok, balance = fetch_balance()
            if not balance_ok:
                print("Failed to fetch balance, using config budget")

            print("Running budget sizing...")
            budget_ok, budget_out = run_budget()
            if budget_ok:
                print(budget_out.strip())
            else:
                print(f"Budget failed: {budget_out}")
                log_entry = {"t": time.strftime("%Y-%m-%d %H:%M"), "symbol": symbol,
                             "status": "budget_failed"}
                os.makedirs("trader/state", exist_ok=True)
                with open("trader/state/auto.json", "a") as f:
                    f.write(json.dumps(log_entry) + "\n")
                time.sleep(MANAGE_INTERVAL)
                continue

            print("Running risk check...")
            risk_ok, risk_out = run_risk()
            if risk_ok:
                print(risk_out.strip())
            else:
                print(f"Risk check blocked: {risk_out}")
                log_entry = {"t": time.strftime("%Y-%m-%d %H:%M"), "symbol": symbol,
                             "status": "risk_blocked"}
                os.makedirs("trader/state", exist_ok=True)
                with open("trader/state/auto.json", "a") as f:
                    f.write(json.dumps(log_entry) + "\n")
                time.sleep(MANAGE_INTERVAL)
                continue

            print(f"Placing order via {broker}...")
            order_ok, order_msg, execution_meta = place_order()
            if order_ok:
                print(f"{broker} order placed: {order_msg}")

                ticket = execution_meta.get("ticket", {})
                stop_price = execution_meta.get("stop_price")
                target_price = execution_meta.get("target_price")
                order_result = execution_meta.get("raw_result", {})

                # place_order_with_stops returns dict with entry/stop_loss/take_profit
                entry_result = order_result.get("entry", order_result) if isinstance(order_result, dict) else {}
                broker_id = (entry_result.get("groww_order_id") or
                             entry_result.get("order_id") or
                             entry_result.get("id") or "")
                stop_result = order_result.get("stop_loss", {}) if isinstance(order_result, dict) else {}
                target_result = order_result.get("take_profit", {}) if isinstance(order_result, dict) else {}
                stop_id = stop_result.get("groww_order_id") or stop_result.get("order_id") or ""
                target_id = target_result.get("groww_order_id") or target_result.get("order_id") or ""
                broker_id = broker_id or stop_id or target_id

                record_ok, record_out = record_broker_result(True, broker_id)
                if record_ok:
                    print("Order recorded in broker log")

                # Record the symbol as traded today (same-day cooldown).
                order_symbol = ticket.get("symbol") or symbol
                record_traded_today(order_symbol)

                # Update plan.json: append this position's orders to the positions
                # array so multiple open positions can be managed simultaneously.
                try:
                    plan_path = os.path.join(SKILL_DIR, "trader", "plan.json")
                    plan_data = {}
                    if os.path.exists(plan_path):
                        with open(plan_path, "r") as f:
                            plan_data = json.load(f)
                    # Restore positions preserved before create_plan overwrote the file.
                    positions = list(existing_positions)
                    # Remove any existing position for this symbol (replace with latest).
                    positions = [p for p in positions if normalize_symbol(p.get("symbol", "")) != normalize_symbol(symbol)]
                    position = {
                        "symbol": ticket.get("symbol"),
                        "entry": float(ticket.get("price", 0)),
                        "stop": float(stop_price) if stop_price else 0.0,
                        "target": float(target_price) if target_price else 0.0,
                        "risk_per_share": (float(ticket.get("price", 0)) - float(stop_price))
                                          if (ticket.get("price") and stop_price) else None,
                        "orders": [
                            {
                                "symbol": ticket.get("symbol"),
                                "side": "BUY",
                                "qty": int(float(ticket.get("qty", 0))),
                                "price": float(ticket.get("price", 0)),
                                "order_id": (entry_result.get("groww_order_id")
                                             or entry_result.get("order_id")
                                             or entry_result.get("id") or ""),
                                "type": "ENTRY",
                            },
                            {
                                "symbol": ticket.get("symbol"),
                                "side": "SELL",
                                "qty": int(float(ticket.get("qty", 0))),
                                "price": float(stop_price) if stop_price else 0.0,
                                "order_id": stop_result.get("groww_order_id") or stop_result.get("order_id") or "",
                                "type": "STOP_LOSS",
                            },
                            {
                                "symbol": ticket.get("symbol"),
                                "side": "SELL",
                                "qty": int(float(ticket.get("qty", 0))),
                                "price": float(target_price) if target_price else 0.0,
                                "order_id": target_result.get("groww_order_id") or target_result.get("order_id") or "",
                                "type": "TAKE_PROFIT",
                            },
                        ],
                    }
                    positions.append(position)
                    plan_data["positions"] = positions
                    # Keep top-level fields for backward compatibility (latest position).
                    if position["symbol"]:
                        plan_data["symbol"] = position["symbol"]
                        plan_data["entry"] = position["entry"]
                        plan_data["stop"] = position["stop"]
                        plan_data["target"] = position["target"]
                        plan_data["risk_per_share"] = position["risk_per_share"]
                    plan_data["flat_by"] = "15:10"
                    plan_data["date"] = ist_date_str()
                    with open(plan_path, "w") as f:
                        json.dump(plan_data, f, indent=2)
                except Exception as e:
                    print(f"Warning: Could not update plan.json: {e}")
            else:
                print(f"{broker} order failed: {order_out}")
                record_broker_result(False, "")

            log_entry = {
                "t": time.strftime("%Y-%m-%d %H:%M"),
                "symbol": symbol,
                "price": price,
                "signal_price": signal_price,
                "rsi": rsi,
                "setups": setups,
                "news_checked": news_ok,
                "plan_created": plan_ok,
                "alerts_added": alerts_ok,
                "budget_done": budget_ok,
                "risk_passed": risk_ok,
                "order_placed": order_ok
            }
        else:
            if ranked:
                print("All top %d signals already have active orders/positions or could not be verified; skipping this cycle."
                      % min(3, len(ranked)))
                log_entry = {"t": time.strftime("%Y-%m-%d %H:%M"), "status": "top_signals_unavailable",
                             "skipped": skipped}
            else:
                print("No signals found")
                log_entry = {"t": time.strftime("%Y-%m-%d %H:%M"), "status": "no_signals"}

        os.makedirs("trader/state", exist_ok=True)
        with open("trader/state/auto.json", "a") as f:
            f.write(json.dumps(log_entry) + "\n")

        time.sleep(MANAGE_INTERVAL)


if __name__ == "__main__":
    main()
