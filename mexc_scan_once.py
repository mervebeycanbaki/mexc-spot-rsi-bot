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
