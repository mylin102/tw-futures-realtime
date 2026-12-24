"""
3:1 盈虧比模擬策略（fired_only + 1h EMA60 + MTF Score>=70 + VWAP + 固定 SL60/TP180）單元測試
"""
import sys
from pathlib import Path
import pandas as pd

# 將專案根目錄加入 sys.path 以便匯入 scripts.daily_simulation
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.daily_simulation import check_take_profit, drop_unclosed_bars, evaluate_entry_signal


def _make_bar_df(
    ts: str,
    *,
    close: float = 33000.0,
    open_: float = 32980.0,
    vwap: float = 32950.0,
    ema_filter: float = 32900.0,
    sqz_on: bool = False,
    fired: bool = True,
    mom_state: int = 3,
) -> pd.DataFrame:
    """建立單根測試用 K 棒 DataFrame"""
    idx = pd.DatetimeIndex([pd.Timestamp(ts)])
    return pd.DataFrame(
        {
            "Open": [open_],
            "High": [close + 10],
            "Low": [close - 10],
            "Close": [close],
            "Volume": [100],
            "vwap": [vwap],
            "ema_filter": [ema_filter],
            "sqz_on": [sqz_on],
            "fired": [fired],
            "mom_state": [mom_state],
            "is_new_high": [False],
            "is_new_low": [False],
            "in_bull_pb_zone": [False],
            "in_bear_pb_zone": [False],
            "opening_bullish": [False],
            "opening_bearish": [False],
        },
        index=idx,
    )


def _rr3_configs():
    """回傳與 config/trade_config.yaml 一致的 3:1 策略設定"""
    strategy = {
        "entry_score": 70,
        "fired_only": True,
        "strict_momentum": True,
        "use_vwap_entry": True,
        "use_1h_ema_filter": True,
        "use_pullback": False,
        "use_squeeze": True,
        "use_trend_breakout": False,
        "regime_filter": "mid",
    }
    risk = {"time_filter_enabled": True, "skip_hours": [21, 22]}
    mgmt = {"allow_long": True, "allow_short": True}
    return strategy, risk, mgmt


def test_rr3_long_entry_triggers_when_all_filters_pass():
    # 所有 3:1 多頭條件（fired + score>=70 + mom_state==3 + Close>VWAP + 15m/1h EMA60 同向）皆滿足時應進場 BUY
    strategy, risk, mgmt = _rr3_configs()
    df_5m = _make_bar_df("2026-04-01 09:30:00", close=33000, vwap=32950, fired=True, mom_state=3)
    df_15m = _make_bar_df("2026-04-01 09:30:00", close=33000, ema_filter=32900)
    df_1h = _make_bar_df("2026-04-01 09:00:00", close=33000, ema_filter=32850)

    sig, reason = evaluate_entry_signal(df_5m, df_15m, df_1h, score=80.0, strategy_cfg=strategy, risk_cfg=risk, mgmt_cfg=mgmt)
    assert sig == "BUY"
    assert reason == "SQUEEZE_FIRED"


def test_rr3_blocks_entry_when_not_fired_bar():
    # fired_only=True 時，即使 sqz_on=False，只要 fired=False 就不得進場（避免反覆追單）
    strategy, risk, mgmt = _rr3_configs()
    df_5m = _make_bar_df("2026-04-01 09:35:00", close=33000, vwap=32950, sqz_on=False, fired=False, mom_state=3)
    df_15m = _make_bar_df("2026-04-01 09:30:00", close=33000, ema_filter=32900)
    df_1h = _make_bar_df("2026-04-01 09:00:00", close=33000, ema_filter=32850)

    sig, _ = evaluate_entry_signal(df_5m, df_15m, df_1h, score=85.0, strategy_cfg=strategy, risk_cfg=risk, mgmt_cfg=mgmt)
    assert sig is None


def test_rr3_blocks_entry_when_1h_ema_opposes_trend():
    # 1h EMA60 在價格上方時，應擋掉多單進場
    strategy, risk, mgmt = _rr3_configs()
    df_5m = _make_bar_df("2026-04-01 09:30:00", close=33000, vwap=32950, fired=True, mom_state=3)
    df_15m = _make_bar_df("2026-04-01 09:30:00", close=33000, ema_filter=32900)
    df_1h = _make_bar_df("2026-04-01 09:00:00", close=33000, ema_filter=33100)

    sig, _ = evaluate_entry_signal(df_5m, df_15m, df_1h, score=85.0, strategy_cfg=strategy, risk_cfg=risk, mgmt_cfg=mgmt)
    assert sig is None


def test_rr3_blocks_entry_during_skip_hours():
    # 在 skip_hours=[21, 22] 時段內應禁止進場
    strategy, risk, mgmt = _rr3_configs()
    df_5m = _make_bar_df("2026-04-01 21:15:00", close=33000, vwap=32950, fired=True, mom_state=3)
    df_15m = _make_bar_df("2026-04-01 21:15:00", close=33000, ema_filter=32900)
    df_1h = _make_bar_df("2026-04-01 21:00:00", close=33000, ema_filter=32850)

    sig, reason = evaluate_entry_signal(df_5m, df_15m, df_1h, score=85.0, strategy_cfg=strategy, risk_cfg=risk, mgmt_cfg=mgmt)
    assert sig is None
    assert reason == "skip_hour:21"


def test_rr3_short_entry_and_take_profit_check():
    # 空單條件（fired + score<=-70 + mom_state==0 + Close<VWAP + 15m/1h EMA60 同向）與 180 點停利檢查
    strategy, risk, mgmt = _rr3_configs()
    df_5m = _make_bar_df("2026-04-01 16:10:00", close=32800, vwap=32850, fired=True, mom_state=0)
    df_15m = _make_bar_df("2026-04-01 16:00:00", close=32800, ema_filter=32900)
    df_1h = _make_bar_df("2026-04-01 16:00:00", close=32800, ema_filter=32950)

    sig, reason = evaluate_entry_signal(df_5m, df_15m, df_1h, score=-75.0, strategy_cfg=strategy, risk_cfg=risk, mgmt_cfg=mgmt)
    assert sig == "SELL"
    assert reason == "SQUEEZE_FIRED"

    # 固定 180 點停利檢查（多單 / 空單）
    assert check_take_profit(1, 33000, 33180, 180) is True
    assert check_take_profit(1, 33000, 33179, 180) is False
    assert check_take_profit(-1, 32800, 32620, 180) is True
    assert check_take_profit(-1, 32800, 32621, 180) is False
    assert check_take_profit(1, 33000, 33500, 0) is False


def test_drop_unclosed_bars_excludes_forming_bar():
    # 驗證 resample(label="right") 產生的未收盤 K 棒與 5 秒定稿緩衝（17:35:02 仍排除，17:35:05 後才放行）
    idx = pd.DatetimeIndex(["2026-12-23 17:25:00", "2026-12-23 17:30:00", "2026-12-23 17:35:00"])
    df = pd.DataFrame({"Close": [37698.0, 37693.0, 37568.0]}, index=idx)

    closed_mid = drop_unclosed_bars(df, now=pd.Timestamp("2026-12-23 17:31:30"))
    assert list(closed_mid.index) == [pd.Timestamp("2026-12-23 17:25:00"), pd.Timestamp("2026-12-23 17:30:00")]

    # 剛過 17:35:02（在 5 秒緩衝內）仍不放行，防止時鐘偏差或最後一分鐘未定稿
    closed_too_early = drop_unclosed_bars(df, now=pd.Timestamp("2026-12-23 17:35:02"))
    assert len(closed_too_early) == 2

    closed_settled = drop_unclosed_bars(df, now=pd.Timestamp("2026-12-23 17:35:05"))
    assert len(closed_settled) == 3
