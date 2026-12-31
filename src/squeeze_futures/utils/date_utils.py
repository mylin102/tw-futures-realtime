"""
台灣期貨（TAIFEX）交易日期與盤別判定工具（移植自 tw-trading-unified 的 core/date_utils.py）。

台指期標準規則：
- 日盤（一般交易時段）：08:45 ~ 13:45 → 歸屬當日
- 夜盤（盤後交易時段）：15:00 ~ 次日 05:00 → 歸屬「下一個交易日」（自動跳過週末與台灣休市日）
  * 例如：週三 15:00 ~ 週四 05:00 皆歸屬週四交易日
  * 例如：週五 15:00 ~ 週六 05:00 皆歸屬下週一交易日
"""
from datetime import date, datetime, timedelta
import json
from pathlib import Path
from typing import Iterable, Optional, Union
import pandas as pd

# 專案內建台灣休市日清單路徑（與 tw-trading-unified config/holidays_custom.json 對齊）
CUSTOM_HOLIDAYS_PATH = Path(__file__).resolve().parents[3] / "config" / "holidays_custom.json"

# 台灣主要國定休市日預設備援（YYYY-MM-DD），啟動時會與 config/holidays_custom.json 合併
DEFAULT_TW_HOLIDAYS: set[str] = {
    # 2026（含官方國定假日與券商交割結算休市日）
    "2026-01-01",
    "2026-02-12", "2026-02-13",
    "2026-02-15", "2026-02-16", "2026-02-17", "2026-02-18", "2026-02-19", "2026-02-20",
    "2026-02-27", "2026-02-28",
    "2026-04-03", "2026-04-04", "2026-04-05", "2026-04-06",
    "2026-05-01",
    "2026-06-19",
    "2026-09-25", "2026-09-28",
    "2026-10-09", "2026-10-10", "2026-10-25", "2026-10-26",
    "2026-12-25",
    # 2027
    "2027-01-01",
}


def load_holidays(holidays: Optional[Iterable[str]] = None) -> set[str]:
    """
    載入台灣期貨休市日集合（YYYY-MM-DD）。
    若傳入 holidays 參數則直接使用；否則合併 DEFAULT_TW_HOLIDAYS 與 config/holidays_custom.json。
    """
    if holidays is not None:
        return set(holidays)

    h_set = set(DEFAULT_TW_HOLIDAYS)
    if CUSTOM_HOLIDAYS_PATH.exists():
        try:
            with open(CUSTOM_HOLIDAYS_PATH, "r", encoding="utf-8") as f:
                custom = json.load(f)
                if isinstance(custom, list):
                    h_set.update(str(x) for x in custom)
        except Exception:
            pass
    return h_set


def is_holiday_or_weekend(
    d: Union[date, datetime, pd.Timestamp],
    holidays: Optional[Iterable[str]] = None,
) -> bool:
    """判定指定日期是否為週末或台灣期貨休市日"""
    if isinstance(d, pd.Timestamp):
        d = d.to_pydatetime()
    target_date = d.date() if isinstance(d, datetime) else d
    h_set = load_holidays(holidays)
    return target_date.weekday() >= 5 or target_date.strftime("%Y-%m-%d") in h_set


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

    h_set = load_holidays(holidays)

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


def is_taifex_trading_session(
    dt: Optional[Union[datetime, pd.Timestamp]] = None,
    holidays: Optional[Iterable[str]] = None,
) -> bool:
    """
    判定是否位於台期所期貨交易時段內（含週末與國定休市日判定）：
    - 日盤：08:45 ~ 13:45（非週末且非休市日）
    - 夜盤：15:00 ~ 次日 05:00（開盤當日非週末且非休市日；跨午夜 00:00~05:00 依前一日判定）
    """
    return get_taifex_session_label(dt, holidays=holidays) != "CLOSED"


def kbar_session(ts) -> str:
    """依 1 分 K 的時間戳（分鐘終點）分盤：'DAY' (08:45,13:45]、'NIGHT' (15:00,05:00]，其餘 'OFF'。"""
    minutes = ts.hour * 60 + ts.minute + (ts.second + ts.microsecond / 1e6) / 60
    if 8 * 60 + 45 < minutes <= 13 * 60 + 45:
        return "DAY"
    if minutes > 15 * 60 or minutes <= 5 * 60:
        return "NIGHT"
    return "OFF"


def get_taifex_session_label(
    dt: Optional[Union[datetime, pd.Timestamp]] = None,
    holidays: Optional[Iterable[str]] = None,
) -> str:
    """回傳盤別標籤：'DAY'、'NIGHT' 或 'CLOSED'（納入 config/holidays_custom.json 休市表）"""
    if dt is None:
        dt = datetime.now()
    if isinstance(dt, pd.Timestamp):
        dt = dt.to_pydatetime()
    h_set = load_holidays(holidays)
    hm = dt.hour * 100 + dt.minute
    if (845 <= hm < 1345) and not is_holiday_or_weekend(dt.date(), h_set):
        return "DAY"
    if (hm >= 1500) and not is_holiday_or_weekend(dt.date(), h_set):
        return "NIGHT"
    if (hm < 500) and not is_holiday_or_weekend((dt - timedelta(days=1)).date(), h_set):
        return "NIGHT"
    return "CLOSED"
