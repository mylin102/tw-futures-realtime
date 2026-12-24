import pandas as pd

from squeeze_futures.data.shioaji_client import ShioajiClient


class DummyAPI:
    def kbars(self, contract, start):
        idx = pd.date_range("2026-03-27 08:45", periods=6, freq="1min")
        return {
            "ts": idx,
            "Open": [100, 101, 102, 103, 104, 105],
            "High": [101, 102, 103, 104, 105, 106],
            "Low": [99, 100, 101, 102, 103, 104],
            "Close": [100.5, 101.5, 102.5, 103.5, 104.5, 105.5],
            "Volume": [1, 2, 3, 4, 5, 6],
        }


def test_get_kline_resamples_requested_interval():
    client = ShioajiClient()
    client.api = DummyAPI()
    client.is_logged_in = True
    client.get_futures_contract = lambda ticker: object()

    result = client.get_kline("TMF", interval="5m")

    assert len(result) == 2
    first = result.iloc[0]
    second = result.iloc[1]

    assert first["Open"] == 100
    assert first["High"] == 105
    assert first["Low"] == 99
    assert first["Close"] == 104.5
    assert first["Volume"] == 15
    assert second["Open"] == 105
    assert second["High"] == 106
    assert second["Low"] == 104
    assert second["Close"] == 105.5
    assert second["Volume"] == 6


def test_get_multi_tf_klines_caches_and_rate_limits():
    # 驗證 get_multi_tf_klines 會在 120s 限流內重用記憶體快取，一次抓取即可產出 5m/15m/1h
    calls = []

    class CountingAPI(DummyAPI):
        def kbars(self, contract, start):
            calls.append(start)
            return super().kbars(contract, start)

    client = ShioajiClient()
    client.api = CountingAPI()
    client.is_logged_in = True
    client.get_futures_contract = lambda ticker: object()

    res1 = client.get_multi_tf_klines("TMF", intervals=("5m", "15m", "1h"), min_fetch_interval_secs=120.0)
    res2 = client.get_multi_tf_klines("TMF", intervals=("5m", "15m", "1h"), min_fetch_interval_secs=120.0)

    # 兩次呼叫 3 個週期只應打過 1 次 api.kbars()
    assert len(calls) == 1
    assert set(res1.keys()) == {"5m", "15m", "1h"}
    assert len(res1["5m"]) == 2
    assert len(res2["5m"]) == 2
