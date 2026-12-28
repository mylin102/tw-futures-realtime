"""api.kbars() 必須在每次呼叫時明確帶入 end，避免沿用 Shioaji 匯入時固定的預設值。"""
from datetime import datetime
from unittest.mock import MagicMock

import pytest

from squeeze_futures.data.shioaji_client import ShioajiClient


@pytest.mark.parametrize("call", [
    lambda c: c.get_multi_tf_klines("TMF", force_refresh=True),
    lambda c: c.get_kline("TMF", "5m"),
])
def test_kbars_passes_current_end_date(call):
    client = ShioajiClient.__new__(ShioajiClient)
    client.is_logged_in = True
    client._kbar_1m_cache = {}
    client._last_kbars_fetch_at = {}
    client.api = MagicMock()
    client.api.kbars.return_value = {}
    client.get_futures_contract = lambda ticker: object()

    call(client)

    end = client.api.kbars.call_args.kwargs["end"]
    assert end >= datetime.now().strftime("%Y-%m-%d")
