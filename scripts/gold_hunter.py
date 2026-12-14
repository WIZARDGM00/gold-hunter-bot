#!/usr/bin/env python3
"""Gold Hunter: read-only XAU/USD signal generator; Square posting is opt-in."""
import json
import math
import os
import sys
import urllib.request
from datetime import datetime, timezone

BASE = "https://xaus.com/api/v1"
TIMEOUT = 20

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
    pts = data.get("points") or []
    out = []
    for p in pts:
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
    # Chart responses may omit updated_at; validate freshness using the
    # timestamp of the newest candle instead. Candle timestamps are Unix seconds.
    latest_age = datetime.now(timezone.utc).timestamp() - out[-1]["t"]
    max_age = 7200 if interval == "1h" else 3600
    if latest_age < -300 or latest_age > max_age:
        raise RuntimeError(
            f"{interval} latest candle is outside freshness limit ({latest_age:.0f}s old)"
        )
    return out

def aggregate_4h(hourly):
    groups = {}
    for c in hourly:
        bucket = (c["t"] // 14400) * 14400
        groups.setdefault(bucket, []).append(c)
    out = []
    for t, group in sorted(groups.items()):
        group.sort(key=lambda x: x["t"])
        # Only accept complete four-hour UTC buckets.
        if len(group) != 4 or group[-1]["t"] - group[0]["t"] != 10800:
            continue
        out.append({
            "t": t, "o": group[0]["o"],
            "h": max(x["h"] for x in group),
            "l": min(x["l"] for x in group),
            "c": group[-1]["c"],
        })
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
    rs = gains / losses
    return 100 - (100 / (1 + rs))

def atr(bars, period=14):
    trs = []
    for i in range(1, len(bars)):
        cur, prev = bars[i], bars[i-1]
        trs.append(max(cur["h"]-cur["l"], abs(cur["h"]-prev["c"]), abs(cur["l"]-prev["c"])))
    return sum(trs[-period:]) / period

def square_post(text):
    key = os.environ.get("BINANCE_SQUARE_OPENAPI_KEY", "").strip()
    if not key:
        raise RuntimeError("POST_TO_SQUARE=true but BINANCE_SQUARE_OPENAPI_KEY secret is missing")
    body = json.dumps({"contentType": 1, "bodyTextOnly": text}).encode()
    req = urllib.request.Request(
        "https://www.binance.com/bapi/composite/v1/public/pgc/openApi/content/add",
        data=body, method="POST",
        headers={
            "X-Square-OpenAPI-Key": key,
            "Content-Type": "application/json",
            "clienttype": "binanceSkill",
        },
    )
    with urllib.request.urlopen(req, timeout=TIMEOUT) as response:
        result = json.loads(response.read().decode("utf-8"))
    if result.get("code") != "000000":
        raise RuntimeError(f"Binance Square API error {result.get('code')}: {result.get('message')}")
    data = result.get("data") or {}
    print("SQUARE_POST_SUCCESS", data.get("id", "ID unavailable"))
    if data.get("id"):
        print("POST_URL", "https://www.binance.com/square/post/" + str(data["id"]))

def main():
    spot = get_json(f"{BASE}/spot?compact=1")
    require_fresh(spot, "spot", 300)
    price = float(spot["spot_usd_oz"])
    if not math.isfinite(price) or not 500 <= price <= 50000:
        raise RuntimeError("Spot price outside safety bounds")

    h1 = candles("1h", "3mo")
    m15 = candles("15m", "5d")
    h4 = aggregate_4h(h1)
    c4 = [x["c"] for x in h4]
    c15 = [x["c"] for x in m15]

    trend_up = ema(c4, 20) > ema(c4, 50)
    trend_down = ema(c4, 20) < ema(c4, 50)
    fast15, slow15 = ema(c15, 20), ema(c15, 50)
    momentum = rsi(c15)
    volatility = atr(m15)
    recent = m15[-12:]
    direction = None
    if trend_up and fast15 > slow15 and price > fast15 and 50 <= momentum <= 68:
        direction = "BUY"
        stop = min(x["l"] for x in recent) - 0.15 * volatility
    elif trend_down and fast15 < slow15 and price < fast15 and 32 <= momentum <= 50:
        direction = "SELL"
        stop = max(x["h"] for x in recent) + 0.15 * volatility

    print(f"XAU/USD spot: ${price:.2f}/oz")
    print(f"4H trend: {'BULLISH' if trend_up else 'BEARISH' if trend_down else 'NEUTRAL'}")
    print(f"15M EMA20/50: {fast15:.2f}/{slow15:.2f} | RSI14: {momentum:.1f}")
    print("Feed freshness checks: PASSED")

    if not direction:
        print("NO TRADE: strategy conditions are not aligned. Nothing will be posted.")
        return

    risk = abs(price - stop)
    risk_pct = risk / price * 100
    if risk <= 0 or risk_pct < 0.10 or risk_pct > 1.50:
        print(f"NO TRADE: stop distance outside safety band ({risk_pct:.2f}%).")
        return

    target = price + 2*risk if direction == "BUY" else price - 2*risk
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    message = (
        f"🥇 GOLD HUNTER | XAU/USD\n"
        f"Signal: {direction}\n"
        f"Entry reference: {price:.2f}\n"
        f"Stop Loss: {stop:.2f}\n"
        f"Take Profit (1:2 RR): {target:.2f}\n"
        f"4H trend: {'Bullish' if trend_up else 'Bearish'} | 15M RSI: {momentum:.1f}\n"
        f"Updated: {now}\n\n"
        "Educational technical-analysis setup only; indicative spot reference, not a broker execution quote. "
        "Wait for your broker chart confirmation and manage risk. No trade is guaranteed. "
        "#Gold #XAUUSD #Trading"
    )
    print("\nSIGNAL PREVIEW\n" + message)
    if os.environ.get("POST_TO_SQUARE", "false").lower() == "true":
        square_post(message)
    else:
        print("SAFE MODE: POST_TO_SQUARE is not true. Preview only; no Square post sent.")

if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"SAFE STOP: {exc}", file=sys.stderr)
        sys.exit(1)
