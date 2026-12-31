import pandas as pd

from squeeze_futures.data.shioaji_client import ShioajiClient


class DummyAPI:
    def kbars(self, contract, start, end=None):
        idx = pd.date_range("2026-03-27 08:46", periods=6, freq="1min")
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
        def kbars(self, contract, start, end=None):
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
    # DummyAPI 有 ts 08:46~08:51 共 6 根 1m（ts 為分鐘終點）：
    # 08:50 的 5m 桶（08:46~08:50）已完整保留，08:55 的未完成桶（只有 08:51）應被 closed_only 過濾掉
    assert len(res1["5m"]) == 1
    assert res1["5m"].index[-1] == pd.Timestamp("2026-03-27 08:50:00")
    assert len(res2["5m"]) == 1


def test_get_multi_tf_klines_blocks_incomplete_bucket_from_stale_cache():
    # 模擬 120s 快取只抓到 10:03（缺少 10:04）：即使現在已過 10:05，10:05 桶因 last_1m_ts=10:03 < 10:05 必須被擋掉
    class StaleCacheAPI:
        def kbars(self, contract, start, end=None):
            idx = pd.date_range("2026-12-24 09:56", "2026-12-24 10:03", freq="1min")
            n = len(idx)
            return {
                "ts": idx,
                "Open": [38000.0] * n,
                "High": [38010.0] * n,
                "Low": [37990.0] * n,
                "Close": [38005.0] * n,
                "Volume": [10] * n,
            }

    client = ShioajiClient()
    client.api = StaleCacheAPI()
    client.is_logged_in = True
    client.get_futures_contract = lambda ticker: object()

    res = client.get_multi_tf_klines("TMF", intervals=("5m",), closed_only=True)
    # 10:00 桶（09:56~10:00）已收齊（last_1m_ts=10:03），但 10:05 桶缺 10:04、10:05 應被排除
    assert list(res["5m"].index) == [pd.Timestamp("2026-12-24 10:00:00")]


def _client_with_minutes(start, end):
    class Api:
        def kbars(self, contract, start_=None, end_=None, **kwargs):
            idx = pd.date_range(*span, freq="1min")
            values = [float(38000 + i) for i in range(len(idx))]
            return {"ts": idx, "Open": values, "High": values, "Low": values, "Close": values,
                    "Volume": [1] * len(idx)}

    span = (start, end)
    client = ShioajiClient()
    client.api = Api()
    client.is_logged_in = True
    client.get_futures_contract = lambda ticker: object()
    return client


def test_five_minute_bar_contains_the_minute_that_ends_on_its_label():
    client = _client_with_minutes("2026-12-24 08:56", "2026-12-24 09:01")
    bar = client.get_multi_tf_klines("TMF", intervals=("5m",))["5m"].loc[pd.Timestamp("2026-12-24 09:00")]
    assert (bar["Open"], bar["Close"], bar["Volume"]) == (38000.0, 38004.0, 5)


def test_bucket_waits_for_a_later_minute():
    end = pd.Timestamp("2026-12-24 09:00")
    for last_minute, expected in (("2026-12-24 09:00", []), ("2026-12-24 09:01", [end])):
        client = _client_with_minutes("2026-12-24 08:56", last_minute)
        assert list(client.get_multi_tf_klines("TMF", intervals=("5m",))["5m"].index) == expected
