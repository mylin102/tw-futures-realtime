"""
台期所（TAIFEX）交易日與盤別判定（date_utils）單元測試
"""
from datetime import date, datetime
import pandas as pd

from squeeze_futures.utils.date_utils import (
    get_session_date_str,
    get_taifex_session_label,
    get_trading_day,
    is_taifex_trading_session,
)


def test_day_and_night_session_trading_day_mapping():
    # 週三日盤（2026-12-23 10:00）歸屬當日 2026-12-23
    assert get_trading_day(datetime(2026, 12, 23, 10, 0)) == date(2026, 12, 23)
    assert get_session_date_str(datetime(2026, 12, 23, 10, 0)) == "20261223"

    # 週三夜盤（2026-12-23 15:00）歸屬次一交易日 2026-12-24
    assert get_trading_day(datetime(2026, 12, 23, 15, 0)) == date(2026, 12, 24)
    assert get_session_date_str(datetime(2026, 12, 23, 23, 55)) == "20261224"

    # 週四凌晨夜盤（2026-12-24 02:30）同樣歸屬 2026-12-24（與前晚 15:00 同交易日）
    assert get_trading_day(datetime(2026, 12, 24, 2, 30)) == date(2026, 12, 24)


def test_friday_night_and_holiday_skip():
    # 週四 2026-12-24 15:00 夜盤：隔天 12/25 是休市日、12/26-27 是週末，應順延到週一 2026-12-28
    assert get_trading_day(datetime(2026, 12, 24, 15, 5)) == date(2026, 12, 28)

    # 週五 2026-12-18 15:00 夜盤與週六凌晨 02:00 皆應跳過週末歸屬週一 2026-12-21
    assert get_trading_day(datetime(2026, 12, 18, 15, 0)) == date(2026, 12, 21)
    assert get_trading_day(datetime(2026, 12, 19, 2, 0)) == date(2026, 12, 21)


def test_vectorized_series_and_session_labels():
    idx = pd.DatetimeIndex(
        [
            "2026-12-23 09:00:00",
            "2026-12-23 14:15:00",
            "2026-12-23 15:05:00",
            "2026-12-24 03:00:00",
        ]
    )
    res = get_session_date_str(idx)
    assert list(res) == ["20261223", "20261223", "20261224", "20261224"]

    assert is_taifex_trading_session(datetime(2026, 12, 23, 9, 0)) is True
    assert get_taifex_session_label(datetime(2026, 12, 23, 9, 0)) == "DAY"
    assert is_taifex_trading_session(datetime(2026, 12, 23, 14, 15)) is False
    assert get_taifex_session_label(datetime(2026, 12, 23, 14, 15)) == "CLOSED"
    assert is_taifex_trading_session(datetime(2026, 12, 23, 15, 5)) is True
    assert get_taifex_session_label(datetime(2026, 12, 23, 15, 5)) == "NIGHT"
