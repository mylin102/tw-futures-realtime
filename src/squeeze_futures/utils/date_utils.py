"""
台灣期貨（TAIFEX）交易日期與盤別判定工具（移植自 tw-trading-unified 的 core/date_utils.py）。

台指期標準規則：
- 日盤（一般交易時段）：08:45 ~ 13:45 → 歸屬當日
- 夜盤（盤後交易時段）：15:00 ~ 次日 05:00 → 歸屬「下一個交易日」（自動跳過週末與台灣休市日）
  * 例如：週三 15:00 ~ 週四 05:00 皆歸屬週四交易日
  * 例如：週五 15:00 ~ 週六 05:00 皆歸屬下週一交易日
"""
from datetime import date, datetime, timedelta
from typing import Iterable, Optional, Union
import pandas as pd

# 台灣主要國定休市日（YYYY-MM-DD），可透過 holidays 參數覆蓋或擴充
DEFAULT_TW_HOLIDAYS: set[str] = {
    # 2026
    "2026-01-01",
    "2026-02-16", "2026-02-17", "2026-02-18", "2026-02-19", "2026-02-20",
    "2026-02-27",
    "2026-04-03", "2026-04-06",
    "2026-05-01",
    "2026-06-19",
    "2026-09-25",
    "2026-10-09",
    "2026-12-25",
    # 2027
    "2027-01-01",
}


def get_trading_day(
    dt: Optional[Union[datetime, pd.Timestamp, pd.DatetimeIndex, pd.Series]] = None,
    holidays: Optional[Iterable[str]] = None,
) -> Union[date, pd.Series]:
    """
    計算台灣期貨所屬的「交易日（Trading Day）」。
    支援單筆 datetime / pd.Timestamp 與向量化 pd.Series / pd.DatetimeIndex。
    """
    if dt is None:
        dt = datetime.now()

    h_set = set(holidays) if holidays is not None else DEFAULT_TW_HOLIDAYS

    # 向量化輸入處理
    if isinstance(dt, pd.Series):
        return pd.Series([get_trading_day(x, h_set) for x in dt], index=dt.index, name=dt.name)
    if isinstance(dt, pd.DatetimeIndex):
        return pd.Series([get_trading_day(x, h_set) for x in dt], index=dt)

    # 單筆輸入正規化為 python datetime
    if isinstance(dt, pd.Timestamp):
        d = dt.to_pydatetime()
    elif isinstance(dt, datetime):
        d = dt
    else:
        d = pd.to_datetime(dt).to_pydatetime()

    # 15:00（含）之後為夜盤，歸屬下一個交易日；15:00 之前（含凌晨 00:00~05:00 與日盤）從當日往後找交易日
    target = (d + timedelta(days=1)).date() if d.hour >= 15 else d.date()
    while target.weekday() >= 5 or target.strftime("%Y-%m-%d") in h_set:
        target += timedelta(days=1)

    return target


def get_session_date_str(
    dt: Optional[Union[datetime, pd.Timestamp, pd.DatetimeIndex, pd.Series]] = None,
    holidays: Optional[Iterable[str]] = None,
) -> Union[str, pd.Series]:
    """回傳台灣期貨交易日字串（YYYYMMDD）"""
    t_day = get_trading_day(dt, holidays=holidays)
    if isinstance(t_day, pd.Series):
        return t_day.apply(lambda x: x.strftime("%Y%m%d") if hasattr(x, "strftime") else str(x))
    return t_day.strftime("%Y%m%d")


def is_taifex_trading_session(dt: Optional[Union[datetime, pd.Timestamp]] = None) -> bool:
    """
    判定是否位於台期所期貨交易時段內：
    - 日盤：08:45 ~ 13:45（週一～週五）
    - 夜盤：15:00 ~ 次日 05:00（週一 15:00 ～ 週六 05:00）
    """
    if dt is None:
        dt = datetime.now()
    if isinstance(dt, pd.Timestamp):
        dt = dt.to_pydatetime()
    wd = dt.weekday()
    hm = dt.hour * 100 + dt.minute
    is_day = (0 <= wd <= 4) and (845 <= hm < 1345)
    is_night = ((0 <= wd <= 4) and (hm >= 1500)) or ((1 <= wd <= 5) and (hm < 500))
    return is_day or is_night


def get_taifex_session_label(dt: Optional[Union[datetime, pd.Timestamp]] = None) -> str:
    """回傳盤別標籤：'DAY'、'NIGHT' 或 'CLOSED'"""
    if dt is None:
        dt = datetime.now()
    if isinstance(dt, pd.Timestamp):
        dt = dt.to_pydatetime()
    wd = dt.weekday()
    hm = dt.hour * 100 + dt.minute
    if (0 <= wd <= 4) and (845 <= hm < 1345):
        return "DAY"
    if ((0 <= wd <= 4) and (hm >= 1500)) or ((1 <= wd <= 5) and (hm < 500)):
        return "NIGHT"
    return "CLOSED"
