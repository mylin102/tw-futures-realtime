"""
Shioaji 連線事件監聽（event_callback）與斷線自動重連（reconnect）單元測試
"""
from types import SimpleNamespace
from unittest.mock import MagicMock

from squeeze_futures.data.shioaji_client import ShioajiClient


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
