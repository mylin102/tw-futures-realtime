from datetime import datetime

import pandas as pd

from squeeze_futures.data.clean_bars import quality_of
from squeeze_futures.data.shioaji_client import ShioajiClient
from squeeze_futures.utils.date_utils import kbar_session


def test_session_boundaries():
    cases = {"08:45": "OFF", "08:46": "DAY", "13:45": "DAY", "13:46": "OFF", "15:00": "OFF",
             "15:01": "NIGHT", "00:00": "NIGHT", "05:00": "NIGHT", "05:01": "OFF"}
    for text, expected in cases.items():
        assert kbar_session(datetime.fromisoformat(f"2026-12-31 {text}")) == expected, text


def _bars(idx):
    return pd.DataFrame({"Open": 100.0, "High": 101.0, "Low": 99.0, "Close": 100.0, "Volume": 1}, index=idx)


def test_off_session_minute_does_not_break_completeness():
    idx = pd.date_range("2026-12-30 15:01", periods=840, freq="1min").append(
        pd.date_range("2026-12-31 08:46", periods=301, freq="1min"))
    report = quality_of(_bars(idx))
    assert (report["day_bars"], report["night_bars"], report["off_session_bars"]) == (300, 840, 1)
    assert report["complete"] is True
    off = _bars(idx)
    off.loc[pd.Timestamp("2026-12-31 13:46"), "Low"] = -1.0
    assert quality_of(off)["complete"] is True


def test_live_bars_ignore_off_session_minute_but_use_it_to_release_the_last_bar():
    idx = pd.date_range("2026-12-31 13:41", "2026-12-31 13:46", freq="1min")

    class Api:
        def kbars(self, contract, start, end=None):
            return {"ts": idx, **{c: _bars(idx)[c].values for c in _bars(idx).columns}}

    client = ShioajiClient()
    client.api = Api()
    client.is_logged_in = True
    client.get_futures_contract = lambda ticker: object()
    bars = client.get_multi_tf_klines("TMF", intervals=("5m",))["5m"]
    assert list(bars.index) == [pd.Timestamp("2026-12-31 13:45")]


def test_failed_snapshot_is_retried_only_after_the_cooldown(monkeypatch):
    from squeeze_futures.data import shioaji_client as module

    clock = [1000.0]
    monkeypatch.setattr(module.time, "time", lambda: clock[0])
    calls = []

    class Api:
        def snapshots(self, contracts):
            calls.append(1)
            raise RuntimeError("down")

    class Contract:
        code = "TMFA7"

    client = ShioajiClient()
    client.api = Api()
    client.is_logged_in = True
    for _ in range(5):
        assert client.get_bbo_quote(Contract()).is_valid is False
    assert len(calls) == 1
    clock[0] += module.SNAPSHOT_MIN_INTERVAL_SECS
    client.get_bbo_quote(Contract())
    assert len(calls) == 2
