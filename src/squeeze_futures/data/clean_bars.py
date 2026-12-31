"""收盤後保存定稿的 1 分 K（一交易日一合約一檔），作為日後回測的可信資料源。

原則：只存券商回傳的 1 分 K 原值，不重採樣、不與其他來源合併；
同一交易日重抓時整檔覆寫（較少筆數的結果不覆蓋較完整的舊檔）。
異常值只標記於 quality.csv，不刪改。
"""
from __future__ import annotations

import os
from datetime import datetime, timedelta
from pathlib import Path

import pandas as pd

from squeeze_futures.utils.date_utils import get_session_date_str, kbar_session

DAY_BARS = 300    # 08:46 ~ 13:45
NIGHT_BARS = 840  # 15:01 ~ 次日 05:00
LOOKBACK_DAYS = 14  # 需涵蓋農曆年等長假前的夜盤
OHLCV = ["Open", "High", "Low", "Close", "Volume"]


def fetch_1m_bars(api, contract, now: datetime) -> pd.DataFrame:
    """向券商抓 1 分 K；end 必須明確指定（套件預設值在 import 時就固定了）。"""
    kbars = api.kbars(
        contract,
        start=(now - timedelta(days=LOOKBACK_DAYS)).strftime("%Y-%m-%d"),
        end=(now + timedelta(days=3)).strftime("%Y-%m-%d"),
    )
    df = pd.DataFrame({**kbars})
    if df.empty:
        return df
    df["ts"] = pd.to_datetime(df["ts"])
    return df.set_index("ts").sort_index()


def session_rows(df: pd.DataFrame, trading_day: str) -> pd.DataFrame:
    if df.empty:
        return df
    days = [get_session_date_str(ts) for ts in df.index]
    out = df.loc[[d == trading_day for d in days], OHLCV]
    return out[~out.index.duplicated(keep="last")]


def quality_of(df: pd.DataFrame) -> dict:
    sessions = [kbar_session(ts) for ts in df.index]
    day, night = sessions.count("DAY"), sessions.count("NIGHT")
    broken = (
        (df["Low"] > df[["Open", "Close"]].min(axis=1))
        | (df["High"] < df[["Open", "Close"]].max(axis=1))
        | (df["Low"] <= 0)
    )
    bad = broken[[s != "OFF" for s in sessions]]  # 盤外壞列不影響完整性
    return {
        "day_bars": day,
        "night_bars": night,
        "off_session_bars": len(df) - day - night,  # 盤外列保留於檔案，不影響完整性
        "bad_ohlc": int(bad.sum()),
        "complete": bool(day == DAY_BARS and night == NIGHT_BARS and not bad.any()),
    }


def _atomic_csv(df: pd.DataFrame, path: Path, **kwargs) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    df.to_csv(tmp, **kwargs)
    os.replace(tmp, path)


def save_session(
    df_1m: pd.DataFrame, trading_day: str, contract_code: str, base_dir: Path, now: datetime
) -> dict | None:
    """寫入單一交易日檔並更新 quality.csv；沒有資料可寫時回傳 None。"""
    rows = session_rows(df_1m, trading_day)
    if rows.empty:
        return None
    base_dir = Path(base_dir)
    base_dir.mkdir(parents=True, exist_ok=True)
    path = base_dir / f"{trading_day}_{contract_code}.csv"
    if path.exists() and len(pd.read_csv(path)) > len(rows):
        return None

    out = rows.copy()
    out["contract"] = contract_code
    out["trading_day"] = trading_day
    _atomic_csv(out, path, index_label="ts")

    report = {
        "trading_day": trading_day,
        "contract": contract_code,
        **quality_of(rows),
        "fetched_at": now.isoformat(timespec="seconds"),
    }
    log = base_dir / "quality.csv"
    old = pd.read_csv(log, dtype={"trading_day": str}) if log.exists() else pd.DataFrame()
    if not old.empty:
        old = old[~((old["trading_day"] == trading_day) & (old["contract"] == contract_code))]
    _atomic_csv(pd.concat([old, pd.DataFrame([report])], ignore_index=True), log, index=False)
    return report
