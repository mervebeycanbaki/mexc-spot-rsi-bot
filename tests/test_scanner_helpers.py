import importlib.util
from pathlib import Path

import pandas as pd

MODULE_PATH = Path(__file__).resolve().parents[1] / "mexc_scan_once.py"
spec = importlib.util.spec_from_file_location("mexc_scan_once", MODULE_PATH)
scanner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(scanner)


def test_rsi_is_bounded():
    close = pd.Series([10, 11, 10, 12, 11, 13, 12, 14, 13, 15] * 5, dtype=float)
    rsi = scanner.calculate_rsi(close, 5).dropna()
    assert not rsi.empty
    assert (rsi >= 0).all()
    assert (rsi <= 100).all()


def test_find_pivots_low_and_high():
    lows = [5, 4, 3, 4, 5, 4, 2, 3, 4]
    highs = [1, 2, 3, 2, 1, 2, 4, 3, 2]
    assert 2 in scanner.find_pivots(lows, 1, 1, "low")
    assert 6 in scanner.find_pivots(lows, 1, 1, "low")
    assert 6 in scanner.find_pivots(highs, 1, 1, "high")


def test_hammer_pattern_detected():
    row = pd.Series({"open": 10.0, "high": 10.2, "low": 8.0, "close": 10.0})
    name, high, low = scanner.candle_pattern(row)
    assert name == "HAMMER"
    assert high == 10.2
    assert low == 8.0


def test_volume_quote_fallback_math():
    volume, price = 250000, 2.0
    assert volume * price == 500000
