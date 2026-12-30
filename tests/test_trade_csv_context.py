import pandas as pd

from squeeze_futures.data.data_storage import DataStorage


def test_csv_keeps_execution_time_and_quote(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    storage = DataStorage("TMF")
    storage.save_trade({"type": "BUY", "price": 38770.0, "lots": 1, "exec_time": "2026-12-29 08:56:01",
                        "bid": 38769.0, "ask": 38770.0, "quote_time": "2026-12-29 08:56:00.500",
                        "bbo_quality": "BBO_VALID"})
    storage.save_trade({"type": "EXIT", "price": 38710.0, "lots": 1})  # 舊格式紀錄也要能寫
    df = pd.read_csv(next((tmp_path / "exports" / "trades").glob("*.csv")))
    assert (df.exec_time[0], df.bid[0], df.ask[0]) == ("2026-12-29 08:56:01", 38769.0, 38770.0)
    assert pd.isna(df.bid[1])
