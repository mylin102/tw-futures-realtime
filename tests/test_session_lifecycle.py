"""
休市登出不佔線、開盤前自動登入與 451 退避重試生命週期單元測試
"""
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock

from scripts.daily_simulation import (
    connect_for_session,
    disconnect_for_off_hours,
    is_preopen_window,
    should_hold_session,
)
from squeeze_futures.data.shioaji_client import ShioajiClient


def test_preopen_and_session_holding_windows():
    # 日盤前（08:42~08:44）與夜盤前（14:57~14:59）才提前登入，其餘休市時間不佔線
    assert is_preopen_window(datetime(2026, 12, 24, 8, 41)) is False
    assert should_hold_session(datetime(2026, 12, 24, 8, 41)) is False

    assert is_preopen_window(datetime(2026, 12, 24, 8, 42)) is True
    assert should_hold_session(datetime(2026, 12, 24, 8, 42)) is True

    assert is_preopen_window(datetime(2026, 12, 24, 8, 45)) is False
    assert should_hold_session(datetime(2026, 12, 24, 8, 45)) is True

    # 收盤後（13:45~14:56 與 05:00~08:41）應為休市不佔線
    assert should_hold_session(datetime(2026, 12, 24, 13, 45)) is False
    assert should_hold_session(datetime(2026, 12, 24, 14, 56)) is False
    assert is_preopen_window(datetime(2026, 12, 24, 14, 57)) is True
    assert should_hold_session(datetime(2026, 12, 24, 14, 57)) is True
    assert should_hold_session(datetime(2026, 12, 24, 5, 0)) is False
    # 週六休市不佔線
    assert should_hold_session(datetime(2026, 12, 26, 10, 0)) is False


def test_disconnect_refuses_while_holding_position_and_logs_out_when_flat():
    # 持倉中絕對禁止直接登出
    shioaji = MagicMock()
    shioaji.is_logged_in = True
    contract = SimpleNamespace(code="TMFA7")
    writer = MagicMock()
    trader_open = SimpleNamespace(position=1)

    assert disconnect_for_off_hours(shioaji, contract, writer, trader_open) is False
    shioaji.logout.assert_not_called()
    writer.close.assert_not_called()

    # 空倉時應依序關閉 writer、退訂 BidAsk、呼叫 logout()
    trader_flat = SimpleNamespace(position=0)
    assert disconnect_for_off_hours(shioaji, contract, writer, trader_flat) is True
    writer.close.assert_called_once()
    shioaji.unsubscribe_bidask.assert_called_once_with(contract)
    shioaji.logout.assert_called_once()


def test_shioaji_logout_unsubscribes_bidask_and_clears_caches():
    # 驗證 ShioajiClient.logout() 會先退訂所有 BidAsk 並清空快取、標記未登入
    client = ShioajiClient.__new__(ShioajiClient)
    client.api = MagicMock()
    client.is_logged_in = True
    client.connection_dropped = True
    con = SimpleNamespace(code="TMFA7")
    client._bidask_contracts = {"TMFA7": con}
    client._kbar_callbacks = {}
    client._tick_callbacks = {}
    client._latest_bbo = {"TMFA7": object()}
    client._kbar_1m_cache = {"TMF": object()}
    client._last_kbars_fetch_at = {"TMF": 123.0}
    client.unsubscribe_bidask = MagicMock(return_value=True)

    client.logout()

    client.unsubscribe_bidask.assert_called_once_with(con)
    client.api.logout.assert_called_once()
    assert client.is_logged_in is False
    assert client.connection_dropped is False
    assert client._bidask_contracts == {}
    assert client._kbar_1m_cache == {}


def test_login_backs_off_on_451_too_many_connections(monkeypatch):
    # 驗證 451 Too Many Connections 會以 30s -> 60s 漸進退避，而非瘋狂重試
    monkeypatch.setenv("SHIOAJI_API_KEY", "dummy_key")
    monkeypatch.setenv("SHIOAJI_SECRET_KEY", "dummy_secret")

    client = ShioajiClient.__new__(ShioajiClient)
    client.api = MagicMock()
    client.api.login.side_effect = RuntimeError("{'status_code': 451, 'detail': 'Too Many Connections.'}")
    client.is_logged_in = False
    client.connection_dropped = False

    sleeps = []
    ok = client.login(retries=3, retry_delay=10, sleep_fn=lambda s: sleeps.append(s))

    assert ok is False
    assert sleeps == [30, 60]
    assert client.is_logged_in is False


def test_connect_for_session_retries_with_backoff_and_succeeds(monkeypatch):
    # 驗證開盤前 connect_for_session 在暫時登入失敗後會退避重試並恢復五檔訂閱，不會崩潰退出
    import shioaji as sj_mod

    monkeypatch.setattr(sj_mod, "Shioaji", lambda: MagicMock())
    shioaji = MagicMock()
    shioaji.is_logged_in = False
    shioaji.api = None
    contract = SimpleNamespace(code="TMFA7")

    attempts = iter([False, True])

    def _fake_login(**kwargs):
        ok = next(attempts)
        shioaji.is_logged_in = ok
        return ok

    shioaji.login.side_effect = _fake_login
    shioaji.get_futures_contract.return_value = contract
    shioaji.subscribe_bidask.return_value = True

    sleeps = []
    res = connect_for_session(
        shioaji,
        "TMF",
        use_bbo_sim=True,
        backoff_seconds=(15, 30, 60),
        sleep_fn=lambda s: sleeps.append(s),
    )

    assert res is contract
    assert sleeps == [15]
    shioaji.setup_event_callback.assert_called_once()
    shioaji.subscribe_bidask.assert_called_once_with(contract)
