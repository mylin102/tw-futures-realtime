from datetime import datetime

import pandas as pd

from squeeze_futures.data.clean_bars import fetch_1m_bars, save_session


def _bars(start, periods, close=100.0):
    idx = pd.date_range(start, periods=periods, freq="1min")
    return pd.DataFrame(
        {"Open": close, "High": close + 1, "Low": close - 1, "Close": close, "Volume": 1}, index=idx
    )


def _full_day():
    # 交易日 2026-12-29：12/28 夜盤 + 12/29 日盤
    return pd.concat([_bars("2026-12-28 15:01", 840), _bars("2026-12-29 08:46", 300)])


def test_full_session_is_complete_and_excludes_other_days(tmp_path):
    df = pd.concat([_bars("2026-12-28 08:46", 300), _full_day(), _bars("2026-12-29 15:01", 10)])
    report = save_session(df, "20261229", "TMFA7", tmp_path, datetime(2026, 12, 29, 13, 46))
    assert (report["day_bars"], report["night_bars"], report["complete"]) == (300, 840, True)
    saved = pd.read_csv(tmp_path / "20261229_TMFA7.csv")
    assert len(saved) == 1140
    assert set(saved["trading_day"]) == {20261229}


def test_refetch_overwrites_but_never_shrinks(tmp_path):
    now = datetime(2026, 12, 29, 13, 46)
    night = _bars("2026-12-28 15:01", 840)
    assert save_session(night, "20261229", "TMFA7", tmp_path, now)["complete"] is False
    assert save_session(_full_day(), "20261229", "TMFA7", tmp_path, now)["complete"] is True
    assert save_session(night, "20261229", "TMFA7", tmp_path, now) is None
    log = pd.read_csv(tmp_path / "quality.csv")
    assert len(log) == 1 and bool(log["complete"][0])


def test_bad_bar_is_flagged_not_removed(tmp_path):
    df = _full_day()
    df.iloc[0, df.columns.get_loc("Low")] = 500.0
    report = save_session(df, "20261229", "TMFA7", tmp_path, datetime(2026, 12, 29, 13, 46))
    assert report["bad_ohlc"] == 1 and report["complete"] is False
    assert len(pd.read_csv(tmp_path / "20261229_TMFA7.csv")) == 1140


def test_fetch_passes_explicit_end():
    seen = {}

    class Api:
        def kbars(self, contract, start, end):
            seen.update(start=start, end=end)
            return {"ts": [], "Open": [], "High": [], "Low": [], "Close": [], "Volume": []}

    assert fetch_1m_bars(Api(), object(), datetime(2026, 12, 29, 13, 46)).empty
    assert seen == {"start": "2026-12-15", "end": "2027-01-01"}
