"""
RawKbarWriter 與回測主檔合併（consolidate_kbars_to_master）單元測試
"""
import pandas as pd

from squeeze_futures.data.kbar_writer import (
    RawKbarWriter,
    consolidate_kbars_to_master,
    read_raw_kbars,
)


def test_raw_kbar_writer_appends_and_deduplicates(tmp_path):
    # 驗證 RawKbarWriter 會寫入 logs/raw_kbars/，且重複寫入相同時間戳時自動去重
    idx = pd.date_range("2026-12-23 09:00", periods=3, freq="5min")
    df = pd.DataFrame(
        {
            "Open": [37300.0, 37310.0, 37320.0],
            "High": [37315.0, 37325.0, 37335.0],
            "Low": [37295.0, 37305.0, 37315.0],
            "Close": [37310.0, 37320.0, 37330.0],
            "Volume": [100, 120, 150],
        },
        index=idx,
    )

    writer = RawKbarWriter("TMFA7", "20261223", base_dir=tmp_path)
    first_written = writer.write_dataframe(df)
    second_written = writer.write_dataframe(df)
    writer.close()

    assert first_written == 3
    assert second_written == 0

    loaded = read_raw_kbars("TMFA7", "20261223", base_dir=tmp_path)
    assert len(loaded) == 3
    assert loaded["Close"].iloc[-1] == 37330.0


def test_consolidate_kbars_to_master_merges_and_filters(tmp_path):
    # 驗證 consolidate_kbars_to_master 會合併既有與新 K 棒、去重並濾除異常價格
    master_csv = tmp_path / "tmf_full_2026.csv"

    idx1 = pd.date_range("2026-12-23 09:00", periods=2, freq="5min")
    df1 = pd.DataFrame(
        {"Open": [37300, 37310], "High": [37320, 37330], "Low": [37290, 37300], "Close": [37310, 37320], "Volume": [10, 20]},
        index=idx1,
    )
    assert consolidate_kbars_to_master(df1, master_csv) == 2

    # 含 1 筆重疊、1 筆新資料、1 筆異常低價（應被過濾）
    idx2 = pd.DatetimeIndex(["2026-12-23 09:05:00", "2026-12-23 09:10:00", "2026-12-23 09:15:00"])
    df2 = pd.DataFrame(
        {"Open": [37310, 37320, 40.0], "High": [37335, 37340, 41.0], "Low": [37300, 37315, 39.0], "Close": [37325, 37335, 40.5], "Volume": [25, 30, 5]},
        index=idx2,
    )
    total = consolidate_kbars_to_master(df2, master_csv)
    assert total == 3

    saved = pd.read_csv(master_csv, index_col=0, parse_dates=True)
    assert len(saved) == 3
    assert saved.loc[pd.Timestamp("2026-12-23 09:05:00"), "Close"] == 37325.0
