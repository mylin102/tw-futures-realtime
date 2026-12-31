import json
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from weekly_review import build_report  # noqa: E402


def test_report_pairs_trades_and_lists_data_gaps(tmp_path):
    trades = tmp_path / "exports" / "trades"
    trades.mkdir(parents=True)
    (trades / "TMF_20261224_trades.json").write_text(json.dumps([
        {"type": "SELL"}, {"type": "EXIT", "pnl_cash": -999.0, "pnl_pts": -99}]))
    (trades / "TMF_20261229_trades.json").write_text(json.dumps([
        {"type": "BUY", "exec_time": "2027-01-04 08:55:14"},
        {"type": "EXIT", "exec_time": "2027-01-04 08:57:15", "pnl_cash": -655.5, "pnl_pts": -60,
         "reason": "STOP_LOSS"}]))
    clean = tmp_path / "data" / "clean" / "TMF_1m"
    clean.mkdir(parents=True)
    (clean / "quality.csv").write_text(
        "trading_day,contract,day_bars,night_bars,bad_ohlc,complete,fetched_at\n"
        "20261229,TMFA7,300,840,0,True,x\n20261230,TMFA7,0,840,0,False,x\n")
    (clean / "20261229_TMFA7.csv").write_text("ts")
    (clean / "20261230_TMFA7.csv").write_text("ts")

    report = build_report(tmp_path, date(2027, 1, 2))

    assert "累計（2026-12-31 09:48 起）：1 筆，0 勝 1 敗，-60 點" in report
    assert "持倉中位數 2 分" in report
    assert "2026-12-30 TMFA7 不完整" in report and "2026-12-31 缺檔" in report
    assert "2027-01-02" not in report.split("1 分 K 資料：")[1].split("\n")[0]


def test_partial_exits_next_week_file_and_bad_quality_rows(tmp_path):
    trades = tmp_path / "exports" / "trades"
    trades.mkdir(parents=True)
    # 週五夜盤的成交歸屬下週一的檔案
    (trades / "TMF_20270104_trades.json").write_text(json.dumps([
        {"type": "BUY", "exec_time": "2027-01-01 15:05:00"},
        {"type": "PARTIAL_EXIT", "pnl_cash": 100.0, "pnl_pts": 10, "lots": 1},
        {"type": "EXIT", "exec_time": "2027-01-01 15:08:00", "pnl_cash": -50.0, "pnl_pts": -5, "lots": 1},
        {"type": "BUY"}, {"type": "SELL"}]))
    clean = tmp_path / "data" / "clean" / "TMF_1m"
    clean.mkdir(parents=True)
    (clean / "quality.csv").write_text(
        "trading_day,contract,complete\n20261229,TMFA7,True\n20261229,TMFB7,False\nbroken\n")
    (clean / "20261229_TMFB7.csv").write_text("ts")

    report = build_report(tmp_path, date(2027, 1, 2))

    assert "本週：1 筆，1 勝 0 敗，+5 點，+50 元" in report
    assert "1 筆進場沒有對應的出場紀錄" in report
    assert "TMFA7 資料檔不存在" in report and "TMFB7 不完整" in report
    assert "quality.csv 第 4 行無法解析" in report
    assert "本週：沒有成交" in build_report(tmp_path, date(2027, 1, 9))


def test_trades_before_the_bar_fix_are_reported_separately(tmp_path):
    trades = tmp_path / "exports" / "trades"
    trades.mkdir(parents=True)
    (trades / "TMF_20261231_trades.json").write_text(json.dumps([
        {"type": "BUY", "exec_time": "2026-12-30 19:30:00"},
        {"type": "EXIT", "exec_time": "2026-12-30 20:40:00", "pnl_cash": 100.0, "pnl_pts": 10}]))

    report = build_report(tmp_path, date(2027, 1, 2))

    assert "累計（2026-12-31 09:48 起）：沒有成交" in report
    assert "舊 K 棒期間（不併入）：1 筆" in report
