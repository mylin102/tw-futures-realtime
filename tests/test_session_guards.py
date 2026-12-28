"""長駐模擬器的過舊 K 棒、收盤平倉價、交易日過濾與持倉持久化。"""
from datetime import datetime
from types import SimpleNamespace

import pandas as pd
import pytest

from squeeze_futures.engine.simulator import PaperTrader
from squeeze_futures.utils.session_guards import (
    is_bar_fresh,
    session_close_exit_price,
    trades_for_session,
)


def test_old_bar_is_not_fresh():
    now = datetime(2026, 12, 28, 8, 45)
    assert not is_bar_fresh(pd.Timestamp("2026-12-25 05:00"), now, 600)
    assert is_bar_fresh(pd.Timestamp("2026-12-28 08:40"), now, 600)


def test_close_exit_price_falls_back_in_order():
    quote = SimpleNamespace(is_valid=True, bid=100.0, ask=102.0)
    stale = SimpleNamespace(is_valid=False, bid=None, ask=None)
    assert session_close_exit_price(1, quote, 90.0, 80.0) == (100.0, "BBO")
    assert session_close_exit_price(-1, quote, 90.0, 80.0) == (102.0, "BBO")
    assert session_close_exit_price(1, stale, 90.0, 80.0) == (89.0, "LAST_PRICE")
    assert session_close_exit_price(-1, None, 90.0, 80.0) == (91.0, "LAST_PRICE")
    assert session_close_exit_price(1, None, None, 80.0) == (80.0, "ENTRY_PRICE")


def test_trades_for_session_uses_trading_day():
    trades = [
        {"id": "prev_night", "exit_time": datetime(2026, 12, 23, 17, 0)},
        {"id": "day", "exit_time": datetime(2026, 12, 24, 10, 0)},
        {"id": "next_night", "exit_time": datetime(2026, 12, 24, 16, 0)},
    ]
    assert [t["id"] for t in trades_for_session(trades, "20261224")] == ["prev_night", "day"]


def test_open_position_survives_restart(tmp_path):
    path = str(tmp_path / "state.json")
    first = PaperTrader(ticker="TMF")
    first.execute_signal("BUY", 38000.0, pd.Timestamp("2026-12-28 15:20"), lots=1, stop_loss=60)
    first.save_state(path, extra={"last_price": 38010.0})

    second = PaperTrader(ticker="TMF")
    assert second.load_state(path) == {"last_price": 38010.0}
    assert (second.position, second.entry_price, second.current_stop_loss) == (1, 38000.0, 37940.0)
    assert second.entry_time == datetime(2026, 12, 28, 15, 20)
    second.execute_signal("EXIT", 38100.0, datetime(2026, 12, 28, 16, 0))
    second.save_state(path)

    third = PaperTrader(ticker="TMF")
    third.load_state(path)
    assert third.position == 0
    assert third.trades[0]["exit_time"] == datetime(2026, 12, 28, 16, 0)
    assert third.balance == second.balance
    assert PaperTrader(ticker="MXF").load_state(path) is None


def test_incomplete_state_file_leaves_trader_untouched(tmp_path):
    path = tmp_path / "state.json"
    path.write_text('{"ticker": "TMF", "balance": 1, "position": 1}')
    trader = PaperTrader(ticker="TMF")
    with pytest.raises(KeyError):
        trader.load_state(str(path))
    assert (trader.position, trader.balance) == (0, 100000)
