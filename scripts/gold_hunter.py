#!/usr/bin/env python3
"""Gold Hunter: confirmed XAU/USD signal monitor; no exchange orders."""
import json
import math
import os
import sys
import urllib.request
from datetime import datetime, timezone

BASE = "https://xaus.com/api/v1"
TIMEOUT = 20
STATE_FILE = ".gold_hunter_state.json"

def get_json(url):
    req = urllib.request.Request(url, headers={"User-Agent": "GoldHunterBot/1.0"})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as response:
        return json.loads(response.read().decode("utf-8"))

def require_fresh(payload, label, max_age=1800):
    state = payload.get("data_state") or {}
    if state.get("status") != "fresh":
        raise RuntimeError(f"{label} feed is not fresh: {state.get('status')}")
    updated = payload.get("updated_at")
    if not updated:
        raise RuntimeError(f"{label} feed has no updated_at timestamp")
    stamp = datetime.fromisoformat(updated.replace("Z", "+00:00"))
    age = (datetime.now(timezone.utc) - stamp).total_seconds()
    if age < -60 or age > max_age:
        raise RuntimeError(f"{label} response timestamp is outside freshness limit ({age:.0f}s)")
    return state

def candles(interval, period):
    data = get_json(f"{BASE}/chart?symbol=xau&range={period}&interval={interval}")
    state = data.get("data_state") or {}
    if state.get("status") != "fresh":
        raise RuntimeError(f"{interval} candles feed is not fresh: {state.get('status')}")
    out = []
    for p in data.get("points") or []:
        try:
            item = {k: float(p[k]) for k in ("o", "h", "l", "c")}
            item["t"] = int(p["t"])
            if all(math.isfinite(v) for v in item.values()):
                out.append(item)
        except (KeyError, TypeError, ValueError):
            continue
    out.sort(key=lambda x: x["t"])
    if len(out) < 60:
        raise RuntimeError(f"Not enough {interval} candles: {len(out)}")
    now_ts = datetime.now(timezone.utc).timestamp()
    max_age = 7200 if interval == "1h" else 3600
    latest_age = now_ts - out[-1]["t"]
    if latest_age < -300 or latest_age > max_age:
        raise RuntimeError(f"{interval} latest candle is outside freshness limit ({latest_age:.0f}s old)")
    return out

def aggregate_4h(hourly):
    groups = {}
    for c in hourly:
        bucket = (c["t"] // 14400) * 14400
        groups.setdefault(bucket, []).append(c)
    out = []
    for t, group in sorted(groups.items()):
        group.sort(key=lambda x: x["t"])
        if len(group) == 4 and group[-1]["t"] - group[0]["t"] == 10800:
            out.append({"t": t, "o": group[0]["o"],
                        "h": max(x["h"] for x in group),
                        "l": min(x["l"] for x in group), "c": group[-1]["c"]})
    if len(out) < 55:
        raise RuntimeError(f"Not enough complete 4H candles: {len(out)}")
    return out

def ema(values, period):
    if len(values) < period:
        raise RuntimeError("Insufficient values for EMA")
    alpha = 2 / (period + 1)
    value = sum(values[:period]) / period
    for x in values[period:]:
        value = alpha * x + (1 - alpha) * value
    return value

def rsi(values, period=14):
    changes = [values[i] - values[i-1] for i in range(1, len(values))]
    recent = changes[-period:]
    gains = sum(max(x, 0) for x in recent) / period
    losses = sum(max(-x, 0) for x in recent) / period
    if losses == 0:
        return 100.0
    return 100 - (100 / (1 + gains / losses))

def atr(bars, period=14):
    trs = []
    for i in range(1, len(bars)):
        cur, prev = bars[i], bars[i-1]
        trs.append(max(cur["h"]-cur["l"], abs(cur["h"]-prev["c"]), abs(cur["l"]-prev["c"])))
    return sum(trs[-period:]) / period

def square_post(text):
    key = os.environ.get("BINANCE_SQUARE_OPENAPI_KEY", "").strip()
    if not key:
        raise RuntimeError("BINANCE_SQUARE_OPENAPI_KEY secret is missing")
    body = json.dumps({"contentType": 1, "bodyTextOnly": text}).encode()
    req = urllib.request.Request(
        "https://www.binance.com/bapi/composite/v1/public/pgc/openApi/content/add",
        data=body, method="POST",
        headers={"X-Square-OpenAPI-Key": key, "Content-Type": "application/json",
                 "clienttype": "binanceSkill"})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as response:
        result = json.loads(response.read().decode("utf-8"))
    if result.get("code") != "000000":
        raise RuntimeError(f"Binance Square API error {result.get('code')}: {result.get('message')}")
    data = result.get("data") or {}
    print("SQUARE_POST_SUCCESS", data.get("id", "ID unavailable"))
    if data.get("id"):
        print("POST_URL", "https://www.binance.com/square/post/" + str(data["id"]))

def load_state():
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {"last_posted_direction": None}

def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f)

def main():
    spot = get_json(f"{BASE}/spot?compact=1")
    require_fresh(spot, "spot", 300)
    price = float(spot["spot_usd_oz"])
    if not math.isfinite(price) or not 500 <= price <= 50000:
        raise RuntimeError("Spot price outside safety bounds")

    h1 = candles("1h", "3mo")
    raw15 = candles("15m", "5d")
    now_ts = datetime.now(timezone.utc).timestamp()
    # Ignore the still-forming 15-minute candle; use closed candles only.
    m15 = [c for c in raw15 if c["t"] + 900 <= now_ts]
    if len(m15) < 60:
        raise RuntimeError("Not enough completed 15M candles")
    h4 = aggregate_4h(h1)
    c4 = [x["c"] for x in h4]
    trend_up = ema(c4, 20) > ema(c4, 50)
    trend_down = ema(c4, 20) < ema(c4, 50)

    def signal_at(i):
        bars = m15[:i+1]
        closes = [x["c"] for x in bars]
        fast, slow = ema(closes, 20), ema(closes, 50)
        momentum = rsi(closes)
        if trend_up and fast > slow and bars[-1]["c"] > fast and 50 <= momentum <= 68:
            stop = min(x["l"] for x in bars[-12:]) - 0.15 * atr(bars)
            return "BUY", stop, momentum, fast, slow
        if trend_down and fast < slow and bars[-1]["c"] < fast and 32 <= momentum <= 50:
            stop = max(x["h"] for x in bars[-12:]) + 0.15 * atr(bars)
            return "SELL", stop, momentum, fast, slow
        return None

    # Require the same direction on the last two fully closed 15M candles.
    first = signal_at(len(m15)-2)
    second = signal_at(len(m15)-1)
    print(f"GOLD / XAUUSD spot: ${price:.2f}/oz")
    print(f"4H trend: {'BULLISH' if trend_up else 'BEARISH' if trend_down else 'NEUTRAL'}")
    print(f"Latest completed 15M candle: {datetime.fromtimestamp(m15[-1]['t'], timezone.utc).isoformat()}")
    print("Feed freshness checks: PASSED")

    if not first or not second or first[0] != second[0]:
        save_state({"last_posted_direction": None})
        print("WAIT: no signal confirmed on two consecutive closed 15M candles. Nothing posted.")
        return

    direction, stop, momentum, fast15, slow15 = second
    risk = abs(price - stop)
    risk_pct = risk / price * 100
    if risk <= 0 or risk_pct < 0.10 or risk_pct > 1.50:
        save_state({"last_posted_direction": None})
        print(f"NO TRADE: stop distance outside safety band ({risk_pct:.2f}%).")
        return

    state = load_state()
    if state.get("last_posted_direction") == direction:
        print(f"CONFIRMED {direction}, but already posted this direction. Duplicate blocked.")
        return

    target = price + 2*risk if direction == "BUY" else price - 2*risk
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    trend_label = "Bullish" if trend_up else "Bearish"
    message = (
        f"🥇 GOLD HUNTER | GOLD (XAU/USD)\n"
        f"CONFIRMED SIGNAL: {direction}\n"
        f"Entry: {price:.2f} USD/oz (spot reference)\n"
        f"Stop Loss (SL): {stop:.2f}\n"
        f"Take Profit (TP): {target:.2f}\n"
        f"Risk/Reward: 1:2\n"
        f"Trend filter: 4H {trend_label}\n"
        f"Confirmation: 2 consecutive closed 15M candles\n"
        f"15M EMA20/EMA50: {fast15:.2f}/{slow15:.2f} | RSI14: {momentum:.1f}\n"
        f"Signal time: {now}\n\n"
        "Gold market analysis only. Entry is an indicative XAU/USD spot reference, not a broker execution quote. "
        "Check spread and your broker chart before acting. Risk is not guaranteed.\n"
        "#Gold #XAUUSD #GoldTrading #GoldSignal"
    )
    print("\nSIGNAL PREVIEW\n" + message)
    if os.environ.get("POST_TO_SQUARE", "false").lower() != "true":
        print("SAFE MODE: preview only; no Square post sent.")
        return
    square_post(message)
    save_state({"last_posted_direction": direction, "last_posted_candle": m15[-1]["t"]})

if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"SAFE STOP: {exc}", file=sys.stderr)
        sys.exit(1)
