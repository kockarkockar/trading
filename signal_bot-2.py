#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Bybit USDC‑perp signal bot for monitoring the top ten cryptocurrencies by market capitalisation.

This script implements a trading strategy that combines a liquidity sweep with an
Ichimoku Tenkan trigger. It monitors high‑timeframe (4H) market bias and low‑timeframe
(15m) price action to generate entry signals. When conditions are met, the bot
computes order size, stop‑loss, and take‑profit targets, then sends a
notification via Telegram. The script requires only the standard library and
`requests` for HTTP. Environment variables `TELEGRAM_BOT_TOKEN` and
`TELEGRAM_CHAT_ID` must be defined when running the script. To avoid duplicate
notifications for the same price level, it persists state to a JSON file.

Configuration parameters near the top of the file allow you to adjust risk,
leverage, ATR multipliers, and other tuning knobs without touching the core
logic. For deployment via GitHub Actions or cron, ensure `requests` is
installed, set the environment variables, and schedule the script at an
interval suitable for 15‑minute triggers (five minutes is typical). For
additional context on the algorithm, see the README in the repository or
comments in this script.
"""

import os
import time
import math
import json
import pathlib
import sys
from datetime import datetime, timezone
import requests

###############################################################################
# User configuration
###############################################################################
# Total capital available in the account (USDC). Used to compute position size.
EQUITY_USDC = 90.0

# Percentage of capital risked per trade. Typical values range 1–2%.
RISK_PCT = 1.0

# Leverage used on the exchange. Only used for margin calculation; the bot
# calculates notional / leverage to estimate margin requirements.
LEVERAGE = 10

# Number of 15‑minute candles to look back when detecting a liquidity sweep.
LOOKBACK_SWEEP = 20

# ATR multiplier used in stop‑loss calculation. The larger the value, the more
# breathing room is given beyond the swing high/low; the bot uses the worse
# (i.e. further) of the swing level and ATR‑based stop.
ATR_MULT_STOP = 1.2

# If True, notifications are only sent once per symbol per unique entry price.
# Prevents repeated alerts if the same signal appears again at the same level.
SEND_ONLY_ON_NEW = True

# High‑timeframe and low‑timeframe intervals for bias and trigger detection.
# Note: these are Bybit interval codes; "240" means 240 minutes (4 hours).
HTF = "240"  # High‑timeframe (4H)
LTF = "15"   # Low‑timeframe (15m)

# Fallback list of USDC perpetual symbols to monitor if API requests fail.
FALLBACK_COINS = [
    "BTCUSDC", "ETHUSDC", "SOLUSDC", "XRPUSDC", "ADAUSDC",
    "BNBUSDC", "LINKUSDC", "DOGEUSDC", "TONUSDC", "TRXUSDC"
]

# Path to the state file used for deduplication. Placed adjacent to this script.
STATE_FILE = str(pathlib.Path(__file__).with_suffix(".state.json"))

###############################################################################
# Helper functions
###############################################################################

def http_get(url, params=None, timeout=15):
    """Perform an HTTP GET request and return JSON content."""
    r = requests.get(url, params=params, timeout=timeout,
                     headers={"User-Agent": "lstr-bot/1.0"})
    r.raise_for_status()
    return r.json()


def get_top10_symbols_bybit_usdc():
    """
    Derive the top ten USDC perpetual futures symbols from market data.

    1. Query CoinGecko for the top 15 coins by market cap.
    2. Append "USDC" to each ticker to form a derivative symbol.
    3. Fetch Bybit instrument info for linear USDC contracts and intersect the
       available symbols with our list.
    4. Return up to ten symbols. If anything fails, fall back to a hardcoded
       list.
    """
    try:
        cg = http_get(
            "https://api.coingecko.com/api/v3/coins/markets",
            params={"vs_currency": "usd", "order": "market_cap_desc",
                    "per_page": 15, "page": 1, "sparkline": "false"}
        )
        top_tickers = [x["symbol"].upper() for x in cg if "symbol" in x][:15]
    except Exception:
        top_tickers = []

    try:
        info = http_get(
            "https://api.bybit.com/v5/market/instruments-info",
            params={"category": "linear", "settleCoin": "USDC", "status": "Trading"}
        )
        symbols_bybit = {
            inst.get("symbol")
            for inst in info.get("result", {}).get("list", [])
            if inst.get("symbol") and inst["symbol"].endswith("USDC")
        }
    except Exception:
        return FALLBACK_COINS[:10]

    derived = []
    if top_tickers:
        for tk in top_tickers:
            sym = f"{tk}USDC"
            if sym in symbols_bybit:
                derived.append(sym)
            if len(derived) >= 10:
                break

    if not derived:
        derived = [s for s in FALLBACK_COINS if s in symbols_bybit][:10] or FALLBACK_COINS[:10]
    return derived


def get_ohlcv_bybit(symbol, interval, limit=300):
    """
    Fetch OHLCV data from Bybit for a given symbol and interval.

    Bybit's kline API returns a list of records in no guaranteed order,
    so we sort them chronologically by timestamp. Each record is mapped
    to a dictionary with numeric values for convenience.
    """
    j = http_get(
        "https://api.bybit.com/v5/market/kline",
        params={"category": "linear", "symbol": symbol, "interval": interval, "limit": limit}
    )
    rows = j.get("result", {}).get("list", [])
    ohlc = []
    for row in rows:
        ts, o, h, l, c, vol, _ = row[:7]
        ohlc.append({
            "ts": int(ts),
            "open": float(o), "high": float(h), "low": float(l), "close": float(c),
            "volume": float(vol)
        })
    ohlc.sort(key=lambda x: x["ts"])
    return ohlc


def sma(arr, n):
    """Compute a simple moving average over period n."""
    out = [math.nan] * len(arr)
    total = 0.0
    for i, v in enumerate(arr):
        total += v
        if i >= n:
            total -= arr[i - n]
        if i >= n - 1:
            out[i] = total / n
    return out


def atr(high, low, close, n=14):
    """Compute the Average True Range (ATR) over period n."""
    tr = [math.nan] * len(close)
    for i in range(len(close)):
        if i == 0:
            tr[i] = high[i] - low[i]
        else:
            tr[i] = max(high[i] - low[i], abs(high[i] - close[i - 1]), abs(low[i] - close[i - 1]))
    return sma(tr, n)


def rolling_min(arr, n):
    """Efficient rolling minimum over a window of size n using a deque."""
    out = [math.nan] * len(arr)
    from collections import deque
    dq = deque()
    for i, v in enumerate(arr):
        while dq and dq[-1][0] >= v:
            dq.pop()
        dq.append((v, i))
        while dq and dq[0][1] <= i - n:
            dq.popleft()
        out[i] = dq[0][0] if i >= n - 1 else math.nan
    return out


def rolling_max(arr, n):
    """Efficient rolling maximum over a window of size n using a deque."""
    out = [math.nan] * len(arr)
    from collections import deque
    dq = deque()
    for i, v in enumerate(arr):
        while dq and dq[-1][0] <= v:
            dq.pop()
        dq.append((v, i))
        while dq and dq[0][1] <= i - n:
            dq.popleft()
        out[i] = dq[0][0] if i >= n - 1 else math.nan
    return out


def ichimoku(high, low, close, tenkan=9, kijun=26, senkou_b=52):
    """
    Compute Ichimoku components for arrays of high, low, and close prices.

    The Tenkan-sen (conversion line) and Kijun-sen (base line) are
    calculated as the average of the highest high and lowest low over
    their respective windows. Span A and Span B are similarly derived
    but represent the leading spans of the Ichimoku cloud; in this
    implementation, we compute the current values without the forward
    shift.
    """
    tenkan_sen = [(rolling_max(high, tenkan)[i] + rolling_min(low, tenkan)[i]) / 2.0 for i in range(len(high))]
    kijun_sen = [(rolling_max(high, kijun)[i] + rolling_min(low, kijun)[i]) / 2.0 for i in range(len(high))]
    span_b = [(rolling_max(high, senkou_b)[i] + rolling_min(low, senkou_b)[i]) / 2.0 for i in range(len(high))]
    span_a = [
        (tenkan_sen[i] + kijun_sen[i]) / 2.0
        if not math.isnan(tenkan_sen[i]) and not math.isnan(kijun_sen[i]) else math.nan
        for i in range(len(high))
    ]
    return tenkan_sen, kijun_sen, span_a, span_b


def last(arr):
    """Return the last element of an array or NaN if empty."""
    return arr[-1] if arr else math.nan


def detect_signal(symbol, equity_usdc, risk_pct, leverage):
    """
    Detect trading signals based on high‑timeframe and low‑timeframe conditions.

    The algorithm first computes an Ichimoku bias on the 4‑hour timeframe:
    bullish when price is above the Kumo and Tenkan is above Kijun, bearish
    when below. Then it looks for a liquidity sweep on the 15‑minute
    timeframe: a new low below the recent minimum (for longs) or a new high
    above the recent maximum (for shorts), coupled with a Tenkan trigger
    and alignment of Tenkan and Kijun. If conditions align, it calculates
    entry, stop, take‑profit, and sizing metrics. Returns a dict of signal
    details or None if no signal.
    """
    # Fetch OHLC data for both timeframes
    ohlc_htf = get_ohlcv_bybit(symbol, HTF, limit=300)
    ohlc_ltf = get_ohlcv_bybit(symbol, LTF, limit=300)
    if len(ohlc_htf) < 60 or len(ohlc_ltf) < 60:
        return None

    h4 = [x["high"] for x in ohlc_htf]
    l4 = [x["low"] for x in ohlc_htf]
    c4 = [x["close"] for x in ohlc_htf]
    h15 = [x["high"] for x in ohlc_ltf]
    l15 = [x["low"] for x in ohlc_ltf]
    c15 = [x["close"] for x in ohlc_ltf]

    # Ichimoku calculations on both timeframes
    tenkan4, kijun4, spanA4, spanB4 = ichimoku(h4, l4, c4)
    tenkan15, kijun15, spanA15, spanB15 = ichimoku(h15, l15, c15)

    # Determine bias on HTF: price relative to current Kumo and Tenkan/Kijun relationship
    kumo_top4 = last([max(a, b) if not math.isnan(a) and not math.isnan(b) else math.nan for a, b in zip(spanA4, spanB4)])
    kumo_bot4 = last([min(a, b) if not math.isnan(a) and not math.isnan(b) else math.nan for a, b in zip(spanA4, spanB4)])
    close4 = last(c4)
    t4 = last(tenkan4)
    k4 = last(kijun4)

    long_bias = (not math.isnan(kumo_top4) and close4 > kumo_top4 and
                 not math.isnan(t4) and not math.isnan(k4) and t4 > k4)
    short_bias = (not math.isnan(kumo_bot4) and close4 < kumo_bot4 and
                  not math.isnan(t4) and not math.isnan(k4) and t4 < k4)

    # Sweep detection on LTF: compare the last candle to the extrema of previous candles
    min_prev = min(l15[-(LOOKBACK_SWEEP + 1):-1])
    max_prev = max(h15[-(LOOKBACK_SWEEP + 1):-1])
    last_low = l15[-1]
    last_high = h15[-1]
    last_close = c15[-1]
    t15 = last(tenkan15)
    k15 = last(kijun15)

    long_trigger = (
        last_low < min_prev and
        not math.isnan(t15) and last_close > t15 and
        not math.isnan(k15) and t15 > k15
    )
    short_trigger = (
        last_high > max_prev and
        not math.isnan(t15) and last_close < t15 and
        not math.isnan(k15) and t15 < k15
    )

    # Decide on direction based on bias and trigger alignment
    direction = None
    if long_bias and long_trigger:
        direction = "LONG"
    elif short_bias and short_trigger:
        direction = "SHORT"
    else:
        return None

    # ATR and levels on LTF for stop and targets
    atr14 = atr(h15, l15, c15, n=14)
    last_atr = last(atr14)
    entry = last_close

    if direction == "LONG":
        swing_sl = last_low
        atr_sl = entry - (last_atr * ATR_MULT_STOP if not math.isnan(last_atr) else 0.0)
        stop = min(swing_sl, atr_sl) if not math.isnan(last_atr) else swing_sl
        risk_per_unit = abs(entry - stop)
        if risk_per_unit <= 0:
            return None
        tp1 = entry + 2.0 * risk_per_unit
        tp2 = entry + 3.0 * risk_per_unit
    else:
        swing_sl = last_high
        atr_sl = entry + (last_atr * ATR_MULT_STOP if not math.isnan(last_atr) else 0.0)
        stop = max(swing_sl, atr_sl) if not math.isnan(last_atr) else swing_sl
        risk_per_unit = abs(entry - stop)
        if risk_per_unit <= 0:
            return None
        tp1 = entry - 2.0 * risk_per_unit
        tp2 = entry - 3.0 * risk_per_unit

    # Position sizing and risk metrics
    risk_usdc = equity_usdc * (risk_pct / 100.0)
    qty = risk_usdc / risk_per_unit
    qty = float(f"{qty:.4f}")
    notional = qty * entry
    margin = notional / float(leverage)
    rr = abs((tp1 - entry) / (entry - stop)) if entry != stop else float('nan')
    pnl_tp1 = qty * abs(tp1 - entry)
    pnl_tp2 = qty * abs(tp2 - entry)

    return {
        "symbol": symbol,
        "direction": direction,
        "entry": entry,
        "stop": stop,
        "tp1": tp1,
        "tp2": tp2,
        "qty": qty,
        "notional": notional,
        "margin": margin,
        "risk_usdc": risk_usdc,
        "risk_per_unit": risk_per_unit,
        "rr_min": rr,
        "pnl_tp1": pnl_tp1,
        "pnl_tp2": pnl_tp2,
        "htf": {
            "close": close4,
            "tenkan": t4,
            "kijun": k4,
            "kumo_top": kumo_top4,
            "kumo_bot": kumo_bot4
        },
        "ltf": {
            "tenkan": t15,
            "kijun": k15,
            "atr14": last_atr,
            "sweep_lookback": LOOKBACK_SWEEP
        },
        "ts": int(time.time() * 1000)
    }


def fmt_price(x):
    """Format a price with precision depending on magnitude."""
    if x >= 100:
        return f"{x:.2f}"
    elif x >= 1:
        return f"{x:.4f}"
    else:
        return f"{x:.6f}"


def telegram_send(text):
    """
    Send a notification to a Telegram chat using the bot token and chat ID
    defined in the environment. If either variable is missing, prints a
    warning to stdout and skips sending.
    """
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        print("TELEGRAM_BOT_TOKEN/CHAT_ID nejsou nastaveny – přeskočeno.")
        return
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = {"chat_id": chat_id, "text": text, "parse_mode": "Markdown"}
    try:
        requests.post(url, json=payload, timeout=10)
    except Exception as e:
        print("Telegram error:", e)


def load_state():
    """Load the bot's state from disk. Returns a dictionary."""
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_state(st):
    """Persist the bot's state to disk."""
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(st, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print("Chyba ukládání state:", e)


def signal_key(sig):
    """Build a deduplication key from symbol, direction, and entry price."""
    e = float(f"{sig['entry']:.4f}")
    return f"{sig['symbol']}|{sig['direction']}|{e}"


def build_message(sig):
    """
    Construct a human‑readable message summarising the trade idea.

    Includes entry, stop, take‑profit targets, size, risk, margin, R:R,
    and projected P&L for the defined targets. Uses Markdown formatting
    compatible with Telegram.
    """
    s = sig
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    line1 = f"*{s['symbol']}* | *{s['direction']}* | {now}"
    line2 = f"Vstup: `{fmt_price(s['entry'])}` | SL: `{fmt_price(s['stop'])}` | TP1: `{fmt_price(s['tp1'])}`, TP2: `{fmt_price(s['tp2'])}`"
    line3 = f"Qty: `{s['qty']}` | Notional ≈ `{fmt_price(s['notional'])}` USDC | Margin (@{LEVERAGE}×) ≈ `{fmt_price(s['margin'])}` USDC"
    line4 = f"Risk: `{fmt_price(s['risk_usdc'])}` USDC ({RISK_PCT:.2f} %) | R:R ≈ `{s['rr_min']:.2f}`"
    line5 = f"P&L TP1 ≈ `{fmt_price(s['pnl_tp1'])}` USDC | P&L TP2 ≈ `{fmt_price(s['pnl_tp2'])}` USDC"
    line6 = "_Pravidla: OCO (TP/SL), reduce‑only, trigger=Mark Price, Cross (pokud nepoužíváš Isolated). Po TP1 posuň SL na BE._"
    return "\n".join([line1, line2, line3, line4, line5, "", line6])


def main():
    """Entry point for the bot. Evaluates signals and sends notifications."""
    try:
        symbols = get_top10_symbols_bybit_usdc()
    except Exception as e:
        print("Selhal výběr top‑10, použit fallback:", e)
        symbols = FALLBACK_COINS[:10]

    state = load_state()
    any_signal = False

    for sym in symbols:
        try:
            sig = detect_signal(sym, EQUITY_USDC, RISK_PCT, LEVERAGE)
        except Exception as e:
            print(f"[{sym}] Chyba detekce:", e)
            continue
        if not sig:
            continue
        key = signal_key(sig)
        if SEND_ONLY_ON_NEW:
            sent_keys = state.get("sent", [])
            if key in sent_keys:
                continue
            telegram_send(build_message(sig))
            sent_keys.append(key)
            state["sent"] = sent_keys
            any_signal = True
        else:
            telegram_send(build_message(sig))
            any_signal = True

    if any_signal:
        save_state(state)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print("Fatální chyba:", e)
        sys.exit(1)