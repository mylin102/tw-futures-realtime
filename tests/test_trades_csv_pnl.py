"""CSV export must carry realized PnL, not zeros, for both old and new trade records."""
import pandas as pd
import pytest

from squeeze_futures.data.data_storage import DataStorage


def _export(tmp_path, monkeypatch, trades):
    monkeypatch.chdir(tmp_path)
    storage = DataStorage("TMF")
    storage.trades = trades
    storage._save_trades_csv()
    return pd.read_csv(next(storage.trade_dir.glob("*_trades.csv")))


def test_new_record_fields_are_exported(tmp_path, monkeypatch):
    df = _export(tmp_path, monkeypatch, [
        {"timestamp": "2026-12-23 17:40:00", "type": "EXIT", "price": 37634.0, "lots": 1,
         "pnl": -715.04, "pnl_cash": -715.04, "pnl_pts": -14.0, "reason": "STOP_LOSS"},
    ])
    assert df.loc[0, "pnl_cash"] == pytest.approx(-715.04)
    assert df.loc[0, "pnl_pts"] == pytest.approx(-14.0)


def test_legacy_record_with_only_pnl_is_not_zeroed(tmp_path, monkeypatch):
    df = _export(tmp_path, monkeypatch, [
        {"timestamp": "2026-12-23 19:50:00", "type": "EXIT", "price": 37715.0, "lots": 1,
         "pnl": -685.07, "reason": "STOP_LOSS"},
    ])
    assert df.loc[0, "pnl_cash"] == pytest.approx(-685.07)


def test_points_fallback_to_pnl_points(tmp_path, monkeypatch):
    df = _export(tmp_path, monkeypatch, [
        {"timestamp": "t", "type": "EXIT", "price": 1.0, "lots": 1,
         "pnl_cash": -100.0, "pnl_points": -2.0},
    ])
    assert df.loc[0, "pnl_pts"] == pytest.approx(-2.0)
    assert df.loc[0, "pnl_cash"] == pytest.approx(-100.0)
