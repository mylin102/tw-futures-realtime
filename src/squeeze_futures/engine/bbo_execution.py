"""
真實買賣五檔（BBO: Best Bid / Best Offer）模擬成交引擎。
參考 tw-trading-unified 的 _extract_bbo 與穿價成交模型（Crossing the Spread）：
- 絕不使用收盤價偽造假 BBO，必須驗證 quality == "BBO_VALID"（bid > 0, ask > 0, ask >= bid）
- 買進（做多進場 / 空單停損平倉）一律吃 ask（賣一價）
- 賣出（做空進場 / 多單停損平倉）一律吃 bid（買一價）
- 限價停利（TP）：多單需 bid >= tp_price、空單需 ask <= tp_price 才成交
- 進場內建價差保護（spread > max_spread_pts 拒絕追單）與報價新鮮度檢查（stale quote guard）
"""
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Optional, Tuple


@dataclass(frozen=True)
class BBOQuote:
    """單筆最佳買賣報價快照"""
    bid: Optional[float]
    ask: Optional[float]
    quality: str  # "BBO_VALID" | "TICK_ONLY" | "DATA_QUALITY_BLOCKED"
    timestamp: datetime
    bid_volume: Optional[int] = None
    ask_volume: Optional[int] = None

    @property
    def is_valid(self) -> bool:
        return self.quality == "BBO_VALID" and self.bid is not None and self.ask is not None

    @property
    def spread(self) -> Optional[float]:
        if not self.is_valid:
            return None
        return float(self.ask - self.bid)

    def is_fresh(self, now: datetime, max_age_secs: float = 15.0) -> bool:
        """檢查報價是否在允許的新鮮度視窗內"""
        if not self.is_valid:
            return False
        age = (now - self.timestamp).total_seconds()
        return 0 <= age <= max_age_secs or age < 0


def _first_item(value: Any) -> Any:
    """從 list/tuple 取出第一檔（五檔報價陣列的買一/賣一），純量則直接回傳"""
    if isinstance(value, (list, tuple)):
        return value[0] if value else None
    return value


def extract_bbo(quote_obj: Any, now: Optional[datetime] = None) -> BBOQuote:
    """
    從 Shioaji BidAskFOPv1 / Snapshot / dict 物件提取真實 BBO 並分類報價品質。
    不以 Close/Last 偽造 Bid/Ask，確保模擬成交反映真實盤口。
    """
    ts = now or datetime.now()

    if quote_obj is None:
        return BBOQuote(None, None, "DATA_QUALITY_BLOCKED", ts)

    def _get(attr: str):
        if isinstance(quote_obj, dict):
            return quote_obj.get(attr)
        return getattr(quote_obj, attr, None)

    # 優先讀取 Shioaji BidAskFOPv1 / Snapshot 的 bid_price、ask_price（支援 list 或 scalar）
    raw_bid = _first_item(_get("bid_price"))
    raw_ask = _first_item(_get("ask_price"))
    if raw_bid is None:
        raw_bid = _first_item(_get("bid"))
    if raw_ask is None:
        raw_ask = _first_item(_get("ask"))

    raw_bid_vol = _first_item(_get("bid_volume"))
    raw_ask_vol = _first_item(_get("ask_volume"))
    # 若物件內含 buy_price / sell_price（Snapshot 舊欄位名稱），也可相容讀取
    if raw_bid is None:
        raw_bid = _first_item(_get("buy_price"))
    if raw_ask is None:
        raw_ask = _first_item(_get("sell_price"))

    if raw_bid is not None and raw_ask is not None:
        try:
            bid_val = float(raw_bid)
            ask_val = float(raw_ask)
            if bid_val > 0 and ask_val > 0 and ask_val >= bid_val:
                bid_vol = int(raw_bid_vol) if raw_bid_vol is not None else None
                ask_vol = int(raw_ask_vol) if raw_ask_vol is not None else None
                return BBOQuote(
                    bid=bid_val,
                    ask=ask_val,
                    quality="BBO_VALID",
                    timestamp=ts,
                    bid_volume=bid_vol,
                    ask_volume=ask_vol,
                )
        except (TypeError, ValueError):
            pass

    # 若無有效 BBO，檢查是否至少有 last/close 供診斷分類
    raw_last = _first_item(_get("last"))
    if raw_last is None:
        raw_last = _first_item(_get("close"))
    if raw_last is not None:
        try:
            if float(raw_last) > 0:
                return BBOQuote(None, None, "TICK_ONLY", ts)
        except (TypeError, ValueError):
            pass

    return BBOQuote(None, None, "DATA_QUALITY_BLOCKED", ts)


class BBOExecutionSimulator:
    """
    基於真實 Bid/Ask 的模擬下單成交器：
    - 進場（MKP / 穿價）：檢查報價有效、新鮮、價差 <= max_spread_pts；BUY 吃 ask，SELL 吃 bid。
    - 停損（MKP / 必走）：多單 bid <= stop_loss 時以真實 bid 成交；空單 ask >= stop_loss 時以真實 ask 成交。
    - 停利（LMT / 被動掛單）：多單 bid >= tp_price 時以 tp_price 成交；空單 ask <= tp_price 時以 tp_price 成交。
    """

    def __init__(self, max_spread_pts: float = 5.0, max_quote_age_secs: float = 15.0):
        self.max_spread_pts = float(max_spread_pts)
        self.max_quote_age_secs = float(max_quote_age_secs)

    def simulate_entry(
        self,
        side: str,
        quote: Optional[BBOQuote],
        now: Optional[datetime] = None,
    ) -> Tuple[Optional[float], str]:
        """
        模擬進場成交。
        回傳 (fill_price, reason)：若報價無效、過期或價差過寬，回傳 (None, reject_reason)。
        """
        check_now = now or datetime.now()
        if quote is None or not quote.is_valid:
            return None, f"REJECT_INVALID_BBO:{getattr(quote, 'quality', 'NONE')}"
        if not quote.is_fresh(check_now, self.max_quote_age_secs):
            return None, "REJECT_STALE_BBO"

        spread = quote.spread
        if spread is not None and spread > self.max_spread_pts:
            return None, f"REJECT_WIDE_SPREAD:{spread:.1f}>{self.max_spread_pts:.1f}"

        side_upper = side.upper()
        if side_upper == "BUY":
            # 做多進場主動吃賣一價（ask）
            return float(quote.ask), f"BBO_ASK(bid={quote.bid:.0f},ask={quote.ask:.0f},spread={spread:.1f})"
        if side_upper == "SELL":
            # 做空進場主動吃買一價（bid）
            return float(quote.bid), f"BBO_BID(bid={quote.bid:.0f},ask={quote.ask:.0f},spread={spread:.1f})"
        return None, f"REJECT_UNKNOWN_SIDE:{side}"

    def check_stop_loss_fill(
        self,
        position: int,
        stop_loss_price: Optional[float],
        quote: Optional[BBOQuote],
        now: Optional[datetime] = None,
    ) -> Tuple[Optional[float], str]:
        """
        以真實 BBO 檢查停損觸發與成交價：
        - 多單（position > 0）：bid <= stop_loss_price → 以當下真實 bid 成交（自然反映跳空滑價）
        - 空單（position < 0）：ask >= stop_loss_price → 以當下真實 ask 成交
        """
        if position == 0 or stop_loss_price is None:
            return None, "NO_STOP"
        check_now = now or datetime.now()
        if quote is None or not quote.is_valid or not quote.is_fresh(check_now, self.max_quote_age_secs):
            return None, "STALE_OR_INVALID_BBO"

        if position > 0 and quote.bid <= stop_loss_price:
            slip = stop_loss_price - quote.bid
            return float(quote.bid), f"BBO_SL_BID(sl={stop_loss_price:.0f},fill={quote.bid:.0f},slip={slip:.1f})"
        if position < 0 and quote.ask >= stop_loss_price:
            slip = quote.ask - stop_loss_price
            return float(quote.ask), f"BBO_SL_ASK(sl={stop_loss_price:.0f},fill={quote.ask:.0f},slip={slip:.1f})"
        return None, "NOT_TRIGGERED"

    def check_take_profit_fill(
        self,
        position: int,
        entry_price: float,
        take_profit_pts: float,
        quote: Optional[BBOQuote],
        now: Optional[datetime] = None,
    ) -> Tuple[Optional[float], str]:
        """
        以真實 BBO 檢查限價停利成交：
        - 多單（position > 0）：bid >= entry_price + take_profit_pts → 以 tp_price 成交
        - 空單（position < 0）：ask <= entry_price - take_profit_pts → 以 tp_price 成交
        """
        if position == 0 or not take_profit_pts or take_profit_pts <= 0:
            return None, "NO_TP"
        check_now = now or datetime.now()
        if quote is None or not quote.is_valid or not quote.is_fresh(check_now, self.max_quote_age_secs):
            return None, "STALE_OR_INVALID_BBO"

        if position > 0:
            tp_price = entry_price + take_profit_pts
            if quote.bid >= tp_price:
                return float(tp_price), f"BBO_TP_LMT(tp={tp_price:.0f},bid={quote.bid:.0f})"
        else:
            tp_price = entry_price - take_profit_pts
            if quote.ask <= tp_price:
                return float(tp_price), f"BBO_TP_LMT(tp={tp_price:.0f},ask={quote.ask:.0f})"
        return None, "NOT_TRIGGERED"
