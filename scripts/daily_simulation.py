import sys
import os
import time
import yaml
from datetime import datetime, timedelta
import pandas as pd
from rich.console import Console

# Add src to path for local development
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from squeeze_futures.data.downloader import download_futures_data
from squeeze_futures.data.shioaji_client import ShioajiClient
from squeeze_futures.engine.constants import get_point_value
from squeeze_futures.engine.simulator import PaperTrader
from squeeze_futures.engine.bbo_execution import BBOExecutionSimulator  # 真實 Bid/Ask 穿價模擬成交器
from squeeze_futures.engine.indicators import calculate_futures_squeeze, calculate_mtf_alignment, calculate_atr
from squeeze_futures.report.notifier import send_email_notification
from squeeze_futures.data.data_storage import save_kbar, save_trade, get_storage
from squeeze_futures.data.clean_bars import fetch_1m_bars, save_session
from squeeze_futures.data.kbar_writer import RawKbarWriter, consolidate_kbars_to_master  # 盤中原始 K 棒持久化與收盤主檔合併
from squeeze_futures.utils.date_utils import (  # 台期所交易日與休市表判定（對齊 tw-trading-unified holidays_custom.json）
    get_session_date_str,
    is_holiday_or_weekend,
    load_holidays,
)
from squeeze_futures.utils.session_guards import (
    is_bar_fresh,
    session_close_exit_price,
    trades_for_session,
)

console = Console()
CLEAN_CAPTURE_DELAY_SECS = 60
RISK_CHECK_SECS = 1  # 持倉時停損停利的檢查間隔

# 初始化數據儲存
data_storage = get_storage("TMF")



# ========== 趨勢突破策略整合 ==========

def check_trend_breakout_signal(df_5m: pd.DataFrame, df_15m: pd.DataFrame) -> dict:
    from squeeze_futures.engine.trend_breakout import check_trend_breakout
    
    result = {'trend_long': False, 'trend_short': False, 'reasons': []}
    
    if len(df_5m) >= 20:
        breakout_5m = check_trend_breakout(df_5m, lookback=20, ma_length=20, compare_bars=5, slope_threshold=0.1)
        
        if breakout_5m['long_signal']:
            result['trend_long'] = True
            result['reasons'].extend([f"5m: {r}" for r in breakout_5m['long_reasons']])
        
        if breakout_5m['short_signal']:
            result['trend_short'] = True
            result['reasons'].extend([f"5m: {r}" for r in breakout_5m['short_reasons']])
    
    return result

def drop_unclosed_bars(df: pd.DataFrame, now: datetime | None = None, settle_buffer_secs: float = 5.0) -> pd.DataFrame:
    """
    過濾尚未收盤完成的 K 棒（避免拿盤中跳動的下影線/上影線提前觸發假訊號）。
    shioaji_client 使用 resample(rule, label="right", closed="right")（1m 的 ts 是分鐘終點），
    每根 K 棒的 index 即為收盤時間（例如 17:30~17:35 的棒子標記為 17:35:00）；
    加上 settle_buffer_secs（預設 5 秒）緩衝以防本機時鐘誤差或最後一分鐘尚未定稿。
    """
    if df is None or df.empty:
        return df
    cutoff = pd.Timestamp(now or datetime.now()) - pd.Timedelta(seconds=settle_buffer_secs)
    if df.index.tz is not None and cutoff.tz is None:
        cutoff = cutoff.tz_localize(df.index.tz)
    elif df.index.tz is None and cutoff.tz is not None:
        cutoff = cutoff.tz_localize(None)
    return df[df.index <= cutoff]


def check_take_profit(position: int, entry_price: float, market_price: float, take_profit_pts: float) -> bool:
    """
    檢查是否觸發固定停利（3:1 盈虧比模式使用）。
    當 take_profit_pts <= 0 時表示停用固定停利。
    """
    if position == 0 or not take_profit_pts or take_profit_pts <= 0:
        return False
    pnl_pts = (market_price - entry_price) * (1 if position > 0 else -1)
    return pnl_pts >= take_profit_pts


def evaluate_entry_signal(
    df_5m: pd.DataFrame,
    df_15m: pd.DataFrame,
    df_1h: pd.DataFrame,
    score: float,
    strategy_cfg: dict,
    risk_cfg: dict,
    mgmt_cfg: dict,
    pb_confirm_bars: int = 12,
) -> tuple[str | None, str]:
    """
    根據設定檔評估多空進場訊號（支援 3:1 fired_only + 1h EMA60 + VWAP + 時段過濾）。
    回傳 (signal, reason)，signal 為 'BUY'、'SELL' 或 None。
    """
    last_5m = df_5m.iloc[-1]
    last_15m = df_15m.iloc[-1]
    last_price = last_5m["Close"]
    vwap = last_5m["vwap"]
    timestamp = last_5m.name

    # 時段過濾（例如避開 21:00、22:00 震盪時段）
    if risk_cfg.get("time_filter_enabled", False):
        skip_hours = risk_cfg.get("skip_hours", [])
        if hasattr(timestamp, "hour") and timestamp.hour in skip_hours:
            return None, f"skip_hour:{timestamp.hour}"

    # 讀取各項進場開關
    use_squeeze = strategy_cfg.get("use_squeeze", True)
    fired_only = strategy_cfg.get("fired_only", False)
    strict_momentum = strategy_cfg.get("strict_momentum", False)
    use_vwap_entry = strategy_cfg.get("use_vwap_entry", False)
    use_pullback = strategy_cfg.get("use_pullback", True)
    use_1h_ema = strategy_cfg.get("use_1h_ema_filter", False)
    use_trend_breakout = strategy_cfg.get("use_trend_breakout", False)
    entry_score = strategy_cfg.get("entry_score", 20)
    filter_mode = strategy_cfg.get("regime_filter", "mid")

    # 1. Squeeze 進場條件（fired_only=True 時僅在突破釋放當根進場）
    sqz_ready = bool(last_5m.get("fired", False)) if fired_only else (not bool(last_5m.get("sqz_on", True)))
    mom_long = (last_5m["mom_state"] == 3) if strict_momentum else (last_5m["mom_state"] >= 2)
    mom_short = (last_5m["mom_state"] == 0) if strict_momentum else (last_5m["mom_state"] <= 1)
    vwap_long = (last_price > vwap) if use_vwap_entry else True
    vwap_short = (last_price < vwap) if use_vwap_entry else True

    sqz_buy = use_squeeze and sqz_ready and (score >= entry_score) and vwap_long and mom_long
    sqz_sell = use_squeeze and sqz_ready and (score <= -entry_score) and vwap_short and mom_short

    # 2. Pullback 進場條件（受 use_pullback 控制）
    pb_buy = (
        use_pullback
        and df_5m["is_new_high"].tail(pb_confirm_bars).any()
        and bool(last_5m["in_bull_pb_zone"])
        and (last_price > last_5m["Open"])
    )
    pb_sell = (
        use_pullback
        and df_5m["is_new_low"].tail(pb_confirm_bars).any()
        and bool(last_5m["in_bear_pb_zone"])
        and (last_price < last_5m["Open"])
    )

    # 3. 15m 趨勢過濾（loose / mid / strict）
    if filter_mode == "loose":
        can_long = True
        can_short = True
    elif filter_mode == "mid":
        can_long = (last_price > last_15m["ema_filter"] * 0.998)
        can_short = (last_price < last_15m["ema_filter"] * 1.002)
        if not use_1h_ema:
            can_long = can_long or bool(last_5m["opening_bullish"])
            can_short = can_short or bool(last_5m["opening_bearish"])
    else:  # strict
        can_long = (last_price > last_15m["ema_filter"] * 0.999)
        can_short = (last_price < last_15m["ema_filter"] * 1.001)
        if not use_1h_ema:
            can_long = can_long or bool(last_5m["opening_bullish"])
            can_short = can_short or bool(last_5m["opening_bearish"])

    # 4. 1h EMA60 同向趨勢濾網（防止逆大週期趨勢進場）
    if use_1h_ema:
        if df_1h is None or df_1h.empty:
            return None, "missing_1h_data"
        last_1h = df_1h.iloc[-1]
        if pd.isna(last_1h["ema_filter"]):
            return None, "nan_1h_ema"
        can_long = can_long and (last_price > last_1h["ema_filter"])
        can_short = can_short and (last_price < last_1h["ema_filter"])

    # 5. 趨勢突破旁路訊號（受 use_trend_breakout 控制）
    trend_long_confirmed = False
    trend_short_confirmed = False
    trend_reasons = []
    if use_trend_breakout:
        trend_signal = check_trend_breakout_signal(df_5m, df_15m)
        trend_long_confirmed = trend_signal["trend_long"]
        trend_short_confirmed = trend_signal["trend_short"]
        trend_reasons = trend_signal["reasons"]

    long_confirmed = (sqz_buy or pb_buy) and can_long
    short_confirmed = (sqz_sell or pb_sell) and can_short

    if (long_confirmed or trend_long_confirmed) and mgmt_cfg.get("allow_long", True):
        reason = "SQUEEZE_FIRED" if (sqz_buy and fired_only) else ("SQUEEZE" if sqz_buy else ("PULLBACK" if pb_buy else f"TREND:{','.join(trend_reasons)}"))
        return "BUY", reason
    if (short_confirmed or trend_short_confirmed) and mgmt_cfg.get("allow_short", True):
        reason = "SQUEEZE_FIRED" if (sqz_sell and fired_only) else ("SQUEEZE" if sqz_sell else ("PULLBACK" if pb_sell else f"TREND:{','.join(trend_reasons)}"))
        return "SELL", reason

    return None, "no_signal"


def load_config():
    config_path = os.path.join(os.path.dirname(__file__), "..", "config", "trade_config.yaml")
    with open(config_path, 'r', encoding='utf-8') as f: return yaml.safe_load(f)

def save_bar_data(row, score, regime_desc, ticker, ema_15m=None, ema_1h=None, bbo_quote=None):
    """將每一棒的指標狀態、15m/1h EMA60 與即時 BBO（bid/ask/spread）存入 CSV 供 Dashboard 顯示"""
    base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    log_dir = os.path.join(base_dir, "logs", "market_data")
    os.makedirs(log_dir, exist_ok=True)
    # 使用台期所交易日（夜盤 15:00~05:00 統一歸屬次一交易日，不因跨午夜斷檔）
    date_str = get_session_date_str(row.name if hasattr(row, "name") else None)
    file_path = os.path.join(log_dir, f"{ticker}_{date_str}_indicators.csv")
    data = {
        "timestamp": [row.name], "close": [row['Close']], "vwap": [row['vwap']], "score": [score],
        "sqz_on": [row['sqz_on']], "fired": [bool(row.get('fired', False))],
        "mom_state": [row['mom_state']], "regime": [regime_desc],
        "bull_align": [row['bullish_align']], "bear_align": [row['bearish_align']],
        "in_pb_zone": [row['in_bull_pb_zone'] or row['in_bear_pb_zone']],
        "ema_15m": [float(ema_15m) if ema_15m is not None and not pd.isna(ema_15m) else None],
        "ema_1h": [float(ema_1h) if ema_1h is not None and not pd.isna(ema_1h) else None],
        "bid": [bbo_quote.bid if bbo_quote is not None and bbo_quote.is_valid else None],
        "ask": [bbo_quote.ask if bbo_quote is not None and bbo_quote.is_valid else None],
        "spread": [bbo_quote.spread if bbo_quote is not None and bbo_quote.is_valid else None],
        "bbo_quality": [bbo_quote.quality if bbo_quote is not None else "NONE"],
    }
    df = pd.DataFrame(data)
    # 若既有 CSV 欄位與新欄位不同（例如新增 ema_15m），改用對齊既有欄位或重寫表頭避免錯位
    if os.path.exists(file_path):
        existing_cols = list(pd.read_csv(file_path, nrows=0).columns)
        if existing_cols != list(df.columns):
            old_df = pd.read_csv(file_path)
            combined = pd.concat([old_df, df], ignore_index=True)
            combined.to_csv(file_path, index=False)
            return
        df.to_csv(file_path, mode='a', index=False, header=False)
    else:
        df.to_csv(file_path, mode='w', index=False, header=True)

def check_funds_for_live(shioaji, lots, min_margin_per_lot=25000):
    available = shioaji.get_available_margin()
    required = lots * min_margin_per_lot
    if available < required:
        msg = f"❌ [FUND ALERT] Insufficient Funds! Required: {required:,.0f}"
        console.print(f"[bold red]{msg}[/bold red]")
        send_email_notification("CRITICAL: Insufficient Funds", msg, f"<h2 style='color:red;'>{msg}</h2>")
        return False
    return True

def get_market_status(now: datetime | None = None, holidays=None):
    """
    判定台期所日盤（08:45~13:45）與夜盤（15:00~次日 05:00）開市狀態。
    納入 config/holidays_custom.json 台灣國定休市表，避免休市日誤判開盤導致無資料或佔線。
    """
    now = now or datetime.now()
    h_set = load_holidays(holidays)
    current_time = now.hour * 100 + now.minute
    today_closed = is_holiday_or_weekend(now.date(), h_set)
    prev_day_closed = is_holiday_or_weekend((now - timedelta(days=1)).date(), h_set)

    is_day = (not today_closed) and (845 <= current_time < 1345)
    is_night = ((not today_closed) and (current_time >= 1500)) or ((not prev_day_closed) and (current_time < 500))
    is_near_close = (is_day and current_time >= 1340) or (is_night and current_time >= 455)
    return {"open": is_day or is_night, "near_close": is_near_close}


def is_preopen_window(now: datetime | None = None, preopen_mins: int = 3, holidays=None) -> bool:
    """
    判定是否位於開盤前準備視窗（預設提前 3 分鐘：日盤 08:42~08:44、夜盤 14:57~14:59）。
    於此時段提前登入 Shioaji、下載合約與暖機 K 棒；週末與國定休市日一律回傳 False。
    """
    now = now or datetime.now()
    if is_holiday_or_weekend(now.date(), holidays):
        return False
    cur_mins = now.hour * 60 + now.minute
    day_open = 8 * 60 + 45
    night_open = 15 * 60
    return (day_open - preopen_mins <= cur_mins < day_open) or (night_open - preopen_mins <= cur_mins < night_open)


def should_hold_session(now: datetime | None = None, preopen_mins: int = 3, holidays=None) -> bool:
    """僅在開盤中或開盤前準備視窗持有 Shioaji 連線，休市與國定假日期間不佔線"""
    now = now or datetime.now()
    return get_market_status(now, holidays=holidays)["open"] or is_preopen_window(
        now, preopen_mins=preopen_mins, holidays=holidays
    )


def disconnect_for_off_hours(shioaji, contract, kbar_writer, trader) -> bool:
    """
    休市安全登出：
    1. 嚴格檢查 trader.position == 0，絕不在持倉中直接登出。
    2. 關閉 RawKbarWriter。
    3. 取消所有訂閱並呼叫 shioaji.logout() 徹底釋放連線。
    """
    if trader is not None and getattr(trader, "position", 0) != 0:
        console.print("[bold red]⚠️ Refusing to logout while position is still open![/bold red]")
        return False

    if kbar_writer is not None:
        try:
            kbar_writer.close()
        except Exception:
            pass

    if shioaji is not None and getattr(shioaji, "is_logged_in", False):
        if contract is not None and hasattr(shioaji, "unsubscribe_bidask"):
            shioaji.unsubscribe_bidask(contract)
        shioaji.logout()
        console.print(f"[dim][{datetime.now().strftime('%H:%M:%S')}] 🔌 Unsubscribed all & logged out Shioaji for off-hours[/dim]")
    return True


def connect_for_session(
    shioaji,
    ticker: str,
    *,
    use_bbo_sim: bool = True,
    backoff_seconds: tuple = (15, 30, 60, 120),
    sleep_fn=time.sleep,
):
    """
    開盤前 / 開盤中建立 Shioaji 連線、註冊事件監聽、解析合約並訂閱 BidAsk。
    若登入失敗（如 451 Too Many Connections）以漸進退避重試，不讓程序崩潰觸發 PM2 無限重啟。
    """
    import shioaji as sj_mod

    for attempt, delay in enumerate(backoff_seconds, start=1):
        try:
            # 若先前的 session 已登出，重建乾淨 Shioaji 實例再登入
            if not shioaji.is_logged_in:
                if shioaji.api is not None:
                    try:
                        shioaji.api.logout()
                    except Exception:
                        pass
                shioaji.api = sj_mod.Shioaji()
                if not shioaji.login(retries=1, retry_delay=delay, sleep_fn=sleep_fn):
                    raise RuntimeError("Shioaji login returned False")

            shioaji.setup_event_callback()
            contract = shioaji.get_futures_contract(ticker)
            if contract is None:
                raise RuntimeError(f"Contract unavailable for {ticker}")

            if use_bbo_sim:
                shioaji.subscribe_bidask(contract)
            return contract
        except Exception as e:
            console.print(f"[yellow]⚠️ Session connect attempt {attempt}/{len(backoff_seconds)} failed ({e}); backing off {delay}s...[/yellow]")
            sleep_fn(delay)

    return None

def run_simulation(ticker="TMF"):
    cfg = load_config()
    LIVE_TRADING, STRATEGY, MGMT, RISK = cfg['live_trading'], cfg['strategy'], cfg['trade_mgmt'], cfg['risk_mgmt']
    EXEC = cfg.get('execution', {})  # 執行與成本模型
    MONITOR = cfg.get('monitoring', {})  # 監控設定
    PB, TP = STRATEGY.get('pullback', {}), STRATEGY.get('partial_exit', {})
    FILTER_MODE = STRATEGY.get('regime_filter', 'mid')

    # ATR 動態停損參數
    # atr_multiplier > 0 → 使用 ATR 動態停損
    # atr_multiplier = 0 → 使用固定停損 (stop_loss_pts)
    ATR_MULT = RISK.get('atr_multiplier', 0.0)
    ATR_LENGTH = RISK.get('atr_length', 14)

    # 預處理 Pullback 參數
    PB_ARGS = {
        'ema_fast': PB.get('ema_fast', 20),
        'ema_slow': PB.get('ema_slow', 60),
        'lookback': PB.get('lookback', 60),
        'pb_buffer': PB.get('buffer', 1.002)
    }

    # 從配置文件讀取交易成本參數
    INITIAL_BALANCE = EXEC.get('initial_balance', 100000)
    FEE_PER_SIDE = EXEC.get('broker_fee_per_side', 20)
    EXCHANGE_FEE = EXEC.get('exchange_fee_per_side', 0)
    TAX_RATE = EXEC.get('tax_rate', 0.0)

    # 從配置文件讀取監控設定
    POLL_INTERVAL = MONITOR.get('poll_interval_secs', 30)
    PB_CONFIRM_BARS = MONITOR.get('pb_confirmation_bars', 12)
    MAX_BAR_AGE_SECS = MONITOR.get('max_bar_age_secs', 600)  # 超過此秒數的 5m K 棒不得用於訊號

    trader = PaperTrader(
        ticker=ticker,
        initial_balance=INITIAL_BALANCE,
        point_value=get_point_value(ticker),
        fee_per_side=FEE_PER_SIDE,
        exchange_fee_per_side=EXCHANGE_FEE,
        tax_rate=TAX_RATE
    )
    # 真實 Bid/Ask（BBO）模擬下單設定（參考 tw-trading-unified 穿價成交模型）
    USE_BBO_SIM = EXEC.get('use_bbo_simulation', True)
    bbo_sim = BBOExecutionSimulator(
        max_spread_pts=EXEC.get('max_spread_pts', 5.0),
        max_quote_age_secs=EXEC.get('max_quote_age_secs', 15.0),
    )

    shioaji = ShioajiClient()
    contract = None
    live_ready = False
    consecutive_empty_polls = 0  # 追蹤盤中連續抓不到即時 K 棒次數，達 2 次觸發自動重連
    wait_for_open = os.getenv("WAIT_FOR_MARKET_OPEN", "0") == "1"  # PM2 常駐模式：休市時登出等待下一盤開盤
    is_weekend_test_init = os.getenv("WEEKEND_TEST") == "1"

    kbar_writer = None
    current_trading_day = None
    latest_live_5m = pd.DataFrame()  # 暫存最新即時 5m K 棒，供收盤合併回測主檔
    master_kbars_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "taifex_raw", "tmf_full_2026.csv")

    # ── 啟動／開盤前抓取並存檔 kbars（只寫入已收盤完整 K 棒） ────────────────
    def _snapshot_kbars(tf: str = "5m"):
        """抓取當前已收盤 kbars 並存為 CSV 供回測使用（只存 TMF 期貨資料）"""
        if not shioaji.is_logged_in:
            return
        klines = shioaji.get_multi_tf_klines(ticker, intervals=(tf,), force_refresh=True, closed_only=True)
        df = klines.get(tf, pd.DataFrame())
        if df.empty or df["Close"].median() < 20000:
            # Shioaji 未取得資料或非期貨價格，跳過存檔
            return
        if kbar_writer is not None:
            kbar_writer.write_dataframe(df)  # 同步寫入 logs/raw_kbars/
        out_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "taifex_raw")
        os.makedirs(out_dir, exist_ok=True)
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        path = os.path.join(out_dir, f"{ticker}_{tf}_{ts}.csv")
        df.to_csv(path)
        console.print(f"[dim]📦 kbars snapshot saved: {path} ({len(df)} bars, Close {df['Close'].min():.0f}~{df['Close'].max():.0f})[/dim]")

    def _capture_clean_bars():
        """收盤後、登出前保存定稿 1 分 K；任何失敗只記錄，不得中斷主迴圈。"""
        if not shioaji.is_logged_in or contract is None:
            console.print("[yellow]⚠️ Clean 1m capture skipped: not logged in[/yellow]")
            return
        try:
            time.sleep(CLEAN_CAPTURE_DELAY_SECS)  # 等券商補齊收盤那一分鐘
            now = datetime.now()
            report = save_session(
                fetch_1m_bars(shioaji.api, contract, now),
                get_session_date_str(now),
                getattr(contract, "code", ticker),
                os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "clean", f"{ticker}_1m"),
                now,
            )
            console.print(f"[dim]🧾 Clean 1m bars: {report}[/dim]")
        except Exception as e:
            console.print(f"[yellow]⚠️ Clean 1m capture failed: {e}[/yellow]")

    def _ensure_session_ready():
        """確保 Shioaji 已登入、合約已訂閱、K 棒寫入器已就緒且完成暖機快照"""
        nonlocal contract, live_ready, kbar_writer, current_trading_day, consecutive_empty_polls
        if not shioaji.is_logged_in or contract is None:
            new_con = connect_for_session(shioaji, ticker, use_bbo_sim=USE_BBO_SIM)
            if new_con is None:
                return False
            contract = new_con
            live_ready = LIVE_TRADING and shioaji.is_logged_in and contract is not None
            consecutive_empty_polls = 0
            if USE_BBO_SIM:
                console.print(f"[green]✓ Subscribed BidAsk (BBO) for {contract.code} (max_spread={bbo_sim.max_spread_pts} pts)[/green]")
            if LIVE_TRADING and not live_ready:
                console.print("[bold yellow]LIVE requested, but broker session/contract is unavailable. Falling back to PAPER.[/bold yellow]")

        active_day = get_session_date_str()
        con_code = getattr(contract, "code", ticker) if contract is not None else ticker
        if kbar_writer is None or current_trading_day != active_day:
            if kbar_writer is not None:
                kbar_writer.close()
            current_trading_day = active_day
            kbar_writer = RawKbarWriter(con_code, current_trading_day)
            _snapshot_kbars("5m")
        return True

    # 僅在開盤中、開盤前準備視窗，或非 WAIT_FOR_MARKET_OPEN / WEEKEND_TEST 時立即登入；休市常駐啟動不佔線
    if is_weekend_test_init or should_hold_session() or not wait_for_open:
        if is_weekend_test_init:
            # WEEKEND_TEST 離線快速驗證：不阻擋 15~120s 退避
            shioaji.login(retries=1, retry_delay=1)
            if shioaji.is_logged_in:
                shioaji.setup_event_callback()
                contract = shioaji.get_futures_contract(ticker)
            current_trading_day = get_session_date_str()
            kbar_writer = RawKbarWriter(getattr(contract, "code", ticker), current_trading_day)
        else:
            _ensure_session_ready()
    else:
        console.print(f"[dim][{datetime.now().strftime('%H:%M:%S')}] Started during off-hours — staying logged out until pre-open (08:42 / 14:57)[/dim]")

    console.print(f"🚀 Squeeze Trader Started - Mode: {'LIVE' if live_ready else 'PAPER'}")
    # ────────────────────────────────────────────────────────────────────────
    
    has_tp1_hit = False
    last_processed_bar = None
    last_entry_bar = None  # 記錄最後進場的 K 棒時間，避免同一根 5m K 棒重複進場
    TAKE_PROFIT_PTS = RISK.get('take_profit_pts', 0)  # 固定停利點數（3:1 模式為 180）
    TRAILING_ENABLED = RISK.get('trailing_stop_enabled', False)
    BREAK_EVEN_PTS = RISK.get('break_even_pts', 0)

    STATE_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "exports", "state", f"paper_state_{ticker}.json")
    # 僅 PAPER 模式持久化（LIVE 以券商部位為準），WEEKEND_TEST 不得污染狀態檔
    persist_state = not LIVE_TRADING and os.getenv("WEEKEND_TEST") != "1"
    last_known_price = None
    last_risk_check_at = None
    check_gap_secs = None

    def _persist_state():
        if not persist_state:
            return
        try:
            trader.save_state(STATE_PATH, extra={
                "has_tp1_hit": has_tp1_hit,
                "last_entry_bar": str(last_entry_bar) if last_entry_bar is not None else None,
                "last_price": float(last_known_price) if last_known_price is not None else None,
            })
        except Exception as e:
            console.print(f"[bold red]⚠️ Failed to save paper state: {e}[/bold red]")

    state_load_failed = False  # 持倉狀態不明時禁止進場，也不覆寫原檔
    if persist_state:
        try:
            restored = trader.load_state(STATE_PATH)
        except Exception as e:
            restored = None
            state_load_failed, persist_state = True, False
            console.print(f"[bold red]⛔ Failed to load paper state ({STATE_PATH}): {e}. "
                          f"Entries are disabled until the file is fixed or removed and the sim restarted.[/bold red]")
        if restored is not None:
            has_tp1_hit = restored.get("has_tp1_hit", False)
            last_known_price = restored.get("last_price")
            if restored.get("last_entry_bar"):
                last_entry_bar = pd.Timestamp(restored["last_entry_bar"])
            if trader.position != 0:
                console.print(f"[bold yellow]♻️ Restored open position: {trader.position} @ {trader.entry_price:.0f} (SL={trader.current_stop_loss})[/bold yellow]")

    def execute_trade(signal: str, price: float, ts, lots: int, *, stop_loss=None, break_even_trigger=None, exit_reason: str = None, entry_reason: str = None, quote=None):
        """
        執行交易並發送通知（僅 LIVE 模式），並記錄觸發 K 棒時間（bar_ts）與實際執行時間（exec_time）方便複盤
        """
        action = None
        if signal == "BUY":
            action = "Buy"
        elif signal == "SELL":
            action = "Sell"
        elif signal in {"EXIT", "PARTIAL_EXIT"}:
            if trader.position == 0:
                return None
            action = "Sell" if trader.position > 0 else "Buy"

        if live_ready and action is not None:
            trade = shioaji.place_order(contract, action=action, quantity=lots)
            if trade is None:
                console.print(f"[bold red][{ts}] Live order failed: {signal} {lots}[/bold red]")
                return None

        result = trader.execute_signal(
            signal,
            price,
            ts,
            lots=lots,
            max_lots=MGMT["max_positions"],
            stop_loss=stop_loss,
            break_even_trigger=break_even_trigger,
            exit_reason=exit_reason,
        )

        if result:
            _persist_state()

        # 在 execute_signal 結算完成後寫入結構化交易紀錄（含實際 PnL、觸發 K 棒時間 bar_ts 與實際執行時間 exec_time）
        if result:
            realized_pnl = 0.0
            realized_pts = 0.0
            if signal in {"EXIT", "PARTIAL_EXIT"} and trader.trades:
                realized_pnl = float(trader.trades[-1].get("pnl_cash", 0.0))
                realized_pts = float(trader.trades[-1].get("pnl_points", 0.0))
            bar_ts_str = ts.strftime("%Y-%m-%d %H:%M:%S") if hasattr(ts, "strftime") else str(ts)
            save_trade({
                'type': signal,
                'timestamp': ts,
                'bar_ts': bar_ts_str,
                'exec_time': datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                'price': float(price),
                'lots': int(lots),
                'pnl': round(realized_pnl, 2),
                'pnl_cash': round(realized_pnl, 2),
                'pnl_pts': round(realized_pts, 2),
                'reason': exit_reason or entry_reason or '',
                # 成交判斷所用的盤口（LIVE 或無報價時留空），供事後核對模擬成交價
                'bid': quote.bid if quote is not None else None,
                'ask': quote.ask if quote is not None else None,
                'quote_time': quote.timestamp.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3] if quote is not None else None,
                'bbo_quality': quote.quality if quote is not None else "NONE",
                # 出場距上一次停損停利檢查的秒數，用來分辨滑價來自檢查延遲或行情跳價
                'check_gap_secs': check_gap_secs if signal in {"EXIT", "PARTIAL_EXIT"} else None,
            })
        
        # 🚀 發送交易通知（LIVE: email, PAPER: console）
        if result:
            direction = "🟢 BUY" if signal == "BUY" else "🔴 SELL" if signal == "SELL" else "⚪ EXIT"
            console.print(f"[bold green][{ts}] {direction} {lots} lots @ {price:.0f}  {result}[/bold green]")
        if live_ready and result:
            direction = "🟢 BUY" if signal == "BUY" else "🔴 SELL" if signal == "SELL" else "⚪ EXIT"
            pnl_text = ""
            if "PnL" in result:
                pnl_text = f"PnL: {result.split('PnL: ')[-1]}"
            
            html_body = f"""<html><body style="font-family: Arial, sans-serif;">
                <div style="padding: 20px; background: #f5f5f5;">
                    <div style="max-width: 600px; margin: 0 auto; background: white; border-radius: 10px; padding: 20px;">
                        <h2 style="color: #1a1a2e;">{direction}</h2>
                        <table style="width: 100%; border-collapse: collapse;">
                            <tr><td style="padding: 8px 0; color: #666;">Time</td><td>{ts.strftime('%Y-%m-%d %H:%M:%S')}</td></tr>
                            <tr><td style="padding: 8px 0; color: #666;">Ticker</td><td>{ticker}</td></tr>
                            <tr><td style="padding: 8px 0; color: #666;">Price</td><td>{price:.0f}</td></tr>
                            <tr><td style="padding: 8px 0; color: #666;">Lots</td><td>{lots}</td></tr>
                            {f'<tr><td style="padding: 8px 0; color: #666;">{pnl_text}</td><td></td></tr>' if pnl_text else ''}
                        </table>
                        <div style="margin-top: 20px; padding: 10px; background: #e8f4fd; border-radius: 5px; font-size: 12px; color: #666;">
                            Squeeze Futures Auto-Trader
                        </div>
                    </div>
                </div>
            </body></html>"""
            
            send_email_notification(
                subject=f"[TW Futures] {signal} {ticker} @ {price:.0f}",
                body_text=f"{signal} {ticker} {lots} lots @ {price:.0f}. {pnl_text}",
                body_html=html_body
            )
            console.print(f"[dim]✉️  Trade notification sent[/dim]")
        
        return result

    def check_stop_loss(ts, market_price: float):
        if trader.position > 0 and trader.current_stop_loss and market_price <= trader.current_stop_loss:
            return execute_trade("EXIT", trader.current_stop_loss, ts, abs(trader.position), exit_reason="STOP_LOSS")
        if trader.position < 0 and trader.current_stop_loss and market_price >= trader.current_stop_loss:
            return execute_trade("EXIT", trader.current_stop_loss, ts, abs(trader.position), exit_reason="STOP_LOSS")
        return None

    def _send_daily_report(trader, ticker, live_mode, trades):
        """
        生成並發送每日交易報告（HTML 格式，含權益曲線）
        """
        import json
        from datetime import datetime, timedelta
        
        pnl = sum(t['pnl_cash'] for t in trades)
        start_balance = trader.balance - pnl
        
        # 計算交易統計
        winning = len([t for t in trades if t['pnl_cash'] > 0])
        losing = len([t for t in trades if t['pnl_cash'] < 0])
        win_rate = (winning / len(trades) * 100) if trades else 0
        
        gross_profit = sum(t['pnl_cash'] for t in trades if t['pnl_cash'] > 0)
        gross_loss = abs(sum(t['pnl_cash'] for t in trades if t['pnl_cash'] < 0))
        profit_factor = (gross_profit / gross_loss) if gross_loss > 0 else float('inf')
        
        total_cost = sum(t.get('total_cost', 0) for t in trades)
        
        # 生成權益曲線數據
        cumulative = start_balance
        equity_data = [{'x': 0, 'y': cumulative}]
        for i, trade in enumerate(trades, 1):
            cumulative += trade['pnl_cash']
            equity_data.append({'x': i, 'y': cumulative})
        
        # 交易明細表格
        trades_html = ""
        for t in trades[-20:]:  # 最近 20 筆
            pnl_class = "profit" if t['pnl_cash'] > 0 else "loss"
            pnl_sign = "+" if t['pnl_cash'] > 0 else ""
            time_str = t['entry_time'].strftime('%m/%d %H:%M') if isinstance(t['entry_time'], datetime) else str(t['entry_time'])
            trades_html += f"""<tr>
                <td>{time_str}</td>
                <td><span class="side {t['direction'].lower()}">{t['direction']}</span></td>
                <td>{t['entry_price']:.0f}</td>
                <td>{t['exit_price']:.0f}</td>
                <td>{t['lots']}</td>
                <td class="{pnl_class}">{pnl_sign}{t['pnl_cash']:,.0f}</td>
            </tr>"""
        
        html_body = f"""<!DOCTYPE html>
<html>
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <script src="https://cdn.jsdelivr.net/npm/chart.js@4.4.0/dist/chart.umd.min.js"></script>
    <style>
        body {{ font-family: Arial, sans-serif; margin: 0; padding: 20px; background: #f5f5f5; }}
        .container {{ max-width: 900px; margin: 0 auto; background: white; border-radius: 10px; padding: 30px; box-shadow: 0 2px 10px rgba(0,0,0,0.1); }}
        h1 {{ color: #1a1a2e; margin-bottom: 10px; }}
        .subtitle {{ color: #666; margin-bottom: 30px; }}
        .metrics {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 20px; margin: 30px 0; }}
        .metric-box {{ background: linear-gradient(135deg, #667eea 0%, #764ba2 100%); color: white; padding: 20px; border-radius: 10px; text-align: center; }}
        .metric-box.profit {{ background: linear-gradient(135deg, #11998e 0%, #38ef7d 100%); }}
        .metric-box.loss {{ background: linear-gradient(135deg, #eb3349 0%, #f45c43 100%); }}
        .metric-value {{ font-size: 2em; font-weight: bold; margin-bottom: 5px; }}
        .metric-label {{ font-size: 0.9em; opacity: 0.9; }}
        .chart-container {{ position: relative; height: 350px; margin: 30px 0; }}
        table {{ width: 100%; border-collapse: collapse; margin: 30px 0; }}
        th {{ background: #1a1a2e; color: white; padding: 12px; text-align: left; }}
        td {{ padding: 10px; border-bottom: 1px solid #eee; }}
        tr:hover {{ background: #f8f9fa; }}
        .profit {{ color: #11998e; font-weight: bold; }}
        .loss {{ color: #eb3349; font-weight: bold; }}
        .side {{ padding: 4px 8px; border-radius: 4px; font-size: 0.85em; font-weight: bold; }}
        .side.long {{ background: #d4edda; color: #155724; }}
        .side.short {{ background: #f8d7da; color: #721c24; }}
        .footer {{ margin-top: 30px; padding-top: 20px; border-top: 1px solid #eee; color: #666; font-size: 0.9em; text-align: center; }}
    </style>
</head>
<body>
    <div class="container">
        <h1>📊 Daily Trading Report</h1>
        <p class="subtitle">Ticker: <strong>{ticker}</strong> | Date: {datetime.now().strftime('%Y-%m-%d')}</p>
        
        <div class="metrics">
            <div class="metric-box {'profit' if pnl > 0 else 'loss'}">
                <div class="metric-value">{pnl:+,.0f}</div>
                <div class="metric-label">Net PnL (TWD)</div>
            </div>
            <div class="metric-box">
                <div class="metric-value">{len(trades)}</div>
                <div class="metric-label">Total Trades</div>
            </div>
            <div class="metric-box">
                <div class="metric-value">{win_rate:.1f}%</div>
                <div class="metric-label">Win Rate</div>
            </div>
            <div class="metric-box">
                <div class="metric-value">{profit_factor:.2f}</div>
                <div class="metric-label">Profit Factor</div>
            </div>
            <div class="metric-box">
                <div class="metric-value">{total_cost:,.0f}</div>
                <div class="metric-label">Total Cost</div>
            </div>
            <div class="metric-box">
                <div class="metric-value">{trader.balance:,.0f}</div>
                <div class="metric-label">Ending Balance</div>
            </div>
        </div>
        
        <div class="chart-container">
            <canvas id="equityChart"></canvas>
        </div>
        
        <h2>📈 Recent Trades ({len(trades)} total)</h2>
        <table>
            <thead>
                <tr>
                    <th>Time</th>
                    <th>Side</th>
                    <th>Entry</th>
                    <th>Exit</th>
                    <th>Lots</th>
                    <th>PnL</th>
                </tr>
            </thead>
            <tbody>
                {trades_html if trades_html else '<tr><td colspan="6" style="text-align: center; color: #999;">No trades today</td></tr>'}
            </tbody>
        </table>
        
        <div class="footer">
            Generated by Squeeze Futures Auto-Trader | Mode: {'LIVE' if live_mode else 'PAPER'}
        </div>
    </div>
    
    <script>
        const ctx = document.getElementById('equityChart').getContext('2d');
        const equityData = {json.dumps(equity_data)};
        
        new Chart(ctx, {{
            type: 'line',
            data: {{
                labels: equityData.map(d => d.x),
                datasets: [{{
                    label: 'Equity Curve (TWD)',
                    data: equityData.map(d => d.y),
                    borderColor: 'rgb({76 if pnl >= 0 else 235}, {153 if pnl >= 0 else 51}, {102 if pnl >= 0 else 73})',
                    backgroundColor: 'rgba({76 if pnl >= 0 else 235}, {153 if pnl >= 0 else 51}, {102 if pnl >= 0 else 73}, 0.1)',
                    borderWidth: 3,
                    fill: true,
                    tension: 0.3,
                    pointRadius: 3,
                    pointHoverRadius: 5
                }}]
            }},
            options: {{
                responsive: true,
                maintainAspectRatio: false,
                plugins: {{
                    legend: {{ display: false }},
                    tooltip: {{
                        backgroundColor: 'rgba(0, 0, 0, 0.8)',
                        titleColor: '#fff',
                        bodyColor: '#fff',
                        callbacks: {{
                            label: function(context) {{
                                return 'Balance: ' + context.parsed.y.toLocaleString('en-US', {{minimumFractionDigits: 0, maximumFractionDigits: 0}}) + ' TWD';
                            }}
                        }}
                    }}
                }},
                scales: {{
                    x: {{
                        display: true,
                        title: {{ display: true, text: 'Trade Number' }},
                        grid: {{ color: 'rgba(0, 0, 0, 0.05)' }}
                    }},
                    y: {{
                        display: true,
                        title: {{ display: true, text: 'Equity (TWD)' }},
                        grid: {{ color: 'rgba(0, 0, 0, 0.05)' }},
                        ticks: {{
                            callback: function(value) {{
                                return value.toLocaleString('en-US', {{minimumFractionDigits: 0, maximumFractionDigits: 0}});
                            }}
                        }}
                    }}
                }}
            }}
        }});
    </script>
</body>
</html>"""
        
        send_email_notification(
            subject=f"[TW Futures] Daily Report {ticker} {datetime.now().strftime('%Y-%m-%d')} | PnL: {pnl:+,.0f} TWD",
            body_text=f"Daily PnL: {pnl:+,.0f} TWD | Trades: {len(trades)} | Win Rate: {win_rate:.1f}%",
            body_html=html_body
        )
        console.print("[dim]✉️  Daily report sent[/dim]")

    def _bbo_stop_or_tp(ts, quote, fallback_price=None):
        """以盤口檢查固定停損與停利；盤口失效時僅在有新鮮 K 棒收盤價時做停損回退。"""
        nonlocal last_risk_check_at, check_gap_secs
        checked_at = time.time()
        check_gap_secs = None if last_risk_check_at is None else round(checked_at - last_risk_check_at, 1)
        last_risk_check_at = checked_at
        msg = None
        # 多單用 bid 觸發停損並以實際 bid 成交；空單用 ask 觸發停損並以實際 ask 成交
        sl_fill, sl_info = bbo_sim.check_stop_loss_fill(trader.position, trader.current_stop_loss, quote)
        if sl_fill is not None:
            msg = execute_trade("EXIT", sl_fill, ts, abs(trader.position), exit_reason="STOP_LOSS", quote=quote)
            if msg:
                msg = f"[{sl_info}] " + msg
        elif sl_info == "STALE_OR_INVALID_BBO" and fallback_price is not None and trader.current_stop_loss:
            # 若持倉期間 BBO 報價短暫失效/過期，停損仍必須回退至 K 棒收盤價檢查（加滑價懲罰），絕不讓部位裸奔
            fallback_slip = float(EXEC.get("market_slippage_pts", 1.0))
            side = 1 if trader.position > 0 else -1
            if (fallback_price - trader.current_stop_loss) * side <= 0:
                msg = execute_trade("EXIT", fallback_price - side * fallback_slip, ts, abs(trader.position), exit_reason="STOP_LOSS", quote=quote)
                if msg:
                    msg = "[FALLBACK_SL_CLOSE] " + msg
        if not msg and trader.position != 0:
            # 限價停利：多單需 bid >= TP、空單需 ask <= TP 才成交
            tp_fill, tp_info = bbo_sim.check_take_profit_fill(trader.position, trader.entry_price, TAKE_PROFIT_PTS, quote)
            if tp_fill is not None:
                msg = execute_trade("EXIT", tp_fill, ts, abs(trader.position), exit_reason="TAKE_PROFIT", quote=quote)
                if msg:
                    msg = f"[{tp_info}] " + msg
        return msg

    def _risk_check_without_bars():
        """抓不到 K 棒時仍要顧停損停利。"""
        nonlocal has_tp1_hit
        if trader.position == 0:
            return
        if not (USE_BBO_SIM and not live_ready and contract is not None):
            console.print("[bold red]⚠️ Open position but no price source for stop check[/bold red]")
            return
        quote = shioaji.get_bbo_quote(contract, max_age_secs=bbo_sim.max_quote_age_secs)
        msg = _bbo_stop_or_tp(datetime.now(), quote)
        if msg:
            console.print(f"[bold yellow]{msg}[/bold yellow]")
            has_tp1_hit = False
            _persist_state()

    def _wait_for_next_poll():
        """等下一輪；持有模擬部位時改為每秒檢查停損停利（同一執行緒，部位只有一個寫入者）。"""
        nonlocal last_risk_check_at
        waited = 0
        if USE_BBO_SIM and not live_ready and contract is not None:
            while trader.position != 0 and waited < POLL_INTERVAL:
                time.sleep(RISK_CHECK_SECS)
                waited += RISK_CHECK_SECS
                _risk_check_without_bars()
        if trader.position == 0:
            last_risk_check_at = None
        if waited < POLL_INTERVAL:
            time.sleep(POLL_INTERVAL - waited)

    last_stale_warning = 0.0

    try:
        session_was_open = False
        while True:
            now_dt = datetime.now()
            market = get_market_status(now_dt)
            is_weekend_test = os.getenv("WEEKEND_TEST") == "1"

            if not market["open"] and not is_weekend_test:
                # 1. 登出前務必先平倉（不得在持倉中直接登出）
                if trader.position != 0:
                    q_close = None
                    if USE_BBO_SIM and shioaji.is_logged_in and contract is not None:
                        q_close = shioaji.get_bbo_quote(contract, max_age_secs=bbo_sim.max_quote_age_secs)
                    close_ref = latest_live_5m["Close"].iloc[-1] if not latest_live_5m.empty else last_known_price
                    exit_px, px_source = session_close_exit_price(
                        trader.position, q_close, close_ref, trader.entry_price,
                        slippage_pts=float(EXEC.get("market_slippage_pts", 1.0)),
                    )
                    close_reason = "MARKET_CLOSE"
                    if px_source != "BBO":
                        ref_is_recent = not latest_live_5m.empty and (
                            pd.Timestamp(now_dt) - latest_live_5m.index[-1] <= pd.Timedelta(seconds=MAX_BAR_AGE_SECS)
                        )
                        if not ref_is_recent:
                            # 仍須平倉才能登出，但標記為估計價，避免混入可信績效
                            close_reason = "MARKET_CLOSE_ESTIMATED"
                        console.print(f"[yellow]⚠️ No valid BBO at market close, exit priced from {px_source} ({close_reason})[/yellow]")
                    execute_trade("EXIT", exit_px, now_dt, abs(trader.position), exit_reason=close_reason, quote=q_close)

                # 2. 維持既有的收盤報告儲存與主檔合併流程
                if session_was_open:
                    console.print(f"\n[{now_dt.strftime('%H:%M:%S')}] Market Closed. Saving session report...")
                    session_trades = trades_for_session(trader.trades, current_trading_day)
                    if live_ready:
                        _send_daily_report(trader, ticker, live_ready, session_trades)
                    else:
                        trader.save_report(session_trades)
                    if not latest_live_5m.empty:
                        consolidate_kbars_to_master(latest_live_5m, master_kbars_path)
                        latest_live_5m = pd.DataFrame()
                    _capture_clean_bars()
                    session_was_open = False

                if wait_for_open:
                    # 3. 開盤前 3 分鐘準備視窗（08:42~08:44 / 14:57~14:59）：提前登入、下載合約、訂閱五檔與暖機 K 棒
                    if is_preopen_window(now_dt):
                        if not shioaji.is_logged_in or contract is None:
                            console.print(f"[cyan][{now_dt.strftime('%H:%M:%S')}] 🌅 Pre-open window — logging in and preparing contracts...[/cyan]")
                            _ensure_session_ready()
                        time.sleep(15)
                        continue

                    # 4. 休市期間：退訂所有訂閱並登出 Shioaji，不佔線，單純 sleep 等待
                    if shioaji.is_logged_in or kbar_writer is not None:
                        if disconnect_for_off_hours(shioaji, contract, kbar_writer, trader):
                            contract = None
                            kbar_writer = None
                            live_ready = False
                    console.print(f"[dim][{now_dt.strftime('%H:%M:%S')}] Market closed (logged out) — waiting for pre-open (08:42 / 14:57)...[/dim]")
                    time.sleep(60)
                    continue

                # 單次執行模式：收盤後先退訂登出再結束
                console.print(f"\n[{now_dt.strftime('%H:%M:%S')}] Market Closed. Shutting down...")
                disconnect_for_off_hours(shioaji, contract, kbar_writer, trader)
                kbar_writer = None
                console.print("[green]✓ Trader shutdown complete.[/green]")
                break  # 退出無限循環

            session_was_open = True

            # 開盤中若尚未登入（例如剛從休市切入或開盤前退避重試中），立即以退避機制登入並恢復訂閱與寫入器
            if not is_weekend_test and (not shioaji.is_logged_in or contract is None or kbar_writer is None):
                if not _ensure_session_ready():
                    time.sleep(POLL_INTERVAL)
                    continue

            # 跨盤換交易日（例如 15:00 夜盤開盤）或結算日 13:30 換月時，自動輪替合約、五檔訂閱與 RawKbarWriter
            active_trading_day = get_session_date_str()
            resolved_contract = shioaji.get_futures_contract(ticker) if shioaji.is_logged_in else contract
            old_code = getattr(contract, "code", ticker) if contract is not None else ticker
            new_code = getattr(resolved_contract, "code", old_code) if resolved_contract is not None else old_code
            contract_rolled = (resolved_contract is not None and new_code != old_code)

            if contract_rolled:
                console.print(f"[bold yellow]🔄 Contract rollover detected: {old_code} → {new_code}[/bold yellow]")
                if USE_BBO_SIM and contract is not None:
                    shioaji.unsubscribe_bidask(contract)
                contract = resolved_contract
                # 清空舊合約 1m 快取，讓下一輪立即以新合約暖機
                shioaji._kbar_1m_cache.pop(ticker, None)
                shioaji._last_kbars_fetch_at.pop(ticker, None)
                if USE_BBO_SIM:
                    shioaji.subscribe_bidask(contract)
                console.print(f"[bold green]✅ Switched to {new_code} and re-subscribed BidAsk[/bold green]")

            if active_trading_day != current_trading_day or contract_rolled or kbar_writer is None:
                if kbar_writer is not None:
                    kbar_writer.close()
                current_trading_day = active_trading_day
                contract_code = getattr(contract, "code", ticker) if contract is not None else ticker
                kbar_writer = RawKbarWriter(contract_code, current_trading_day)
            
            # 0. 若偵測到 Shioaji 斷線事件，立即嘗試重建新 session 並恢復五檔訂閱
            if not is_weekend_test and (shioaji.connection_dropped or not shioaji.is_logged_in):
                console.print("[bold yellow]🔌 Shioaji session dropped — triggering auto-reconnect...[/bold yellow]")
                new_contract = shioaji.reconnect(ticker, resubscribe_bidask=USE_BBO_SIM)
                if new_contract is not None:
                    contract = new_contract
                    live_ready = LIVE_TRADING and shioaji.is_logged_in and contract is not None
                    consecutive_empty_polls = 0
                    console.print(f"[bold green]✅ Shioaji reconnected ({getattr(contract, 'code', ticker)})[/bold green]")
                else:
                    console.print("[bold red]❌ Shioaji reconnect failed, will retry next cycle[/bold red]")
                    time.sleep(POLL_INTERVAL)
                    continue

            # 1. 抓取數據（使用 120s 限流增量快取，一次抓取 1m 並於本機重採樣 5m/15m/1h，避免觸發 Shioaji 500MB 每日流量上限）
            processed_data = {}
            got_live_5m = False
            multi_klines = shioaji.get_multi_tf_klines(ticker, intervals=("5m", "15m", "1h")) if not is_weekend_test else {}
            for tf in ["5m", "15m", "1h"]:
                df = multi_klines.get(tf, pd.DataFrame())
                from_live = not df.empty and df["Close"].median() > 20000
                if from_live and tf == "5m":
                    got_live_5m = True
                    # 盤中先將即時 5m K 棒追加落盤（去重），避免重啟或斷線漏資料
                    kbar_writer.write_dataframe(df)
                    latest_live_5m = df
                if df.empty and is_weekend_test:
                    # 僅在 WEEKEND_TEST Dry Run 模式才退回讀取本機歷史 CSV，盤中絕不拿舊 CSV 交易
                    import glob as _glob
                    base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
                    candidates = sorted(_glob.glob(os.path.join(base, "data", "taifex_raw", "TMF_5m_*.csv")))
                    for c in reversed(candidates):
                        try:
                            _df = pd.read_csv(c, index_col=0, parse_dates=True)
                            _df.columns = [col.capitalize() for col in _df.columns]
                            _df = _df[["Open","High","Low","Close","Volume"]].dropna()
                            if not _df.empty and _df["Close"].median() > 20000:
                                df = _df; break
                        except Exception:
                            pass
                if not df.empty:
                    # 盤中一律只使用已收盤完成的 K 棒計算指標與進場訊號（100% 對齊回測，避免未收盤插針誤觸進場）
                    if not is_weekend_test:
                        df = drop_unclosed_bars(df)
                    if not df.empty:
                        processed_data[tf] = calculate_futures_squeeze(df, bb_length=STRATEGY["length"], **PB_ARGS)

            # 盤中連續 2 次抓不到即時 5m K 棒時，標記斷線以於下一輪觸發自動重連
            if not is_weekend_test:
                if got_live_5m:
                    consecutive_empty_polls = 0
                else:
                    consecutive_empty_polls += 1
                    console.print(f"[yellow]⚠️ No live 5m kbars ({consecutive_empty_polls}/2)[/yellow]")
                    if consecutive_empty_polls >= 2:
                        shioaji.connection_dropped = True
                    _risk_check_without_bars()
                    _wait_for_next_poll()
                    continue

            if "5m" not in processed_data or "15m" not in processed_data:
                if is_weekend_test: break
                _risk_check_without_bars()
                _wait_for_next_poll()
                continue
                
            df_5m, df_15m = processed_data["5m"], processed_data["15m"]
            last_5m, last_15m = df_5m.iloc[-1], df_15m.iloc[-1]
            score = calculate_mtf_alignment(processed_data, weights=STRATEGY["weights"])['score']
            last_price, vwap = last_5m['Close'], last_5m['vwap']
            timestamp = last_5m.name
            bar_is_fresh = is_weekend_test or is_bar_fresh(timestamp, datetime.now(), MAX_BAR_AGE_SECS)
            if bar_is_fresh:
                last_known_price = last_price
            elif time.time() - last_stale_warning >= 600:
                console.print(f"[bold yellow]⚠️ Latest 5m bar is stale ({timestamp}); entries and bar-based exits are paused[/bold yellow]")
                last_stale_warning = time.time()
            
            # 取得即時真實 Bid/Ask 五檔報價（PAPER 模式下以真實盤口價模擬成交，而非理想收盤價）
            bbo_quote = shioaji.get_bbo_quote(contract, max_age_secs=bbo_sim.max_quote_age_secs) if (USE_BBO_SIM and not live_ready) else None

            # --- 🚀 紀錄數據（含 15m/1h EMA60 與即時 BBO 盤口，供 Dashboard 顯示） ---
            is_new_closed_bar = (last_processed_bar != timestamp)
            if is_new_closed_bar:
                regime_desc = "NORMAL"
                if last_5m['opening_bullish']: regime_desc = "STRONG"
                elif last_5m['opening_bearish']: regime_desc = "WEAK"
                df_1h_log = processed_data.get("1h")
                ema_15m_val = last_15m.get("ema_filter") if last_15m is not None else None
                ema_1h_val = df_1h_log.iloc[-1].get("ema_filter") if (df_1h_log is not None and not df_1h_log.empty) else None
                save_bar_data(last_5m, score, regime_desc, ticker, ema_15m=ema_15m_val, ema_1h=ema_1h_val, bbo_quote=bbo_quote)
                last_processed_bar = timestamp
                console.print(f"[dim]Bar logged: {timestamp}[/dim]")

            if is_weekend_test: 
                console.print("[green]Weekend Test Logging Success.[/green]")
                break

            # (核心交易邏輯...)

            # --- 2. 風控、固定停利與分批平倉 ---
            if trader.position != 0:
                risk_ts = timestamp if bar_is_fresh else datetime.now()
                # 僅在啟用移動停損或保本停損時才更新動態停損價
                if bar_is_fresh and (TRAILING_ENABLED or BREAK_EVEN_PTS > 0):
                    trader.update_trailing_stop(last_price)

                # 分批停利（3:1 模式下為關閉）
                if bar_is_fresh and TP.get('enabled', False) and abs(trader.position) == MGMT['lots_per_trade'] and not has_tp1_hit:
                    pnl_pts = (last_price - trader.entry_price) * (1 if trader.position > 0 else -1)
                    if pnl_pts >= TP['tp1_pts']:
                        msg = execute_trade("PARTIAL_EXIT", last_price, timestamp, TP['tp1_lots'], exit_reason="TP1")
                        if msg:
                            has_tp1_hit = True; trader.current_stop_loss = trader.entry_price

                # 優先檢查固定停損，再檢查固定停利（3:1 TP），最後才看 VWAP 出場
                stop_msg = None
                if USE_BBO_SIM and not live_ready:
                    stop_msg = _bbo_stop_or_tp(risk_ts, bbo_quote, last_price if bar_is_fresh else None)
                elif bar_is_fresh:
                    stop_msg = check_stop_loss(timestamp, last_price)
                    if not stop_msg and check_take_profit(trader.position, trader.entry_price, last_price, TAKE_PROFIT_PTS):
                        tp_price = trader.entry_price + (TAKE_PROFIT_PTS if trader.position > 0 else -TAKE_PROFIT_PTS)
                        stop_msg = execute_trade("EXIT", tp_price, timestamp, abs(trader.position), exit_reason="TAKE_PROFIT")
                        if stop_msg:
                            stop_msg = "[TP 3:1] " + stop_msg
                if not stop_msg and bar_is_fresh and trader.position != 0 and RISK.get("exit_on_vwap", False):
                    if (trader.position > 0 and last_price < vwap and not last_5m['opening_bullish']) or \
                       (trader.position < 0 and last_price > vwap and not last_5m['opening_bearish']):
                        stop_msg = execute_trade("EXIT", last_price, timestamp, abs(trader.position), exit_reason="VWAP")
                        if stop_msg:
                            stop_msg = "[VWAP] " + stop_msg
                
                if stop_msg:
                    console.print(f"[bold yellow][{timestamp}] {stop_msg}[/bold yellow]")
                    has_tp1_hit = False

            # --- 3. 進場邏輯（僅在新收盤的完整 5m K 棒評估一次，不於同一根舊棒重複追單） ---
            if trader.position == 0 and is_new_closed_bar and bar_is_fresh and not state_load_failed and last_entry_bar != timestamp:
                has_tp1_hit = False
                
                # 計算停損點數
                # 若 atr_multiplier > 0，使用 ATR 動態停損；否則使用固定停損
                if ATR_MULT > 0:
                    atr_series = calculate_atr(df_5m, length=ATR_LENGTH)
                    if not atr_series.empty:
                        current_atr = atr_series.iloc[-1]
                        if not pd.isna(current_atr):
                            stop_loss_pts = current_atr * ATR_MULT
                        else:
                            stop_loss_pts = RISK["stop_loss_pts"]
                    else:
                        stop_loss_pts = RISK["stop_loss_pts"]
                else:
                    stop_loss_pts = RISK["stop_loss_pts"]

                df_1h = processed_data.get("1h")
                entry_sig, entry_reason = evaluate_entry_signal(
                    df_5m=df_5m,
                    df_15m=df_15m,
                    df_1h=df_1h,
                    score=score,
                    strategy_cfg=STRATEGY,
                    risk_cfg=RISK,
                    mgmt_cfg=MGMT,
                    pb_confirm_bars=PB_CONFIRM_BARS,
                )

                if entry_sig in ("BUY", "SELL"):
                    if not live_ready or check_funds_for_live(shioaji, MGMT["lots_per_trade"]):
                        fill_price = last_price
                        fill_note = "CLOSE"
                        if USE_BBO_SIM and not live_ready:
                            # 真實 BBO 穿價模擬：BUY 吃 ask、SELL 吃 bid；若無效/過期/價差過寬則拒絕進場
                            fill_price, fill_note = bbo_sim.simulate_entry(entry_sig, bbo_quote)
                            if fill_price is None:
                                console.print(f"[yellow][{timestamp}] ⏸ Entry blocked by BBO guard ({fill_note}) for {entry_sig} ({entry_reason})[/yellow]")
                                fill_price = None
                        if fill_price is not None:
                            console.print(f"[dim]🎯 Entry Signal ({entry_reason}): {entry_sig} @ {fill_price:.0f} [{fill_note}] | score={score:.1f} | SL={stop_loss_pts} / TP={TAKE_PROFIT_PTS}[/dim]")
                            be_arg = BREAK_EVEN_PTS if BREAK_EVEN_PTS > 0 else None
                            res = execute_trade(entry_sig, fill_price, timestamp, MGMT["lots_per_trade"], stop_loss=stop_loss_pts, break_even_trigger=be_arg, entry_reason=entry_reason, quote=bbo_quote)
                            if res:
                                last_entry_bar = timestamp
                                _persist_state()

            if trader.position != 0:
                _persist_state()  # 保存移動停損與最新價
            _wait_for_next_poll()

    except KeyboardInterrupt: pass
    finally:
        # 結束時關閉原始 K 棒寫入器，並將本次抓到的即時 5m K 棒合併進回測主檔
        if kbar_writer is not None:
            kbar_writer.close()
        if not latest_live_5m.empty:
            total_rows = consolidate_kbars_to_master(latest_live_5m, master_kbars_path)
            console.print(f"[dim]💾 Consolidated live kbars → {master_kbars_path} (total {total_rows} rows)[/dim]")
        trader.save_report()
        if shioaji.is_logged_in:
            shioaji.logout()

if __name__ == "__main__":
    run_simulation("TMF")
