#!/usr/bin/env python3
"""Nifty 50 intraday regime gate for long entries.

Fetches ^NSEI 5-minute intraday bars and computes Nifty's intraday % change,
20 EMA slope, and session VWAP. Blocks long entries when Nifty 50 is below its
intraday VWAP AND down more than -0.40% on the day (BEAR_REGIME). Requires
every long candidate's intraday % gain to outperform Nifty 50's intraday %
change by at least +0.3% (relative-strength leaders only).

Standard library only. Uses Yahoo Finance v8 chart endpoint (unofficial, can lag).

    python3 regime.py                          # print regime + Nifty stats
    python3 regime.py --symbol RELIANCE.NS     # also check relative strength vs Nifty
"""

import argparse
import datetime
import json
import math
import sys
import time
import urllib.error
import urllib.request

UA = "Mozilla/5.0 (compatible; day-trader-skill/2.0; +https://github.com/Jakeschincariol/day-trader-skill)"
NIFTY_SYMBOL = "^NSEI"
BEAR_REGIME_PCT = -0.40   # block longs when Nifty is below VWAP and down more than this
RELATIVE_STRENGTH_PCT = 0.30  # stock must beat Nifty by at least this much
EMA_PERIOD = 20


def http_get(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def fetch_nifty_bars(range_="1d", interval="5m"):
    """Fetch ^NSEI intraday bars from Yahoo Finance v8 chart endpoint."""
    path = "/v8/finance/chart/%s?range=%s&interval=%s" % (NIFTY_SYMBOL, range_, interval)
    url = "https://query1.finance.yahoo.com" + path
    text = http_get(url)
    doc = json.loads(text)
    res = doc["chart"]["result"][0]
    meta = res.get("meta") or {}
    q = ((res.get("indicators") or {}).get("quote") or [{}])[0] or {}
    ts = res.get("timestamp") or []
    c = q.get("close") or []
    v = q.get("volume") or []
    bars = []
    for i, t in enumerate(ts):
        close = c[i] if i < len(c) else None
        vol = v[i] if i < len(v) else None
        if close is None:
            continue
        bars.append({"t": t, "c": float(close), "v": float(vol or 0)})
    return bars, meta


def ema(values, period):
    """Exponential moving average (oldest first). Returns list aligned to values."""
    if not values:
        return []
    k = 2.0 / (period + 1.0)
    out = [float(values[0])]
    for v in values[1:]:
        out.append(out[-1] * (1 - k) + v * k)
    return out


def vwap(bars):
    """Session VWAP from 5-minute bars (typical price * volume / volume)."""
    tp_vol = 0.0
    vol = 0.0
    for b in bars:
        tp = b["c"]  # use close as typical price proxy for 5m bars
        tp_vol += tp * b["v"]
        vol += b["v"]
    return tp_vol / vol if vol > 0 else None


def regime(bars, meta):
    """Compute Nifty 50 intraday regime.

    Returns a dict with: pct_chg, vwap, above_vwap, ema20_slope, regime
    where regime is one of "BEAR_REGIME", "BULL_REGIME", "NEUTRAL".
    """
    if not bars:
        return {"regime": "UNKNOWN", "pct_chg": 0.0, "vwap": None, "above_vwap": None,
                "ema20_slope": 0.0, "bars": 0}
    closes = [b["c"] for b in bars]
    last = closes[-1]
    prev_close = meta.get("chartPreviousClose") or meta.get("previousClose") or closes[0]
    try:
        prev_close = float(prev_close)
    except (TypeError, ValueError):
        prev_close = closes[0]
    pct_chg = (last / prev_close - 1) * 100.0
    v = vwap(bars)
    above_vwap = (last > v) if v is not None else None
    ema20 = ema(closes, EMA_PERIOD)
    ema20_slope = 0.0
    if len(ema20) >= 2:
        ema20_slope = (ema20[-1] / ema20[-2] - 1) * 100.0
    if above_vwap is False and pct_chg <= BEAR_REGIME_PCT:
        reg = "BEAR_REGIME"
    elif above_vwap is True and pct_chg >= 0.0:
        reg = "BULL_REGIME"
    else:
        reg = "NEUTRAL"
    return {"regime": reg, "pct_chg": round(pct_chg, 2), "vwap": round(v, 2) if v else None,
            "above_vwap": above_vwap, "ema20_slope": round(ema20_slope, 4), "bars": len(bars)}


def passes_relative_strength(stock_pct_chg, nifty_pct_chg):
    """True if the stock outperforms Nifty by at least RELATIVE_STRENGTH_PCT."""
    return (stock_pct_chg - nifty_pct_chg) >= RELATIVE_STRENGTH_PCT


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--symbol", help="also check this symbol's relative strength vs Nifty")
    ap.add_argument("--stock-pct", type=float, help="intraday % change of --symbol (for relative strength)")
    args = ap.parse_args(argv)

    bars, meta = fetch_nifty_bars()
    reg = regime(bars, meta)
    print("Nifty 50 intraday regime: %s" % reg["regime"])
    print("  intraday % change: %+.2f%%" % reg["pct_chg"])
    print("  session VWAP: %s" % (reg["vwap"] if reg["vwap"] is not None else "n/a"))
    print("  above VWAP: %s" % reg["above_vwap"])
    print("  20 EMA slope: %+.4f%%" % reg["ema20_slope"])
    print("  bars: %d" % reg["bars"])

    if args.symbol and args.stock_pct is not None:
        ok = passes_relative_strength(args.stock_pct, reg["pct_chg"])
        print("  %s: %+.2f%% vs Nifty %+.2f%% -> relative strength %s" % (
            args.symbol, args.stock_pct, reg["pct_chg"], "PASS" if ok else "FAIL"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
