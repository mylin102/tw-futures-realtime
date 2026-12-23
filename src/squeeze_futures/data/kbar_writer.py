"""
原始 K 棒持久化寫入器（移植自 tw-trading-unified 的 RawKbarWriter）。
提供：
1. RawKbarWriter：盤中 append-only CSV 寫入（logs/raw_kbars/{contract}_{day}_kbars.csv），並追蹤已寫入時間戳避免重複寫入。
2. read_raw_kbars：讀取單日原始 K 棒 CSV。
3. consolidate_kbars_to_master：將新 K 棒去重合併至長期回測主檔（data/taifex_raw/tmf_full_2026.csv）。
"""
import csv
from pathlib import Path
from typing import Optional
import pandas as pd


class RawKbarWriter:
    """盤中原始 K 棒 append-only CSV 寫入器（去重保護）"""

    def __init__(self, contract_code: str, trading_day: str, base_dir: Optional[Path] = None):
        self._contract_code = contract_code
        self._trading_day = trading_day
        # 預設專案根目錄為 src/squeeze_futures/data/kbar_writer.py 往上 4 層
        self._base_dir = Path(base_dir) if base_dir is not None else Path(__file__).resolve().parents[3]
        self._file_path: Optional[Path] = None
        self._file_handle = None
        self._csv_writer = None
        self._record_count = 0
        self._seen_ts: set[str] = set()
        self._open()

    @property
    def file_path(self) -> Optional[Path]:
        return self._file_path

    def _open(self) -> None:
        """開啟或建立當日原始 K 棒 CSV 檔，並載入既有時間戳以防重複追加"""
        raw_dir = self._base_dir / "logs" / "raw_kbars"
        raw_dir.mkdir(parents=True, exist_ok=True)

        self._file_path = raw_dir / f"{self._contract_code}_{self._trading_day}_kbars.csv"
        file_exists = self._file_path.exists()

        # 若檔案已存在，先讀取已寫入的 ts，避免同根 K 棒重複落盤
        if file_exists:
            try:
                existing = pd.read_csv(self._file_path, usecols=["ts"])
                self._seen_ts = set(existing["ts"].astype(str).tolist())
            except Exception:
                self._seen_ts = set()

        self._file_handle = open(self._file_path, "a", newline="", encoding="utf-8")
        self._csv_writer = csv.writer(self._file_handle)

        if not file_exists:
            self._csv_writer.writerow(
                ["ts", "Open", "High", "Low", "Close", "Volume", "Amount", "trading_day"]
            )
            self._file_handle.flush()

    def write_kbar(self, ts: str, ohlcva: dict) -> bool:
        """追加單根 K 棒；若時間戳已存在則跳過並回傳 False"""
        if self._csv_writer is None or ts in self._seen_ts:
            return False
        try:
            row = [
                ts,
                float(ohlcva.get("Open", 0)),
                float(ohlcva.get("High", 0)),
                float(ohlcva.get("Low", 0)),
                float(ohlcva.get("Close", 0)),
                int(float(ohlcva.get("Volume", 0))),
                float(ohlcva.get("Amount", 0)),
                self._trading_day,
            ]
            self._csv_writer.writerow(row)
            self._seen_ts.add(ts)
            self._record_count += 1
            if self._record_count % 50 == 0:
                self._file_handle.flush()
            return True
        except Exception:
            return False

    def write_dataframe(self, df: pd.DataFrame) -> int:
        """將 K 棒 DataFrame 尚未落盤的列追加寫入 CSV，回傳實際新增筆數"""
        if df is None or df.empty:
            return 0
        written = 0
        try:
            if isinstance(df.index, pd.DatetimeIndex):
                timestamps = df.index
            elif "ts" in df.columns:
                timestamps = pd.to_datetime(df["ts"])
            elif "timestamp" in df.columns:
                timestamps = pd.to_datetime(df["timestamp"])
            else:
                return 0

            for i, ts_val in enumerate(timestamps):
                ts_str = ts_val.isoformat() if hasattr(ts_val, "isoformat") else str(ts_val)
                if ts_str in self._seen_ts:
                    continue
                row_df = df.iloc[i]
                ohlcva = {
                    "Open": row_df.get("Open", 0),
                    "High": row_df.get("High", 0),
                    "Low": row_df.get("Low", 0),
                    "Close": row_df.get("Close", 0),
                    "Volume": row_df.get("Volume", 0),
                    "Amount": row_df.get("Amount", 0),
                }
                if self.write_kbar(ts_str, ohlcva):
                    written += 1

            if written > 0:
                self.flush()
        except Exception:
            pass
        return written

    def flush(self) -> None:
        if self._file_handle and not self._file_handle.closed:
            self._file_handle.flush()

    def close(self) -> None:
        if self._file_handle and not self._file_handle.closed:
            self._file_handle.flush()
            self._file_handle.close()
            self._file_handle = None

    @property
    def record_count(self) -> int:
        return self._record_count

    def __del__(self):
        self.close()


def read_raw_kbars(contract_code: str, trading_day: str, base_dir: Optional[Path] = None) -> pd.DataFrame:
    """讀取指定合約與交易日的原始 K 棒 CSV"""
    base = Path(base_dir) if base_dir is not None else Path(__file__).resolve().parents[3]
    path = base / "logs" / "raw_kbars" / f"{contract_code}_{trading_day}_kbars.csv"
    if not path.exists():
        return pd.DataFrame()
    try:
        df = pd.read_csv(path)
        if "ts" in df.columns:
            df["ts"] = pd.to_datetime(df["ts"])
            df = df.set_index("ts")
        return df
    except Exception:
        return pd.DataFrame()


def consolidate_kbars_to_master(
    new_df: pd.DataFrame,
    master_path: Path,
    price_min: float = 20000.0,
    price_max: float = 60000.0,
) -> int:
    """
    將新取得的 OHLCV K 棒去重並合併寫入長期回測主檔（例如 data/taifex_raw/tmf_full_2026.csv）。
    回傳合併後的總列數；若 new_df 無有效資料則回傳 0。
    """
    if new_df is None or new_df.empty:
        return 0

    df = new_df.copy()
    df.columns = [c.capitalize() for c in df.columns]
    required = ["Open", "High", "Low", "Close", "Volume"]
    if not all(col in df.columns for col in required):
        return 0

    df = df[required].dropna()
    # 過濾異常非期貨價格，避免汙染主檔
    df = df[(df["Close"] > price_min) & (df["Close"] < price_max)]
    if df.empty:
        return 0

    df.index = pd.to_datetime(df.index, utc=True).tz_localize(None)
    df.index.name = "timestamp"

    master_path = Path(master_path)
    master_path.parent.mkdir(parents=True, exist_ok=True)

    frames = []
    if master_path.exists():
        try:
            existing = pd.read_csv(master_path, index_col=0, parse_dates=True)
            existing.columns = [c.capitalize() for c in existing.columns]
            existing = existing[required].dropna()
            existing.index = pd.to_datetime(existing.index, utc=True).tz_localize(None)
            existing.index.name = "timestamp"
            frames.append(existing)
        except Exception:
            pass

    frames.append(df)
    combined = pd.concat(frames)
    combined = combined[~combined.index.duplicated(keep="last")].sort_index()
    combined.to_csv(master_path)
    return len(combined)
