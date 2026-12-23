import os

import pandas as pd

os.environ.setdefault("NUMBA_CACHE_DIR", "/tmp/numba_cache")

from squeeze_futures.engine.indicators import calculate_futures_squeeze


def test_calculate_futures_squeeze_adds_vwap_fields_and_resets_daily_vwap():
    first_day = pd.date_range("2026-03-26 08:45", periods=300, freq="1min")
    second_day = pd.date_range("2026-03-27 08:45", periods=300, freq="1min")
    index = first_day.append(second_day)

    close = pd.Series(range(1, len(index) + 1), index=index)
    df = pd.DataFrame(
        {
            "Open": close - 1,
            "High": close + 1,
            "Low": close - 2,
            "Close": close,
            "Volume": 1,
        },
        index=index,
    )

    result = calculate_futures_squeeze(df)

    assert "vwap" in result.columns
    assert "price_vs_vwap" in result.columns
    assert result.loc[second_day[0], "vwap"] == result.loc[second_day[0], "Close"]
    assert result["price_vs_vwap"].notna().all()


def test_calculate_futures_squeeze_resets_vwap_at_night_open_not_midnight():
    # 驗證 VWAP 於 15:00 夜盤開盤重置，且跨午夜 00:00 時延續同一交易日而不重置
    day_bars = pd.date_range("2026-12-23 08:45", periods=60, freq="5min")
    night_pre_midnight = pd.DatetimeIndex(["2026-12-23 15:00:00", "2026-12-23 23:55:00"])
    night_post_midnight = pd.DatetimeIndex(["2026-12-24 00:00:00"])
    index = day_bars.append(night_pre_midnight).append(night_post_midnight)

    closes = [38000.0] * len(day_bars) + [37400.0, 37500.0, 37600.0]
    df = pd.DataFrame(
        {
            "Open": closes,
            "High": [c + 5 for c in closes],
            "Low": [c - 5 for c in closes],
            "Close": closes,
            "Volume": [10] * len(index),
        },
        index=index,
    )

    result = calculate_futures_squeeze(df)
    # 15:00 夜盤首根應重置為 37400（不受日盤 38000 影響）
    assert result.loc[pd.Timestamp("2026-12-23 15:00:00"), "vwap"] == 37400.0
    # 00:00 延續同一夜盤：(37400 + 37500 + 37600) / 3 = 37500
    assert result.loc[pd.Timestamp("2026-12-24 00:00:00"), "vwap"] == 37500.0
