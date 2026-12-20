#!/usr/bin/env python3
"""Public-data-only MEXC Spot scanner. It never sends exchange orders."""
from __future__ import annotations

import json
import logging
import os
import sys
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import requests

BASE_URL = "https://api.mexc.com"
CONFIG = json.loads(Path(__file__).with_name("config.json").read_text(encoding="utf-8"))
TZ = ZoneInfo(CONFIG.get("timezone", "Europe/Istanbul"))
logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
LOG = logging.getLogger("mexc_scan")
SESSION = requests.Session()
SESSION.headers.update({"User-Agent": "MEXC-Public-RSI-Scanner/1.0"})


def api_get(path: str, params: dict | None = None):
    delay = float(CONFIG["api_delay_seconds"])
    attempts = 5
    for attempt in range(attempts):
        try:
            response = SESSION.get(BASE_URL + path, params=params, timeout=float(CONFIG["request_timeout_seconds"]))
            if response.status_code in (418, 429):
                wait = min(float(response.headers.get("Retry-After", 2 ** (attempt + 1))), 30)
                LOG.warning("MEXC rate limit (%s); %.1f sn bekleniyor", response.status_code, wait)
                time.sleep(wait)
                continue
            response.raise_for_status()
            data = response.json()
            if isinstance(data, dict) and data.get("code") not in (None, 0, "0", 200, "200"):
                raise RuntimeError(f"MEXC API hatası: {data}")
            if delay:
                time.sleep(delay)
            return data
        except (requests.RequestException, ValueError) as exc:
            if attempt == attempts - 1:
                raise
            wait = min(2 ** attempt, 20)
            LOG.warning("MEXC istek hatası: %s; %s sn sonra tekrar", exc, wait)
            time.sleep(wait)
    raise RuntimeError(f"MEXC isteği tamamlanamadı: {path}")


def eligible_universe():
    """Return active, market-order-capable USDT Spot pairs over the 24h quote-volume threshold.

    No top-N truncation is applied. The diagnostic counters explain every exclusion.
    """
    info = api_get("/api/v3/exchangeInfo")
    symbols = info.get("symbols", []) if isinstance(info, dict) else []
    tickers = api_get("/api/v3/ticker/24hr")
    ticker_map = {str(t.get("symbol")): t for t in tickers if isinstance(t, dict)}

    stats = {
        "exchange_symbols_total": len(symbols),
        "usdt_pairs": 0,
        "usdt_online": 0,
        "spot_allowed": 0,
        "market_order_supported": 0,
        "ticker_found": 0,
        "valid_price": 0,
        "over_volume_threshold": 0,
        "quote_volume_fallback_used": 0,
    }
    eligible = []
    threshold = float(CONFIG["min_quote_volume_usdt"])

    for item in symbols:
        symbol = str(item.get("symbol", ""))
        quote_asset = str(item.get("quoteAsset", "")).upper()
        # Some exchangeInfo variants may omit quoteAsset; symbol suffix is a safe fallback.
        is_usdt = quote_asset == "USDT" if quote_asset else symbol.endswith("USDT")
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

        last = safe_float(ticker.get("lastPrice"))
        if last <= 0:
            continue
        stats["valid_price"] += 1

        quote_volume = safe_float(ticker.get("quoteVolume"))
        if quote_volume <= 0:
            # MEXC may return quoteVolume as null; base volume × last price estimates USDT turnover.
            base_volume = safe_float(ticker.get("volume"))
            quote_volume = base_volume * last
            stats["quote_volume_fallback_used"] += 1

        if quote_volume >= threshold:
            eligible.append({"symbol": symbol, "last_price": last, "quote_volume_usdt": quote_volume})

    stats["over_volume_threshold"] = len(eligible)
    eligible.sort(key=lambda x: x["quote_volume_usdt"], reverse=True)
    LOG.info("MEXC piyasa evreni teşhisi: %s", json.dumps(stats, ensure_ascii=False))
    LOG.info("Hacim eşiği: %.0f USDT | Eşiği geçen tüm uygun Spot USDT pariteleri: %d (üst sınır uygulanmadı)", threshold, len(eligible))
    if eligible:
        LOG.info("Hacmi en yüksek ilk 10 uygun parite: %s", ", ".join(
            f"{x['symbol']}={x['quote_volume_usdt']:.0f} USDT" for x in eligible[:10]
        ))
    return eligible


def safe_float(x, default=0.0):
    try:
        value = float(x)
        return value if pd.notna(value) and abs(value) != float("inf") else default
    except (TypeError, ValueError):
        return default


def candles_to_frame(rows, now_ms: int) -> pd.DataFrame:
    values = []
    for row in rows:
        if len(row) < 7:
            continue
        try:
            open_ms, close_ms = int(row[0]), int(row[6])
            if close_ms >= now_ms:
                continue
            values.append({"open_ms": open_ms, "open": float(row[1]), "high": float(row[2]),
                           "low": float(row[3]), "close": float(row[4]), "volume": float(row[5]),
                           "close_ms": close_ms})
        except (TypeError, ValueError):
            continue
    if not values:
        return pd.DataFrame()
    frame = pd.DataFrame(values).drop_duplicates("open_ms").sort_values("open_ms")
    frame["time"] = pd.to_datetime(frame["open_ms"], unit="ms", utc=True)
    return frame.set_index("time")


def aggregate_candles(frame: pd.DataFrame, target_minutes: int) -> pd.DataFrame:
    if frame.empty or target_minutes == 5:
        return frame.copy()
    expected = target_minutes // 5
    result = frame.resample(f"{target_minutes}min", origin="epoch", label="left", closed="left").agg(
        open=("open", "first"), high=("high", "max"), low=("low", "min"),
        close=("close", "last"), volume=("volume", "sum"), count=("close", "count"))
    return result[result["count"] == expected].drop(columns=["count"])


def calculate_rsi(close: pd.Series, period: int = 14) -> pd.Series:
    delta = close.diff()
    gain = delta.clip(lower=0)
    loss = -delta.clip(upper=0)
    avg_gain = gain.ewm(alpha=1 / period, adjust=False, min_periods=period).mean()
    avg_loss = loss.ewm(alpha=1 / period, adjust=False, min_periods=period).mean()
    rs = avg_gain / avg_loss.replace(0, float("nan"))
    rsi = 100 - (100 / (1 + rs))
    rsi = rsi.where(avg_loss != 0, 100.0)
    rsi = rsi.where(avg_gain != 0, 0.0)
    return rsi


def find_pivots(values, left, right, mode):
    out = []
    for i in range(left, len(values) - right):
        window = values[i-left:i+right+1]
        extreme = min(window) if mode == "low" else max(window)
        if values[i] == extreme and window.index(extreme) == left:
            out.append(i)
    return out


def candle_pattern(row, previous=None):
    o, h, l, c = (float(row[k]) for k in ("open", "high", "low", "close"))
    span = h - l
    if span <= 0:
        return None, h, l
    body = abs(c-o)
    lower = min(o, c)-l
    upper = h-max(o, c)
    close_loc = (c-l)/span
    if lower >= max(2*body, .5*span) and upper <= .25*span and close_loc >= .60:
        return "HAMMER", h, l
    if upper >= max(2*body, .5*span) and lower <= .25*span and close_loc <= .40:
        return "SHOOTING_STAR", h, l
    if previous is not None:
        po, pc = float(previous["open"]), float(previous["close"])
        if pc > po and c < o and o >= pc and c <= po:
            return "BEARISH_ENGULFING", h, l
    return None, h, l


def detect_divergence(frame: pd.DataFrame, timeframe: str):
    cfg = CONFIG
    left, right = int(cfg["pivot_left"]), int(cfg["pivot_right"])
    min_bars = max(int(cfg["rsi_period"]) + left + right + 8, 40)
    if frame.empty or len(frame) < min_bars:
        return None
    frame = frame.copy()
    frame["rsi"] = calculate_rsi(frame["close"].astype(float), int(cfg["rsi_period"]))
    frame = frame.dropna(subset=["rsi"])
    if len(frame) < min_bars - int(cfg["rsi_period"]):
        return None
    latest_i = len(frame) - 1
    latest, previous = frame.iloc[latest_i], frame.iloc[latest_i - 1]
    recent = frame.iloc[max(0, latest_i-left):latest_i]
    if len(recent) < left:
        return None
    lows = frame["low"].astype(float).tolist()
    highs = frame["high"].astype(float).tolist()
    rsis = frame["rsi"].astype(float).tolist()
    times = frame.index
    min_price_delta = float(cfg["min_price_difference_pct"])
    min_rsi_delta = float(cfg["min_rsi_difference"])
    max_gap = int(cfg["max_pivot_gap_bars"])
    mins = {"5m": 5, "15m": 15, "30m": 30, "1h": 60}
    candle_ms = int(times[latest_i].timestamp() * 1000)
    next_ms = candle_ms + mins[timeframe] * 60_000
    expiry = next_ms + mins[timeframe] * 60_000
    pattern, ph, pl = candle_pattern(latest, previous)

    old_lows = find_pivots(lows[:-1], left, right, "low")
    if old_lows:
        old = old_lows[-1]
        gap = latest_i - old
        price_change = lows[latest_i] / lows[old] - 1 if lows[old] else 0
        rsi_change = rsis[latest_i] - rsis[old]
        if (2 <= gap <= max_gap and lows[latest_i] < min(float(x) for x in recent["low"])
                and price_change <= -min_price_delta and rsi_change >= min_rsi_delta and pattern == "HAMMER"):
            sid = f"{timeframe}|bullish|{int(times[old].timestamp()*1000)}|{candle_ms}"
            return {"signal_id": sid, "direction": "bullish", "timeframe": timeframe,
                    "old_pivot_ms": int(times[old].timestamp()*1000), "pivot_ms": candle_ms,
                    "price_change_pct": price_change*100, "rsi_change": rsi_change,
                    "pattern": pattern, "pattern_high": ph, "pattern_low": pl,
                    "trigger_price": ph, "next_candle_open_ms": next_ms,
                    "trigger_expiry_ms": expiry}

    old_highs = find_pivots(highs[:-1], left, right, "high")
    if old_highs:
        old = old_highs[-1]
        gap = latest_i - old
        price_change = highs[latest_i] / highs[old] - 1 if highs[old] else 0
        rsi_change = rsis[latest_i] - rsis[old]
        if (2 <= gap <= max_gap and highs[latest_i] > max(float(x) for x in recent["high"])
                and price_change >= min_price_delta and rsi_change <= -min_rsi_delta
                and pattern in ("SHOOTING_STAR", "BEARISH_ENGULFING")):
            sid = f"{timeframe}|bearish|{int(times[old].timestamp()*1000)}|{candle_ms}"
            return {"signal_id": sid, "direction": "bearish", "timeframe": timeframe,
                    "old_pivot_ms": int(times[old].timestamp()*1000), "pivot_ms": candle_ms,
                    "price_change_pct": price_change*100, "rsi_change": rsi_change,
                    "pattern": pattern, "pattern_high": ph, "pattern_low": pl,
                    "trigger_price": pl, "next_candle_open_ms": next_ms,
                    "trigger_expiry_ms": expiry}
    return None


def due_timeframes(now: datetime):
    """Scan every configured timeframe on each run.

    GitHub scheduled jobs can start late (for example at :02 instead of :00).
    Selecting timeframes from the runner's exact wall-clock minute can silently
    skip 15m, 30m and 1h scans. The scanner already discards incomplete candles,
    so checking all four timeframes each run safely evaluates the latest closed
    candles regardless of scheduler delay.
    """
    return ["5m", "15m", "30m", "1h"]


def scan_symbol(item, due, now_ms):
    symbol = item["symbol"]
    five_rows = api_get("/api/v3/klines", {"symbol": symbol, "interval": "5m", "limit": int(CONFIG["candle_limit_5m"])})
    five = candles_to_frame(five_rows, now_ms)
    found = []
    for tf, minutes in (("5m", 5), ("15m", 15), ("30m", 30)):
        if tf not in due:
            continue
        sig = detect_divergence(aggregate_candles(five, minutes), tf)
        if sig:
            sig.update({"symbol": symbol, "quote_volume_usdt": item["quote_volume_usdt"], "detected_at_ms": now_ms})
            sig["signal_id"] = f"{symbol}|{sig['signal_id']}"
            found.append(sig)
    if "1h" in due:
        rows_1h = api_get("/api/v3/klines", {"symbol": symbol, "interval": "60m", "limit": int(CONFIG["candle_limit_1h"])})
        one = candles_to_frame(rows_1h, now_ms)
        sig = detect_divergence(one, "1h")
        if sig:
            sig.update({"symbol": symbol, "quote_volume_usdt": item["quote_volume_usdt"], "detected_at_ms": now_ms})
            sig["signal_id"] = f"{symbol}|{sig['signal_id']}"
            found.append(sig)
    return found


def main():
    url = os.environ.get("CLOUDFLARE_SIGNAL_URL", "").strip()
    secret = os.environ.get("CLOUDFLARE_INGRESS_SECRET", "").strip()
    if not url or not secret:
        raise RuntimeError("GitHub Secrets eksik: CLOUDFLARE_SIGNAL_URL ve CLOUDFLARE_INGRESS_SECRET")
    now = datetime.now(TZ)
    due = due_timeframes(now)
    LOG.info("MEXC Spot taraması | zaman=%s | zaman dilimleri=%s", now.isoformat(), due)
    eligible = eligible_universe()
    LOG.info("24 saatlik hacmi >= %.0f USDT olan uygun parite: %d", CONFIG["min_quote_volume_usdt"], len(eligible))
    now_ms = int(time.time() * 1000)
    all_signals = []
    for idx, item in enumerate(eligible, 1):
        try:
            found = scan_symbol(item, due, now_ms)
            all_signals.extend(found)
        except Exception as exc:
            LOG.warning("%s taranamadı: %s", item["symbol"], exc)
        if idx % 25 == 0 or idx == len(eligible):
            LOG.info("Tarama ilerlemesi: %d/%d | bulunan sinyal=%d", idx, len(eligible), len(all_signals))
    payload = {"scanned_at_ms": now_ms, "eligible_count": len(eligible), "timeframes": due, "signals": all_signals}
    response = requests.post(url, json=payload, headers={"X-Scanner-Secret": secret}, timeout=20)
    response.raise_for_status()
    result = response.json()
    LOG.info("Cloudflare sinyal aktarımı: %s", result)
    print(json.dumps({"eligible": len(eligible), "signals": len(all_signals), "cloudflare": result}, ensure_ascii=False))


if __name__ == "__main__":
    main()
