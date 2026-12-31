import os
import logging
import threading
import time
import pandas as pd
from dotenv import load_dotenv
from datetime import datetime, timedelta, time as dt_time
from typing import Callable, Optional, Dict, Any
from collections import deque


def is_contract_expired(delivery_date: Any, now: Optional[datetime] = None) -> bool:
    """
    判定台期所期貨合約是否已到期結算（參考 tw-trading-unified _is_contract_expired）：
    - 若今天 > 到期日 → 已到期
    - 若今天 == 到期日且時間 >= 13:30（台指期結算時間）→ 已到期
    """
    if not delivery_date:
        return False
    check_now = now or datetime.now()
    raw = str(delivery_date).strip()
    parsed_date = None
    for fmt in ("%Y/%m/%d", "%Y-%m-%d", "%Y%m%d"):
        try:
            parsed_date = datetime.strptime(raw, fmt).date()
            break
        except ValueError:
            continue
    if parsed_date is None:
        return False
    if check_now.date() > parsed_date:
        return True
    if check_now.date() == parsed_date and check_now.time() >= dt_time(13, 30):
        return True
    return False

try:
    import shioaji as sj
except ImportError:
    sj = None

load_dotenv()
from squeeze_futures.utils.date_utils import kbar_session
logger = logging.getLogger(__name__)

INTERVAL_MAP = {
    "1m": "1min",
    "5m": "5min",
    "15m": "15min",
    "30m": "30min",
    "60m": "1h",
    "1h": "1h",
}

SNAPSHOT_MIN_INTERVAL_SECS = 5  # BBO 快照最短補抓間隔


def _kbars_end_date() -> str:
    """
    每次呼叫時計算 api.kbars() 的結束日。
    Shioaji 的 end 預設值在匯入套件時就固定，長駐程序若不傳 end，跨日後只會拿到舊資料。
    往後多抓 3 天，涵蓋歸屬到下一交易日（含週末）的夜盤 K 棒。
    """
    return (datetime.now() + timedelta(days=3)).strftime("%Y-%m-%d")


class ShioajiClient:
    def __init__(self):
        self.api = None
        self.is_logged_in = False
        self._tick_callbacks = {}  # 儲存 tick 回呼函數
        self._kbar_callbacks = {}  # 儲存 K 棒回呼函數
        self._latest_kbars: Dict[str, deque] = {}  # 儲存最新 K 棒數據
        self._latest_bbo: Dict[str, Any] = {}  # 儲存各合約最新即時 BidAskFOPv1 五檔報價（BBOQuote）
        self._bidask_contracts: Dict[str, Any] = {}  # 記錄已訂閱 BidAsk 的合約，供重連後自動重訂
        self._kbar_1m_cache: Dict[str, pd.DataFrame] = {}  # 1m 原始 K 棒記憶體快取（避免每輪重拉 30 天吃爆 500MB 流量）
        self._last_snapshot_at: Dict[str, float] = {}  # BBO 快照補抓限流
        self._last_kbars_fetch_at: Dict[str, float] = {}  # 各商品上次呼叫 api.kbars() 的時間戳（120 秒限流）
        self.connection_dropped: bool = False  # 由 Shioaji event_callback 或斷線偵測標記
        self._reconnect_lock = threading.Lock()  # 防止並發重複重連
        if sj is None: return
        self.api = sj.Shioaji()

    def login(self, retries: int = 3, retry_delay: int = 10, sleep_fn: Callable = time.sleep):
        """
        登入 Shioaji API；若遇到 451 Too Many Connections 自動延長退避秒數（30/60/120s），避免無限重試撞線。
        """
        api_key = os.getenv("SHIOAJI_API_KEY")
        secret_key = os.getenv("SHIOAJI_SECRET_KEY")
        cert_path = os.getenv("SHIOAJI_CERT_PATH")
        cert_password = os.getenv("SHIOAJI_CERT_PASSWORD")
        if not all([api_key, secret_key]): return False
        if self.api is None and sj is not None:
            self.api = sj.Shioaji()
        for attempt in range(1, retries + 1):
            try:
                self.api.login(api_key=api_key, secret_key=secret_key, fetch_contract=True)
                if cert_path and os.path.exists(cert_path):
                    self.api.activate_ca(ca_path=cert_path, ca_passwd=cert_password, person_id=api_key)
                self.is_logged_in = True
                self.connection_dropped = False
                return True
            except Exception as e:
                err_str = str(e)
                is_451 = ("451" in err_str) or ("Too Many Connections" in err_str)
                logger.error(f"Shioaji login failed (attempt {attempt}/{retries}): {e}")
                if attempt < retries:
                    # 451 連線數滿額時使用較長退避（30s -> 60s -> 120s），一般錯誤使用 retry_delay
                    delay = min(30 * (2 ** (attempt - 1)), 120) if is_451 else retry_delay
                    if is_451:
                        logger.warning(f"451 Too Many Connections detected — backing off {delay}s before retry")
                    sleep_fn(delay)
        return False

    def subscribe_market_data(self, contract, callback: Callable):
        """
        訂閱市場數據（使用 callback 模式）
        
        Args:
            contract: Shioaji 合約物件
            callback: 回呼函數，接收 (contract, tick) 參數
        """
        if not self.is_logged_in: return False
        try:
            self.api.quote.subscribe(
                contract,
                quote_type=sj.constant.QuoteType.Tick,
                callback=callback
            )
            return True
        except Exception as e:
            logger.error(f"Subscribe failed: {e}")
            return False

    def subscribe_bidask(self, contract) -> bool:
        """
        訂閱期貨五檔即時報價（BidAskFOPv1），供模擬下單取得真實 bid/ask 價差。
        """
        if not self.is_logged_in or contract is None or sj is None:
            return False
        try:
            from squeeze_futures.engine.bbo_execution import extract_bbo

            def _on_bidask(_exchange, bidask):
                code = getattr(bidask, "code", None) or getattr(contract, "code", "")
                quote = extract_bbo(bidask, now=datetime.now())
                if quote.is_valid:
                    self._latest_bbo[code] = quote

            self.api.quote.set_on_bidask_fop_v1_callback(_on_bidask)
            self.api.quote.subscribe(
                contract,
                quote_type=sj.constant.QuoteType.BidAsk,
                version=sj.constant.QuoteVersion.v1,
            )
            code = getattr(contract, "code", "")
            if code:
                self._bidask_contracts[code] = contract
            return True
        except Exception as e:
            logger.error(f"Subscribe BidAsk failed: {e}")
            return False

    def unsubscribe_bidask(self, contract) -> bool:
        """退訂舊合約的 BidAsk 五檔報價（結算日換月切換時使用）"""
        if not self.is_logged_in or contract is None or sj is None:
            return False
        try:
            self.api.quote.unsubscribe(
                contract,
                quote_type=sj.constant.QuoteType.BidAsk,
                version=sj.constant.QuoteVersion.v1,
            )
            code = getattr(contract, "code", "")
            if code:
                self._bidask_contracts.pop(code, None)
                self._latest_bbo.pop(code, None)
            return True
        except Exception as e:
            logger.error(f"Unsubscribe BidAsk failed: {e}")
            return False

    def get_remaining_quota_mb(self) -> Optional[float]:
        """查詢 Shioaji 當日剩餘流量配額（MB）；無法查詢時回傳 None"""
        if not self.is_logged_in or self.api is None:
            return None
        try:
            usage = self.api.usage()
            rem = getattr(usage, "remaining_bytes", None)
            if isinstance(rem, (int, float)):
                return float(rem) / (1024 * 1024)
        except Exception:
            pass
        return None

    def setup_event_callback(self) -> bool:
        """
        監聽 Shioaji Solace 連線事件（參考 tw-trading-unified 的 _setup_event_callback）：
        - event_code 1 / 12：連線中斷 / 開始重連 → 標記 connection_dropped = True
        - event_code 13：底層重連成功 → 恢復狀態並自動重訂 BidAsk 五檔
        - event_code 20：GD flow 失效 → 強制重訂 BidAsk 五檔
        """
        if self.api is None:
            return False
        try:
            def _on_event(resp_code, event_code, info, event):
                self._handle_quote_event(resp_code, event_code, info, event)

            self.api.quote.set_event_callback(_on_event)
            return True
        except Exception as e:
            logger.error(f"Setup event callback failed: {e}")
            return False

    def _handle_quote_event(self, resp_code, event_code, info, event) -> None:
        """處理 Shioaji 連線事件（拆出純方法以便單元測試）"""
        if event_code in (1, 12):
            logger.warning(f"Shioaji session dropped (event_code={event_code}): {event} | {info}")
            self.connection_dropped = True
        elif event_code == 13:
            logger.info(f"Shioaji session reconnected (event_code=13): {event}")
            self.connection_dropped = False
            for con in list(self._bidask_contracts.values()):
                self.subscribe_bidask(con)
        elif event_code == 20:
            logger.warning(f"Shioaji GD flow error (event_code=20), resubscribing BidAsk...")
            for con in list(self._bidask_contracts.values()):
                self.subscribe_bidask(con)

    def reconnect(
        self,
        ticker: str = "TMF",
        *,
        resubscribe_bidask: bool = True,
        max_attempts: int = 3,
        backoff_seconds: tuple = (5, 15, 30),
        min_remaining_mb: float = 25.0,
        api_factory: Optional[Callable] = None,
        sleep_fn: Callable = time.sleep,
    ):
        """
        重建全新 Shioaji() 實例並重新登入與恢復訂閱（參考 tw-trading-unified SessionReconnectController）。
        內建每日流量配額防呆：若剩餘配額低於 min_remaining_mb（預設 25 MB），停止重連避免 fetch_contract 燒光配額。
        回傳重連後的近月合約物件；若重試皆失敗或配額不足回傳 None。
        """
        if not self._reconnect_lock.acquire(blocking=False):
            return None
        try:
            # 流量配額防呆：避免已接近 500MB 上限時仍反覆 login(fetch_contract=True) 耗盡剩餘流量
            rem_mb = self.get_remaining_quota_mb()
            if rem_mb is not None and rem_mb < min_remaining_mb:
                logger.error(
                    f"Shioaji reconnect aborted by quota guard: remaining={rem_mb:.1f} MB < {min_remaining_mb:.1f} MB"
                )
                self.connection_dropped = True
                return None

            factory = api_factory or (sj.Shioaji if sj is not None else None)
            if factory is None:
                return None

            for attempt in range(1, max_attempts + 1):
                logger.warning(f"Shioaji reconnect attempt {attempt}/{max_attempts}...")
                try:
                    # 先嘗試釋放舊連線，避免累積同帳號重複連線數被券商踢掉
                    try:
                        if self.api is not None:
                            self.api.logout()
                    except Exception:
                        pass

                    self.is_logged_in = False
                    self._latest_bbo.clear()
                    self.api = factory()

                    if not self.login(retries=1, retry_delay=1):
                        raise RuntimeError("login returned False")

                    self.setup_event_callback()
                    contract = self.get_futures_contract(ticker)
                    if contract is None:
                        raise RuntimeError(f"contract unavailable for {ticker}")

                    if resubscribe_bidask:
                        self.subscribe_bidask(contract)

                    self.connection_dropped = False
                    logger.info(f"Shioaji reconnect succeeded on attempt {attempt} ({getattr(contract, 'code', ticker)})")
                    return contract
                except Exception as exc:
                    logger.error(f"Shioaji reconnect attempt {attempt}/{max_attempts} failed: {exc}")
                    if attempt < max_attempts and backoff_seconds:
                        idx = min(attempt - 1, len(backoff_seconds) - 1)
                        sleep_fn(backoff_seconds[idx])

            self.connection_dropped = True
            return None
        finally:
            self._reconnect_lock.release()

    def get_bbo_quote(self, contract, max_age_secs: float = 15.0):
        """
        取得最新真實 BBO 報價（BBOQuote）：
        1. 優先使用即時訂閱快取的 BidAskFOPv1（須在 max_age_secs 內）。
        2. 若快取不存在或已過期，主動向 Shioaji 呼叫 snapshots([contract]) 補抓買一/賣一。
        """
        from squeeze_futures.engine.bbo_execution import BBOQuote, extract_bbo

        now = datetime.now()
        code = getattr(contract, "code", None) if contract is not None else None
        cached = self._latest_bbo.get(code) if code else None
        if cached is not None and cached.is_fresh(now, max_age_secs):
            return cached

        if not self.is_logged_in or contract is None or self.api is None:
            return BBOQuote(None, None, "DATA_QUALITY_BLOCKED", now)

        # 持倉時風控每秒呼叫一次；快照失敗或無效時不得跟著每秒重打
        if time.time() - self._last_snapshot_at.get(code, 0.0) < SNAPSHOT_MIN_INTERVAL_SECS:
            return BBOQuote(None, None, "DATA_QUALITY_BLOCKED", now)
        self._last_snapshot_at[code] = time.time()

        try:
            snaps = self.api.snapshots([contract])
            if snaps:
                quote = extract_bbo(snaps[0], now=datetime.now())
                if quote.is_valid and code:
                    self._latest_bbo[code] = quote
                return quote
        except Exception as e:
            logger.error(f"Fetch BBO snapshot failed: {e}")

        return BBOQuote(None, None, "DATA_QUALITY_BLOCKED", now)

    def unsubscribe_market_data(self, contract):
        """取消訂閱市場數據"""
        if not self.is_logged_in: return False
        try:
            self.api.quote.unsubscribe(contract)
            return True
        except Exception as e:
            logger.error(f"Unsubscribe failed: {e}")
            return False

    def get_multi_tf_klines(
        self,
        ticker: str,
        intervals: tuple[str, ...] = ("5m", "15m", "1h"),
        *,
        min_fetch_interval_secs: float = 120.0,
        warmup_days: int = 25,  # Shioaji api.kbars() 限制日期區間不可超過 30 天，25 天安全且足夠 1h EMA 暖機
        incremental_days: int = 1,
        force_refresh: bool = False,
        closed_only: bool = True,  # 只放行最後一分鐘已定稿的桶
    ) -> Dict[str, pd.DataFrame]:
        """
        低流量多週期 K 棒取得器（參考 tw-trading-unified IngestionService 的 120s 限流 + 增量合併）：
        - 首次暖機抓一次 warmup_days（30 天）1m K 棒存入記憶體快取；
        - 後續每隔 min_fetch_interval_secs（預設 120 秒）僅增量抓最近 1 天 1m K 棒合併進快取；
        - 所有週期（5m / 15m / 1h）皆從同一份記憶體 1m 快取於本機重採樣，單日總流量 < 5 MB。
        """
        if not self.is_logged_in:
            return {}

        now_ts = time.time()
        cached_1m = self._kbar_1m_cache.get(ticker)
        last_fetch = self._last_kbars_fetch_at.get(ticker, 0.0)
        need_fetch = force_refresh or cached_1m is None or cached_1m.empty or (now_ts - last_fetch >= min_fetch_interval_secs)

        if need_fetch:
            try:
                contract = self.get_futures_contract(ticker)
                if not contract:
                    return {}
                lookback = warmup_days if (cached_1m is None or cached_1m.empty) else incremental_days
                start_date = (datetime.now() - timedelta(days=lookback)).strftime("%Y-%m-%d")
                kbars = self.api.kbars(contract, start=start_date, end=_kbars_end_date())
                df_new = pd.DataFrame({**kbars})
                if not df_new.empty:
                    df_new.ts = pd.to_datetime(df_new.ts)
                    df_new.set_index("ts", inplace=True)
                    df_new = df_new[["Open", "High", "Low", "Close", "Volume"]].dropna(subset=["Open", "High", "Low", "Close"])
                    if cached_1m is not None and not cached_1m.empty:
                        merged = pd.concat([cached_1m, df_new])
                        merged = merged[~merged.index.duplicated(keep="last")].sort_index()
                        # 保留最近 35 天避免記憶體無限增長
                        cutoff = merged.index[-1] - timedelta(days=35)
                        cached_1m = merged[merged.index >= cutoff]
                    else:
                        cached_1m = df_new.sort_index()
                    self._kbar_1m_cache[ticker] = cached_1m
                    self._last_kbars_fetch_at[ticker] = now_ts
                elif cached_1m is None or cached_1m.empty:
                    return {}
            except Exception as e:
                logger.error(f"get_multi_tf_klines failed for {ticker}: {e}")
                if cached_1m is None or cached_1m.empty:
                    return {}

        if cached_1m is None or cached_1m.empty:
            return {}

        out: Dict[str, pd.DataFrame] = {}
        # Shioaji 1m 的 ts 是該分鐘的「終點」，故桶 T 包含 (T-interval, T]。
        # ts==T 那一分鐘可能在走完前就被抓進快取，因此只有快取裡出現 T 之後的分鐘才放行桶 T；
        # 代價是每盤最後一根要到下一盤開盤後才放行（收盤時本來就不進場）。
        last_1m_ts = cached_1m.index[-1]
        # 盤外的零星分鐘（例如 13:46）不進指標，但仍可作為前一根已定稿的證據
        session_1m = cached_1m[[kbar_session(ts) != "OFF" for ts in cached_1m.index]]
        for iv in intervals:
            rule = INTERVAL_MAP.get(iv, iv)
            if rule == "1min":
                out[iv] = cached_1m.copy()
            else:
                resampled = session_1m.resample(rule, label="right", closed="right").agg({
                    "Open": "first",
                    "High": "max",
                    "Low": "min",
                    "Close": "last",
                    "Volume": "sum",
                }).dropna(subset=["Open", "High", "Low", "Close"])
                if closed_only and not resampled.empty:
                    # 過濾掉尚未收齊所有 1m 分鐘棒的最後一個桶（同時免疫 120s 快取延遲與 API 延遲）
                    resampled = resampled[resampled.index < last_1m_ts]
                out[iv] = resampled
        return out

    def get_kline(self, ticker: str, interval: str = "5m"):
        """
        獲取 K 棒數據（polling 模式，向後相容）
        
        Args:
            ticker: 商品代號
            interval: 週期 (5m, 15m, 1h)
            
        Returns:
            DataFrame with OHLCV data
        """
        if not self.is_logged_in: return pd.DataFrame()
        try:
            contract = self.get_futures_contract(ticker)
            if not contract: return pd.DataFrame()
            # 依週期動態決定回溯天數，確保 15m/1h 至少有足夠 K 棒計算 EMA60 與指標（原固定 3 天會導致 1h 棒數不足）
            lookback_days = 3
            if interval in ("15m", "30m"):
                lookback_days = 10
            elif interval in ("60m", "1h"):
                lookback_days = 25  # 避免超過 Shioaji 30 天限制
            start_date = (datetime.now() - timedelta(days=lookback_days)).strftime("%Y-%m-%d")
            kbars = self.api.kbars(contract, start=start_date, end=_kbars_end_date())
            df = pd.DataFrame({**kbars})
            if df.empty: return df
            df.ts = pd.to_datetime(df.ts)
            df.set_index('ts', inplace=True)
            rule = INTERVAL_MAP.get(interval, interval)
            if rule != "1min":
                df = df.resample(rule, label="right", closed="right").agg({
                    "Open": "first",
                    "High": "max",
                    "Low": "min",
                    "Close": "last",
                    "Volume": "sum",
                })
            df = df.rename(columns={'Open':'Open','High':'High','Low':'Low','Close':'Close','Volume':'Volume'})
            return df.dropna(subset=["Open", "High", "Low", "Close"])
        except Exception: return pd.DataFrame()

    def start_kbar_callback(self, contract, interval: str, callback: Callable):
        """
        啟動 K 棒回呼（非同步接收 K 棒更新）
        
        Args:
            contract: Shioaji 合約物件
            interval: K 棒週期 (1min, 5min, etc.)
            callback: 回呼函數，接收 (contract, kbar) 參數
            
        Kbar 物件屬性:
            - ts: timestamp
            - Open, High, Low, Close: 價格
            - Volume: 成交量
            - amount: 成交金額
        """
        if not self.is_logged_in: return False
        try:
            # 訂閱 K 棒數據
            self.api.quote.subscribe(
                contract,
                quote_type=sj.constant.QuoteType.Quote,
                callback=callback
            )
            logger.info(f"Subscribed to {contract.code} kbar ({interval})")
            return True
        except Exception as e:
            logger.error(f"Kbar callback subscription failed: {e}")
            return False

    def get_available_margin(self):
        """查詢期貨帳戶可用保證金 (TWD)"""
        if not self.is_logged_in: return 0
        try:
            margins = self.api.get_account_margin()
            if margins:
                return float(margins[0].available_margin)
            return 0
        except Exception as e:
            logger.error(f"Failed to fetch margin: {e}")
            return 0

    def get_futures_contract(self, ticker: str, now: Optional[datetime] = None):
        """
        解析目前有效的近月期貨合約（結算日 13:30 後自動排除已到期合約並切換至次月）。
        """
        if not self.is_logged_in: return None
        try:
            if ticker == 'TXFR1': return self.api.Contracts.Futures.TXF.TXFR1
            if ticker == 'MXFR1': return self.api.Contracts.Futures.MXF.MXFR1
            if ticker == 'TMF':
                all_tmf = [c for c in self.api.Contracts.Futures.TMF if getattr(c, "delivery_month", None)]
                # 排除已到期（含結算日 >= 13:30）的合約，確保 13:30 後自動換月
                valid = [c for c in all_tmf if not is_contract_expired(getattr(c, "delivery_date", None), now=now)]
                pool = valid if valid else all_tmf
                return sorted(
                    pool,
                    key=lambda x: (str(getattr(x, "delivery_date", "") or ""), str(getattr(x, "delivery_month", "") or "")),
                )[0]
            return None
        except Exception: return None

    def place_order(self, contract, action: str, quantity: int, price: float = 0):
        if not self.is_logged_in: return None
        try:
            action_value = action
            if sj is not None and isinstance(action, str):
                normalized = action.strip().lower()
                if normalized == "buy":
                    action_value = sj.constant.Action.Buy
                elif normalized == "sell":
                    action_value = sj.constant.Action.Sell
            order = self.api.Order(
                action=action_value, price=price, quantity=quantity,
                order_type=sj.constant.OrderType.MTL,
                price_type=sj.constant.FuturesPriceType.MKT if price == 0 else sj.constant.FuturesPriceType.LMT,
                market_type=sj.constant.FuturesMarketType.Night if datetime.now().hour >= 15 or datetime.now().hour < 5 else sj.constant.FuturesMarketType.Common,
                account=self.api.futopt_account,
            )
            trade = self.api.place_order(contract, order)
            return trade
        except Exception as e:
            logger.error(f"Order placement failed: {e}")
            return None

    def update_order(self, trade, price: float, quantity: int = 1):
        """改單（移動停損用，不刪單重下以保留排隊順位）"""
        if not self.is_logged_in: return False
        try:
            self.api.update_order(trade, price=price, qty=quantity)
            return True
        except Exception as e:
            logger.error(f"Update order failed: {e}")
            return False

    def cancel_order(self, trade):
        """撤單（停利成交後撤銷場上停損單）"""
        if not self.is_logged_in: return False
        try:
            self.api.cancel_order(trade)
            return True
        except Exception as e:
            logger.error(f"Cancel order failed: {e}")
            return False

    def logout(self):
        """登出並取消所有訂閱（包含 BidAsk 五檔、Tick、Kbar），徹底釋放 Shioaji session 與快取"""
        for contract in list(self._bidask_contracts.values()):
            self.unsubscribe_bidask(contract)
        for contract in list(self._kbar_callbacks.keys()):
            self.unsubscribe_market_data(contract)
        for contract in list(self._tick_callbacks.keys()):
            self.unsubscribe_market_data(contract)
        self._bidask_contracts.clear()
        self._kbar_callbacks.clear()
        self._tick_callbacks.clear()
        self._latest_bbo.clear()
        self._kbar_1m_cache.clear()
        self._last_kbars_fetch_at.clear()
        self._last_snapshot_at = {}
        
        if self.api:
            try:
                self.api.logout()
            except Exception as e:
                logger.error(f"Shioaji logout error: {e}")
        self.is_logged_in = False
        self.connection_dropped = False
