"""
真實 Bid/Ask（BBO）穿價模擬成交器單元測試
"""
from datetime import datetime, timedelta
from types import SimpleNamespace

from squeeze_futures.engine.bbo_execution import (
    BBOExecutionSimulator,
    BBOQuote,
    extract_bbo,
)


def test_extract_bbo_supports_bidask_lists_and_never_fakes_from_close():
    # Shioaji BidAskFOPv1 五檔陣列應正確提取買一/賣一並分類為 BBO_VALID
    now = datetime(2026, 12, 23, 15, 5, 0)
    bidask = SimpleNamespace(
        bid_price=[37380.0, 37379.0],
        ask_price=[37382.0, 37383.0],
        bid_volume=[15, 20],
        ask_volume=[12, 18],
    )
    q = extract_bbo(bidask, now=now)
    assert q.is_valid is True
    assert q.bid == 37380.0
    assert q.ask == 37382.0
    assert q.spread == 2.0

    # 僅有 close/last 時絕不偽造假 BBO，應回傳 TICK_ONLY
    tick_only = SimpleNamespace(close=37381.0)
    q_tick = extract_bbo(tick_only, now=now)
    assert q_tick.is_valid is False
    assert q_tick.quality == "TICK_ONLY"

    # bid > ask 的異常報價應標記為 DATA_QUALITY_BLOCKED
    inverted = SimpleNamespace(bid=37385.0, ask=37380.0)
    q_inv = extract_bbo(inverted, now=now)
    assert q_inv.is_valid is False
    assert q_inv.quality == "DATA_QUALITY_BLOCKED"


def test_bbo_entry_crosses_spread_and_enforces_guards():
    # 進場穿價：BUY 吃 ask、SELL 吃 bid；價差過寬或報價過期則拒絕進場
    now = datetime(2026, 12, 23, 15, 10, 0)
    sim = BBOExecutionSimulator(max_spread_pts=5.0, max_quote_age_secs=15.0)
    good = BBOQuote(bid=37380.0, ask=37382.0, quality="BBO_VALID", timestamp=now)

    buy_fill, buy_note = sim.simulate_entry("BUY", good, now=now)
    sell_fill, sell_note = sim.simulate_entry("SELL", good, now=now)
    assert buy_fill == 37382.0
    assert "BBO_ASK" in buy_note
    assert sell_fill == 37380.0
    assert "BBO_BID" in sell_note

    # 價差 8 點 > 5 點上限應拒單
    wide = BBOQuote(bid=37380.0, ask=37388.0, quality="BBO_VALID", timestamp=now)
    fill, reason = sim.simulate_entry("BUY", wide, now=now)
    assert fill is None
    assert reason.startswith("REJECT_WIDE_SPREAD")

    # 過期 20 秒 > 15 秒上限應拒單
    stale = BBOQuote(bid=37380.0, ask=37382.0, quality="BBO_VALID", timestamp=now - timedelta(seconds=20))
    fill, reason = sim.simulate_entry("BUY", stale, now=now)
    assert fill is None
    assert reason == "REJECT_STALE_BBO"


def test_bbo_stop_loss_captures_real_gap_slippage():
    # 多單停損設 37320，若 bid 跳空跌到 37317，應以真實 bid=37317 成交（反映 3 點滑價）
    now = datetime(2026, 12, 23, 15, 20, 0)
    sim = BBOExecutionSimulator()
    q_gap_down = BBOQuote(bid=37317.0, ask=37320.0, quality="BBO_VALID", timestamp=now)

    sl_fill, sl_info = sim.check_stop_loss_fill(1, 37320.0, q_gap_down, now=now)
    assert sl_fill == 37317.0
    assert "slip=3.0" in sl_info

    # 空單停損設 37440，若 ask 跳空漲到 37444，應以真實 ask=37444 成交（反映 4 點滑價）
    q_gap_up = BBOQuote(bid=37441.0, ask=37444.0, quality="BBO_VALID", timestamp=now)
    sl_fill_s, sl_info_s = sim.check_stop_loss_fill(-1, 37440.0, q_gap_up, now=now)
    assert sl_fill_s == 37444.0
    assert "slip=4.0" in sl_info_s


def test_bbo_take_profit_requires_opposite_book_to_reach_limit():
    # 多單停利 37560：只有 ask 到 37561 但 bid 還在 37559 時不應成交；bid >= 37560 才以 37560 成交
    now = datetime(2026, 12, 23, 15, 30, 0)
    sim = BBOExecutionSimulator()

    q_not_yet = BBOQuote(bid=37559.0, ask=37561.0, quality="BBO_VALID", timestamp=now)
    tp_fill, _ = sim.check_take_profit_fill(1, 37380.0, 180.0, q_not_yet, now=now)
    assert tp_fill is None

    q_hit = BBOQuote(bid=37560.0, ask=37562.0, quality="BBO_VALID", timestamp=now)
    tp_fill, tp_info = sim.check_take_profit_fill(1, 37380.0, 180.0, q_hit, now=now)
    assert tp_fill == 37560.0
    assert "BBO_TP_LMT" in tp_info
