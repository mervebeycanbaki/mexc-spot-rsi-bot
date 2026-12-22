
#!/usr/bin/env python3
"""MEXC Spot RSI scanner - Regular and Hidden Bullish only."""
from __future__ import annotations

import json
import logging
import os
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import requests

BASE_URL = "https://api.mexc.com"
CONFIG = json.loads(
    Path(__file__).with_name("config.json").read_text(encoding="utf-8")
)
TZ = ZoneInfo(CONFIG.get("timezone", "Europe/Istanbul"))

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)
LOG = logging.getLogger("mexc_scan")

SESSION = requests.Session()
SESSION.headers.update({"User-Agent": "MEXC-Public-RSI-Scanner/2.0"})

TIMEFRAMES = {
    "5m": 5,
    "15m": 15,
    "30m": 30,
    "1h": 60,
}


def safe_float(value, default=0.0):
    try:
        number = float(value)
        if pd.notna(number) and abs(number) != float("inf"):
            return number
    except (TypeError, ValueError):
        pass
    return default


def api_get(path, params=None):
    delay = float(CONFIG.get("api_delay_seconds", 0.05))
    timeout = float(CONFIG.get("request_timeout_seconds", 15))

    for attempt in range(5):
        try:
            response = SESSION.get(
                BASE_URL + path,
                params=params,
                timeout=timeout
            )

            if response.status_code in (418, 429):
                wait = min(
                    float(response.headers.get("Retry-After", 2 ** (attempt + 1))),
                    30
                )
                LOG.warning("MEXC limit: %s. Bekleme: %.1f sn",
                            response.status_code, wait)
                time.sleep(wait)
                continue

            response.raise_for_status()
            data = response.json()

            if isinstance(data, dict) and data.get("code") not in (
                None, 0, "0", 200, "200"
            ):
                raise RuntimeError(f"MEXC API hatası: {data}")

            if delay:
                time.sleep(delay)

            return data

        except (requests.RequestException, ValueError) as exc:
            if attempt == 4:
                raise
            wait = min(2 ** attempt, 20)
            LOG.warning("API hatası: %s. %s sn sonra tekrar", exc, wait)
            time.sleep(wait)

    raise RuntimeError(f"MEXC isteği tamamlanamadı: {path}")


def eligible_universe():
    info = api_get("/api/v3/exchangeInfo")
    symbols = info.get("symbols", []) if isinstance(info, dict) else []

    tickers = api_get("/api/v3/ticker/24hr")
    ticker_map = {
        str(item.get("symbol")): item
        for item in tickers
        if isinstance(item, dict)
    }

    threshold = float(CONFIG.get("min_quote_volume_usdt", 500000))
    eligible = []

    stats = {
        "exchange_symbols_total": len(symbols),
        "usdt_pairs": 0,
        "usdt_online": 0,
        "spot_allowed": 0,
        "market_order_supported": 0,
        "ticker_found": 0,
        "over_volume_threshold": 0,
    }

    for item in symbols:
        symbol = str(item.get("symbol", ""))
        quote_asset = str(item.get("quoteAsset", "")).upper()

        is_usdt = (
            quote_asset == "USDT"
            if quote_asset
            else symbol.endswith("USDT")
        )
        if not is_usdt:
            continue

        stats["usdt_pairs"] += 1

        status = str(item.get("status", "")).upper()
        if status not in {"1", "ENABLED", "TRADING"}:
            continue

        stats["usdt_online"] += 1

        if item.get("isSpotTradingAllowed") is False:
            continue

        stats["spot_allowed"] += 1

        order_types = item.get("orderTypes") or ["MARKET"]
        if "MARKET" not in order_types:
            continue

        stats["market_order_supported"] += 1

        ticker = ticker_map.get(symbol)
        if not ticker:
            continue

        stats["ticker_found"] += 1

        price = safe_float(ticker.get("lastPrice"))
        if price <= 0:
            continue

        quote_volume = safe_float(ticker.get("quoteVolume"))

        if quote_volume <= 0:
            quote_volume = safe_float(ticker.get("volume")) * price

        if quote_volume >= threshold:
            eligible.append({
                "symbol": symbol,
                "last_price": price,
                "quote_volume_usdt": quote_volume,
            })

    stats["over_volume_threshold"] = len(eligible)
    eligible.sort(
        key=lambda item: item["quote_volume_usdt"],
        reverse=True
    )

    LOG.info("Piyasa evreni: %s", json.dumps(stats, ensure_ascii=False))
    LOG.info(
        "Hacim eşiği: %.0f USDT | Uygun Spot parite: %d",
        threshold,
        len(eligible)
    )

    return eligible


def candles_to_frame(rows, now_ms):
    values = []

    for row in rows:
        if len(row) < 7:
            continue

        try:
            open_ms = int(row[0])
            close_ms = int(row[6])

            # Açık olan mumları kullanma.
            if close_ms >= now_ms:
                continue

            values.append({
                "open_ms": open_ms,
                "open": float(row[1]),
                "high": float(row[2]),
                "low": float(row[3]),
                "close": float(row[4]),
                "volume": float(row[5]),
                "close_ms": close_ms,
            })

        except (TypeError, ValueError):
            continue

    if not values:
        return pd.DataFrame()

    frame = pd.DataFrame(values)
    frame = frame.drop_duplicates("open_ms").sort_values("open_ms")
    frame["time"] = pd.to_datetime(
        frame["open_ms"], unit="ms", utc=True
    )

    return frame.set_index("time")


def aggregate_candles(frame, target_minutes):
    if frame.empty or target_minutes == 5:
        return frame.copy()

    expected = target_minutes // 5

    result = frame.resample(
        f"{target_minutes}min",
        origin="epoch",
        label="left",
        closed="left"
    ).agg(
        open=("open", "first"),
        high=("high", "max"),
        low=("low", "min"),
        close=("close", "last"),
        volume=("volume", "sum"),
        count=("close", "count"),
    )

    # Eksik 5 dakikalık mumlardan oluşan grupları kullanma.
    return result[result["count"] == expected].drop(columns=["count"])


def calculate_rsi(close, period=14):
    delta = close.diff()
    gain = delta.clip(lower=0)
    loss = -delta.clip(upper=0)

    avg_gain = gain.ewm(
        alpha=1 / period,
        adjust=False,
        min_periods=period
    ).mean()

    avg_loss = loss.ewm(
        alpha=1 / period,
        adjust=False,
        min_periods=period
    ).mean()

    rs = avg_gain / avg_loss.replace(0, float("nan"))
    rsi = 100 - (100 / (1 + rs))

    rsi = rsi.where(avg_loss != 0, 100.0)
    rsi = rsi.where(avg_gain != 0, 0.0)

    return rsi


def find_pivots(values, left, right):
    pivots = []

    for index in range(left, len(values) - right):
        window = values[index-left:index+right+1]
        minimum = min(window)

        if values[index] == minimum and window.index(minimum) == left:
            pivots.append(index)

    return pivots


def detect_bullish_divergence(frame, timeframe):
    if frame.empty:
        return None

    cfg = CONFIG

    left = int(cfg.get("pivot_left", 3))
    right = int(cfg.get("pivot_right", 3))
    period = int(cfg.get("rsi_period", 14))

    min_bars = max(period + left + right + 8, 40)

    if len(frame) < min_bars:
        return None

    frame = frame.copy()
    frame["rsi"] = calculate_rsi(frame["close"].astype(float), period)
    frame = frame.dropna(subset=["rsi"])

    if len(frame) < min_bars - period:
        return None

    lows = frame["low"].astype(float).tolist()
    rsis = frame["rsi"].astype(float).tolist()
    times = frame.index

    pivots = find_pivots(lows, left, right)

    if len(pivots) < 2:
        return None

    old_index = pivots[-2]
    new_index = pivots[-1]

    gap = new_index - old_index
    max_gap = int(cfg.get("max_pivot_gap_bars", 60))

    if gap < 2 or gap > max_gap:
        return None

    old_price = lows[old_index]
    new_price = lows[new_index]

    old_rsi = rsis[old_index]
    new_rsi = rsis[new_index]

    if old_price <= 0:
        return None

    min_price_delta = float(
        cfg.get("min_price_difference_pct", 0.001)
    )
    min_rsi_delta = float(
        cfg.get("min_rsi_difference", 2.0)
    )

    price_change = (new_price / old_price) - 1
    rsi_change = new_rsi - old_rsi

    signal_type = None

    # Regular Bullish:
    # Fiyat daha düşük dip, RSI daha yüksek dip yapar.
    if (
        price_change <= -min_price_delta
        and rsi_change >= min_rsi_delta
    ):
        signal_type = "REGULAR_BULLISH"

    # Hidden Bullish:
    # Fiyat daha yüksek dip, RSI daha düşük dip yapar.
    elif (
        price_change >= min_price_delta
        and rsi_change <= -min_rsi_delta
    ):
        signal_type = "HIDDEN_BULLISH"

    if signal_type is None:
        return None

    # Sinyal yalnızca kapanmış mumlar üzerinden değerlendirilir.
    latest = frame.iloc[-1]
    latest_time = times[-1]

    minutes = TIMEFRAMES[timeframe]
    latest_open_ms = int(latest_time.timestamp() * 1000)

    next_candle_open_ms = latest_open_ms + minutes * 60_000
    trigger_expiry_ms = next_candle_open_ms + minutes * 60_000

    # Son kapanmış mumun tepesinin sonraki mumda kırılması beklenir.
    trigger_price = float(latest["high"])

    old_pivot_ms = int(times[old_index].timestamp() * 1000)
    new_pivot_ms = int(times[new_index].timestamp() * 1000)

    signal_id = (
        f"{timeframe}|{signal_type}|"
        f"{old_pivot_ms}|{new_pivot_ms}"
    )

    return {
        "signal_id": signal_id,
        "direction": "bullish",
        "signal_type": signal_type,
        "timeframe": timeframe,
        "old_pivot_ms": old_pivot_ms,
        "pivot_ms": new_pivot_ms,
        "price_change_pct": price_change * 100,
        "rsi_change": rsi_change,
        "pattern": signal_type,
        "pattern_high": trigger_price,
        "pattern_low": float(latest["low"]),
        "trigger_price": trigger_price,
        "next_candle_open_ms": next_candle_open_ms,
        "trigger_expiry_ms": trigger_expiry_ms,
    }


def due_timeframes(now):
    # Her çalışmada dört zaman diliminin son kapanmış mumları kontrol edilir.
    return ["5m", "15m", "30m", "1h"]


def scan_symbol(item, due, now_ms):
    symbol = item["symbol"]

    rows = api_get(
        "/api/v3/klines",
        {
            "symbol": symbol,
            "interval": "5m",
            "limit": int(CONFIG.get("candle_limit_5m", 500)),
        }
    )

    five_minute = candles_to_frame(rows, now_ms)
    found = []

    for timeframe in ("5m", "15m", "30m"):
        if timeframe not in due:
            continue

        minutes = TIMEFRAMES[timeframe]
        frame = aggregate_candles(five_minute, minutes)

        signal = detect_bullish_divergence(frame, timeframe)

        if signal:
            signal.update({
                "symbol": symbol,
                "quote_volume_usdt": item["quote_volume_usdt"],
                "detected_at_ms": now_ms,
            })

            signal["signal_id"] = (
                f"{symbol}|{signal['signal_id']}"
            )

            found.append(signal)

    if "1h" in due:
        rows_1h = api_get(
            "/api/v3/klines",
            {
                "symbol": symbol,
                "interval": "60m",
                "limit": int(CONFIG.get("candle_limit_1h", 200)),
            }
        )

        one_hour = candles_to_frame(rows_1h, now_ms)
        signal = detect_bullish_divergence(one_hour, "1h")

        if signal:
            signal.update({
                "symbol": symbol,
                "quote_volume_usdt": item["quote_volume_usdt"],
                "detected_at_ms": now_ms,
            })

            signal["signal_id"] = (
                f"{symbol}|{signal['signal_id']}"
            )

            found.append(signal)

    return found


def main():
    url = os.environ.get("CLOUDFLARE_SIGNAL_URL", "").strip()
    secret = os.environ.get("INGRESS_SECRET", "").strip()

    if not url or not secret:
        raise RuntimeError(
            "GitHub Secrets eksik: "
            "CLOUDFLARE_SIGNAL_URL ve CLOUDFLARE_INGRESS_SECRET"
        )

    now = datetime.now(TZ)
    due = due_timeframes(now)

    LOG.info(
        "MEXC Spot Bullish taraması | zaman=%s | zaman dilimleri=%s",
        now.isoformat(),
        due
    )

    eligible = eligible_universe()

    LOG.info(
        "24 saatlik hacmi >= %.0f USDT olan uygun parite: %d",
        float(CONFIG.get("min_quote_volume_usdt", 500000)),
        len(eligible)
    )

    now_ms = int(time.time() * 1000)
    all_signals = []

    for index, item in enumerate(eligible, 1):
        try:
            found = scan_symbol(item, due, now_ms)
            all_signals.extend(found)

        except Exception as exc:
            LOG.warning(
                "%s taranamadı: %s",
                item["symbol"],
                exc
            )

        if index % 25 == 0 or index == len(eligible):
            LOG.info(
                "Tarama ilerlemesi: %d/%d | bullish sinyal=%d",
                index,
                len(eligible),
                len(all_signals)
            )

    payload = {
        "scanned_at_ms": now_ms,
        "eligible_count": len(eligible),
        "timeframes": due,
        "signals": all_signals,
    }

    response = requests.post(
        url,
        json=payload,
        headers={"X-Scanner-Secret": secret},
        timeout=20
    )

    response.raise_for_status()
    result = response.json()

    LOG.info("Cloudflare sinyal aktarımı: %s", result)

    print(json.dumps({
        "eligible": len(eligible),
        "signals": len(all_signals),
        "cloudflare": result,
    }, ensure_ascii=False))


if __name__ == "__main__":
    main()
