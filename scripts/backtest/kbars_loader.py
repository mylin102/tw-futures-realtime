"""
Shared kbars loader for backtest scripts.
Priority & auto-merge:
1. tmf_full_2026.csv (imported from tw-trading-unified & updated on shutdown; auto-resampled to 5m)
2. TMF_5m_taifex.csv (from TAIFEX .rpt files)
3. TMF_5m_<timestamp>.csv snapshots
4. logs/raw_kbars/TMF*_kbars.csv (append-only live/paper kbars)
5. TWII_5m_60d.csv fallback
"""
import os
import pandas as pd
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[2]
RAW_DIR = os.path.join(os.path.dirname(__file__), "..", "..", "data", "taifex_raw")
LIVE_KBAR_DIR = ROOT_DIR / "logs" / "raw_kbars"
TMF_MIN, TMF_MAX = 30000, 60000  # 放寬上限至 60000 以涵蓋 2026 下半年台指期價格區間


def _normalize_to_5m(df: pd.DataFrame) -> pd.DataFrame:
    """將混合 1m/5m 的 OHLCV 資料正規化為 5m K 棒，避免重複或尺度不一致"""
    df = df[["Open", "High", "Low", "Close", "Volume"]].dropna()
    df = df[(df["Close"] > TMF_MIN) & (df["Close"] < TMF_MAX)]
    if df.empty:
        return df
    df.index = pd.to_datetime(df.index, utc=True).tz_localize(None)
    df = df[~df.index.duplicated(keep="last")].sort_index()
    # 若資料含 1 分 K（最小間隔 < 5 分鐘），統一重採樣成 5m OHLCV
    diffs = df.index.to_series().diff().dropna()
    if not diffs.empty and diffs.median() < pd.Timedelta(minutes=5):
        df = (
            df.resample("5min")
            .agg({"Open": "first", "High": "max", "Low": "min", "Close": "last", "Volume": "sum"})
            .dropna()
        )
    return df


def load_all_kbars(verbose=True) -> pd.DataFrame:
    frames = []

    # 1. 長期整合主檔（來自 tw-trading-unified 或收盤自動合併的 tmf_full_2026.csv）
    master_file = Path(RAW_DIR) / "tmf_full_2026.csv"
    if master_file.exists():
        try:
            df = pd.read_csv(master_file, index_col=0, parse_dates=True)
            df.columns = [c.capitalize() for c in df.columns]
            df = _normalize_to_5m(df)
            if not df.empty:
                frames.append(df)
                if verbose:
                    print(f"✓ tmf_full_2026.csv: {len(df)} 5m bars  ({df.index[0].date()} ~ {df.index[-1].date()})")
        except Exception as e:
            if verbose:
                print(f"⚠ tmf_full_2026.csv error: {e}")

    # 2. Best source: converted from TAIFEX .rpt files
    taifex_file = Path(RAW_DIR) / "TMF_5m_taifex.csv"
    if taifex_file.exists():
        try:
            df = pd.read_csv(taifex_file, index_col=0, parse_dates=True)
            df.columns = [c.capitalize() for c in df.columns]
            df = _normalize_to_5m(df)
            if not df.empty:
                frames.append(df)
                if verbose:
                    print(f"✓ taifex.csv: {len(df)} bars  ({df.index[0].date()} ~ {df.index[-1].date()})")
        except Exception as e:
            if verbose:
                print(f"⚠ taifex.csv error: {e}")

    # 3. Daily snapshots from daily_simulation (TMF price range only)
    for f in sorted(Path(RAW_DIR).glob("TMF_5m_2*.csv")):
        try:
            df = pd.read_csv(f, index_col=0, parse_dates=True)
            df.columns = [c.capitalize() for c in df.columns]
            df = _normalize_to_5m(df)
            if not df.empty:
                frames.append(df)
        except Exception:
            pass

    # 4. Append-only live/paper raw kbars (RawKbarWriter 產出)
    if LIVE_KBAR_DIR.exists():
        for f in sorted(LIVE_KBAR_DIR.glob("TMF*_kbars.csv")):
            try:
                df = pd.read_csv(f, index_col=0, parse_dates=True)
                df.columns = [c.capitalize() for c in df.columns]
                df = _normalize_to_5m(df)
                if not df.empty:
                    frames.append(df)
            except Exception:
                pass

    if not frames:
        fallback = os.path.join(RAW_DIR, "TWII_5m_60d.csv")
        df = pd.read_csv(fallback, parse_dates=["Datetime"], index_col="Datetime")
        df = df[["Open", "High", "Low", "Close", "Volume"]].dropna()
        df.index = pd.to_datetime(df.index, utc=True).tz_localize(None)
        if verbose:
            print("⚠️  No valid TMF data — using TWII fallback.")
        return df

    combined = pd.concat(frames)
    combined = combined[~combined.index.duplicated(keep="last")].sort_index().dropna()
    if verbose:
        print(f"✓ Total: {len(combined)} TMF 5m bars  ({combined.index[0].date()} ~ {combined.index[-1].date()})")
    return combined
