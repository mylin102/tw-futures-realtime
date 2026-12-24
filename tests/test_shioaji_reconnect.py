"""
Shioaji 連線事件監聽（event_callback）與斷線自動重連（reconnect）單元測試
"""
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock

from squeeze_futures.data.shioaji_client import ShioajiClient, is_contract_expired


def test_quote_event_marks_dropped_and_resubscribes_on_recovery():
    # 驗證 event_code=12 標記斷線、event_code=13 清除斷線並重訂 BidAsk、event_code=20 強制重訂
    client = ShioajiClient.__new__(ShioajiClient)
    client.api = MagicMock()
    client.is_logged_in = True
    client.connection_dropped = False
    con = SimpleNamespace(code="TMFA7")
    client._bidask_contracts = {"TMFA7": con}
    client.subscribe_bidask = MagicMock(return_value=True)

    client._handle_quote_event(0, 12, "session down", "RECONNECTING")
    assert client.connection_dropped is True

    client._handle_quote_event(0, 13, "session up", "RECONNECTED")
    assert client.connection_dropped is False
    client.subscribe_bidask.assert_called_once_with(con)

    client._handle_quote_event(0, 20, "gd fail", "REPUBLISH_UNACKED")
    assert client.subscribe_bidask.call_count == 2


def test_reconnect_rebuilds_api_instance_and_restores_bidask():
    # 驗證 reconnect() 會先 logout 舊連線、建立全新 Shioaji 實例、重新登入、重掛 event_callback 並重訂五檔
    client = ShioajiClient.__new__(ShioajiClient)
    old_api = MagicMock()
    client.api = old_api
    client.is_logged_in = True
    client.connection_dropped = True
    client._latest_bbo = {"TMFA7": object()}
    client._bidask_contracts = {}
    import threading
    client._reconnect_lock = threading.Lock()

    new_api = MagicMock()
    new_contract = SimpleNamespace(code="TMFA7")
    sleep_calls = []

    # 模擬第一次登入失敗、第二次成功，確認退避重試運作正常
    login_results = iter([False, True])
    client.login = MagicMock(side_effect=lambda **kw: setattr(client, "is_logged_in", next(login_results)) or client.is_logged_in)
    client.setup_event_callback = MagicMock(return_value=True)
    client.get_futures_contract = MagicMock(return_value=new_contract)
    client.subscribe_bidask = MagicMock(return_value=True)

    result = client.reconnect(
        "TMF",
        resubscribe_bidask=True,
        max_attempts=3,
        backoff_seconds=(5, 15, 30),
        api_factory=lambda: new_api,
        sleep_fn=lambda s: sleep_calls.append(s),
    )

    assert result is new_contract
    assert client.api is new_api
    assert client.connection_dropped is False
    assert sleep_calls == [5]
    old_api.logout.assert_called()
    client.setup_event_callback.assert_called_once()
    client.subscribe_bidask.assert_called_once_with(new_contract)


def test_settlement_rollover_switches_contract_at_1330():
    # 驗證結算日 13:29 仍選當月 TMFA7，13:30 自動換月切到次月 TMFB7
    assert is_contract_expired("2027/01/20", now=datetime(2027, 1, 20, 13, 29)) is False
    assert is_contract_expired("2027/01/20", now=datetime(2027, 1, 20, 13, 30)) is True

    client = ShioajiClient.__new__(ShioajiClient)
    client.is_logged_in = True
    c_jan = SimpleNamespace(code="TMFA7", delivery_month="202701", delivery_date="2027/01/20")
    c_feb = SimpleNamespace(code="TMFB7", delivery_month="202702", delivery_date="2027/02/17")
    client.api = SimpleNamespace(Contracts=SimpleNamespace(Futures=SimpleNamespace(TMF=[c_feb, c_jan])))

    before = client.get_futures_contract("TMF", now=datetime(2027, 1, 20, 13, 29))
    after = client.get_futures_contract("TMF", now=datetime(2027, 1, 20, 13, 30))
    assert before.code == "TMFA7"
    assert after.code == "TMFB7"


def test_reconnect_aborts_when_daily_quota_is_low():
    # 驗證剩餘流量低於 25MB 時，reconnect() 直接中止避免反覆 fetch_contract 燒光配額
    import threading

    client = ShioajiClient.__new__(ShioajiClient)
    client.api = MagicMock()
    client.api.usage.return_value = SimpleNamespace(remaining_bytes=10 * 1024 * 1024)  # 僅剩 10MB
    client.is_logged_in = True
    client.connection_dropped = True
    client._reconnect_lock = threading.Lock()

    factory = MagicMock()
    res = client.reconnect("TMF", min_remaining_mb=25.0, api_factory=factory)
    assert res is None
    factory.assert_not_called()
