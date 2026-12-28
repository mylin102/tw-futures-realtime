"""長駐模擬器的安全判斷（純函式，不依賴指標套件，方便測試）。"""
from datetime import datetime
from typing import Iterable, Optional

import pandas as pd

from squeeze_futures.utils.date_utils import get_session_date_str


def is_bar_fresh(bar_ts, now: datetime, max_age_secs: float) -> bool:
    """K 棒 index 即收盤時間；超過 max_age_secs 視為過舊，不可作為進出場依據。"""
    ts = pd.Timestamp(bar_ts)
    if ts.tzinfo is not None:
        ts = ts.tz_localize(None)
    age = (pd.Timestamp(now) - ts).total_seconds()
    return -60 <= age <= max_age_secs


def session_close_exit_price(
    position: int,
    quote,
    last_price: Optional[float],
    entry_price: float,
    slippage_pts: float = 1.0,
) -> tuple[float, str]:
    """收盤強制平倉價：有效盤口 → 最後成交價（含滑價）→ 進場價。"""
    side = 1 if position > 0 else -1
    if quote is not None and quote.is_valid:
        return float(quote.bid if side > 0 else quote.ask), "BBO"
    if last_price:
        return float(last_price) - side * slippage_pts, "LAST_PRICE"
    return float(entry_price), "ENTRY_PRICE"


def trades_for_session(trades: Iterable[dict], session_date: str) -> list[dict]:
    """只取出場時間屬於指定台期所交易日（YYYYMMDD）的交易。"""
    return [
        t for t in trades
        if t.get("exit_time") is not None and get_session_date_str(t["exit_time"]) == session_date
    ]
