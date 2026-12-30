#!/usr/bin/env python3
"""
Squeeze Futures 即時交易儀表板（3:1 盈虧比 + 真實 BBO 盤口監控版）
使用 Streamlit 建立即時更新的監控介面

執行：
  .venv/bin/python -m streamlit run src/squeeze_futures/ui/dashboard.py --server.port 8200
"""

from datetime import datetime
import json
import os
from pathlib import Path
import re
import sys
import pandas as pd
import streamlit as st
import yaml

# 確保可匯入 squeeze_futures.utils.date_utils 計算台期所交易日
_SRC_DIR = str(Path(__file__).resolve().parents[2])
if _SRC_DIR not in sys.path:
    sys.path.insert(0, _SRC_DIR)

from squeeze_futures.utils.date_utils import get_taifex_session_label, get_trading_day  # 台期所交易日與盤別判定

# 頁面配置
st.set_page_config(
    page_title="Squeeze Futures 3:1 交易監控",
    page_icon="📊",
    layout="wide",
    initial_sidebar_state="expanded",
)

# 調整整體與指標卡片字體大小：同步鎖定 Streamlit 1.55 內部 div/p 節點，確保所有 KPI、盤口與權益卡片數字一致縮小
st.markdown(
    """
<style>
    html, body, [class*="css"] {
        font-size: 16px !important;
    }
    [data-testid="stMetricValue"],
    [data-testid="stMetricValue"] > div {
        font-size: 1.25rem !important;
        font-weight: 700 !important;
        line-height: 1.25 !important;
    }
    [data-testid="stMetricLabel"],
    [data-testid="stMetricLabel"] p {
        font-size: 0.9rem !important;
    }
    [data-testid="stMetricDelta"],
    [data-testid="stMetricDelta"] > div {
        font-size: 0.8rem !important;
    }
    .stDataFrame {
        font-size: 15px !important;
    }
</style>
""",
    unsafe_allow_html=True,
)

# 路徑設定
CONFIG_FILE = Path("config/trade_config.yaml")
LOG_FILE = Path("logs/automation.log")
MARKET_DIR = Path("logs/market_data")
TRADE_DIR = Path("exports/trades")


def load_trade_config() -> dict:
    """讀取 config/trade_config.yaml"""
    if not CONFIG_FILE.exists():
        return {}
    try:
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            return yaml.safe_load(f) or {}
    except Exception:
        return {}


@st.cache_data(ttl=2)
def load_market_data(date_compact: str | None = None) -> pd.DataFrame | None:
    """優先載入指定日期的市場指標 CSV；找不到則退回最新一份"""
    if not MARKET_DIR.exists():
        return None

    files = list(MARKET_DIR.glob(f"TMF_{date_compact}*.csv")) if date_compact else []
    if not files:
        files = list(MARKET_DIR.glob("TMF_*.csv"))
    if not files:
        return None

    try:
        latest_file = max(files, key=os.path.getmtime)
        df = pd.read_csv(latest_file, index_col=0, parse_dates=True)
        df = df.sort_index()
        df = df[~df.index.duplicated(keep="last")]
        return df
    except Exception as e:
        st.error(f"載入市場數據失敗：{e}")
        return None


@st.cache_data(ttl=2)
def load_trades(date_compact: str, date_iso: str) -> pd.DataFrame:
    """
    載入交易紀錄：
    1. 優先讀取結構化 JSON（exports/trades/TMF_{YYYYMMDD}_trades.json）
    2. 備援解析 logs/automation.log（並依所選日期 YYYY-MM-DD 過濾）
    """
    json_path = TRADE_DIR / f"TMF_{date_compact}_trades.json"
    if json_path.exists():
        try:
            with open(json_path, "r", encoding="utf-8") as f:
                records = json.load(f)
            if isinstance(records, list) and records:
                df = pd.DataFrame(records)
                for col, default in [("timestamp", ""), ("type", ""), ("price", 0.0), ("lots", 1), ("pnl", 0.0), ("reason", "")]:
                    if col not in df.columns:
                        df[col] = default
                df["price"] = pd.to_numeric(df["price"], errors="coerce").fillna(0.0)
                df["pnl"] = pd.to_numeric(df["pnl"], errors="coerce").fillna(0.0)
                df["lots"] = pd.to_numeric(df["lots"], errors="coerce").fillna(1).astype(int)
                return df
        except Exception:
            pass

    # 備援：解析 logs/automation.log（正確依 date_iso 過濾，不再混入舊月份紀錄）
    trades = []
    if LOG_FILE.exists():
        with open(LOG_FILE, "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                if date_iso not in line:
                    continue
                try:
                    time_part = line.split("]")[0].replace("[", "").strip()
                    if "PARTIAL_EXIT" in line:
                        trade_type = "PARTIAL_EXIT"
                    elif "EXIT" in line:
                        trade_type = "EXIT"
                    elif "BUY" in line:
                        trade_type = "BUY"
                    elif "SELL" in line:
                        trade_type = "SELL"
                    else:
                        continue

                    price_match = re.search(r"(?:at|@)\s*([\d.]+)", line)
                    pnl_match = re.search(r"PnL:\s*([+\-\d,.]+)", line)
                    price = float(price_match.group(1)) if price_match else 0.0
                    pnl = float(pnl_match.group(1).replace(",", "")) if pnl_match else 0.0
                    trades.append(
                        {
                            "timestamp": time_part,
                            "type": trade_type,
                            "price": price,
                            "lots": 1,
                            "pnl": pnl,
                            "reason": "",
                        }
                    )
                except Exception:
                    pass

    return pd.DataFrame(trades) if trades else pd.DataFrame()


def detect_open_position(trades_df: pd.DataFrame) -> dict | None:
    """
    正確偵測目前未平倉部位（同時支援 BUY 多單與 SELL 空單，修正舊版忽略空單的 Bug）。
    回傳 dict(direction, entry_price, entry_time, lots) 或 None。
    """
    if trades_df is None or trades_df.empty:
        return None

    pos_dir = None
    entry_price = 0.0
    entry_time = ""
    lots = 0

    for _, row in trades_df.iterrows():
        t = str(row.get("type", "")).upper()
        if t == "BUY":
            pos_dir = "LONG"
            entry_price = float(row.get("price", 0.0))
            entry_time = str(row.get("timestamp", ""))
            lots = int(row.get("lots", 1))
        elif t == "SELL":
            pos_dir = "SHORT"
            entry_price = float(row.get("price", 0.0))
            entry_time = str(row.get("timestamp", ""))
            lots = int(row.get("lots", 1))
        elif t in ("EXIT", "PARTIAL_EXIT", "PARTIAL"):
            exit_lots = int(row.get("lots", lots or 1))
            if t == "EXIT" or exit_lots >= lots:
                pos_dir = None
                lots = 0
            else:
                lots -= exit_lots

    if pos_dir is None or lots <= 0:
        return None
    return {"direction": pos_dir, "entry_price": entry_price, "entry_time": entry_time, "lots": lots}


def calculate_metrics(trades_df: pd.DataFrame, cfg: dict) -> dict:
    """計算 3:1 策略核心績效指標（含期望值 R、實質賺賠比、最大回撤、權益曲線）"""
    initial_balance = float(cfg.get("execution", {}).get("initial_balance", 100000))
    sl_pts = float(cfg.get("risk_mgmt", {}).get("stop_loss_pts", 60))
    lots = int(cfg.get("trade_mgmt", {}).get("lots_per_trade", 1))
    risk_cash_1r = max(sl_pts * lots * 10.0, 1.0)  # TMF 每點 10 TWD

    base = {
        "total_pnl": 0.0,
        "total_trades": 0,
        "win_rate": 0.0,
        "avg_win": 0.0,
        "avg_loss": 0.0,
        "realized_rr": 0.0,
        "expectancy_r": 0.0,
        "profit_factor": 0.0,
        "max_drawdown": 0.0,
        "winning_trades": 0,
        "losing_trades": 0,
        "initial_balance": initial_balance,
        "current_equity": initial_balance,
        "equity_curve": [initial_balance],
    }

    if trades_df is None or trades_df.empty:
        return base

    exits = trades_df[trades_df["type"].isin(["EXIT", "PARTIAL_EXIT", "PARTIAL"])].copy()
    if exits.empty:
        return base

    pnls = exits["pnl"].astype(float)
    winning = pnls[pnls > 0]
    losing = pnls[pnls <= 0]

    total_pnl = float(pnls.sum())
    win_rate = float((pnls > 0).mean() * 100.0)
    avg_win = float(winning.mean()) if len(winning) else 0.0
    avg_loss = float(abs(losing.mean())) if len(losing) else 0.0
    realized_rr = (avg_win / avg_loss) if avg_loss > 0 else (float("inf") if avg_win > 0 else 0.0)
    expectancy_r = float(pnls.mean() / risk_cash_1r)

    gross_profit = float(winning.sum()) if len(winning) else 0.0
    gross_loss = float(abs(losing.sum())) if len(losing) else 0.0
    profit_factor = (gross_profit / gross_loss) if gross_loss > 0 else (float("inf") if gross_profit > 0 else 0.0)

    equity_series = [initial_balance] + (initial_balance + pnls.cumsum()).tolist()
    eq_s = pd.Series(equity_series)
    max_dd = float((eq_s - eq_s.cummax()).min())

    base.update(
        {
            "total_pnl": total_pnl,
            "total_trades": len(exits),
            "win_rate": win_rate,
            "avg_win": avg_win,
            "avg_loss": avg_loss,
            "realized_rr": realized_rr,
            "expectancy_r": expectancy_r,
            "profit_factor": profit_factor,
            "max_drawdown": max_dd,
            "winning_trades": int(len(winning)),
            "losing_trades": int(len(losing)),
            "current_equity": initial_balance + total_pnl,
            "equity_curve": equity_series,
        }
    )
    return base


# 讀取設定
config = load_trade_config()
is_live = bool(config.get("live_trading", False))
strategy_cfg = config.get("strategy", {})
risk_cfg = config.get("risk_mgmt", {})
mgmt_cfg = config.get("trade_mgmt", {})
exec_cfg = config.get("execution", {})

# 側邊欄
with st.sidebar:
    st.header("⚙️ 監控設定")

    # 預設為台期所當前交易日（例如 15:00 夜盤開盤後自動指向次一交易日，整晚資料不斷檔）
    default_trading_day = get_trading_day(datetime.now())
    selected_date = st.date_input("交易日期（TAIFEX 交易日）", value=default_trading_day, format="YYYY-MM-DD")

    if st.button("🔄 立即刷新", use_container_width=True):
        st.cache_data.clear()
        st.rerun()

    st.divider()
    st.header("📋 3:1 策略參數")

    if config:
        entry_score_th = strategy_cfg.get("entry_score", 70)
        sl_pts = risk_cfg.get("stop_loss_pts", 60)
        tp_pts = risk_cfg.get("take_profit_pts", 0) or strategy_cfg.get("partial_exit", {}).get("tp1_pts", 0)

        st.subheader("進場濾網")
        st.write(f"- **MTF Score**: ≥ {entry_score_th} / ≤ -{entry_score_th}")
        st.write(f"- **Fired Only**: {'✅' if strategy_cfg.get('fired_only') else '❌'}")
        st.write(f"- **1h EMA60 同向**: {'✅' if strategy_cfg.get('use_1h_ema_filter') else '❌'}")
        st.write(f"- **VWAP 進場**: {'✅' if strategy_cfg.get('use_vwap_entry') else '❌'}")
        st.write(f"- **Regime Filter**: `{strategy_cfg.get('regime_filter', 'mid')}`")

        st.subheader("停損 / 停利 / 部位")
        rr_label = f"{tp_pts / sl_pts:.1f}:1" if sl_pts and tp_pts else "N/A"
        st.write(f"- **固定停損 (1R)**: `{sl_pts}` pts")
        st.write(f"- **固定停利**: `{tp_pts}` pts（**{rr_label}**）")
        st.write(f"- **口數 / 上限**: `{mgmt_cfg.get('lots_per_trade', 1)}` / `{mgmt_cfg.get('max_positions', 1)}` 口")
        st.write(f"- **跳過時段**: `{risk_cfg.get('skip_hours', [])}`")

        st.subheader("真實盤口模擬 (BBO)")
        st.write(f"- **BBO 穿價成交**: {'✅ 啟用' if exec_cfg.get('use_bbo_simulation') else '❌ 關閉'}")
        st.write(f"- **最大允許價差**: `{exec_cfg.get('max_spread_pts', 5.0)}` pts")
        st.write(f"- **報價有效期**: `{exec_cfg.get('max_quote_age_secs', 15.0)}` 秒")
    else:
        entry_score_th = 70
        sl_pts = 60
        tp_pts = 180
        st.warning("找不到 config/trade_config.yaml")

    st.divider()

    # 僅 PAPER 模式顯示清空當日紀錄按鈕
    if not is_live:
        st.subheader("🗑️ PAPER 紀錄重置")
        if st.button("清空所選日期紀錄", use_container_width=True):
            d_compact = selected_date.strftime("%Y%m%d")
            d_iso = selected_date.strftime("%Y-%m-%d")
            for p in [
                MARKET_DIR / f"TMF_{d_compact}_indicators.csv",
                TRADE_DIR / f"TMF_{d_compact}_trades.json",
                TRADE_DIR / f"TMF_{d_compact}_trades.csv",
            ]:
                p.unlink(missing_ok=True)
            if LOG_FILE.exists():
                lines = [ln for ln in LOG_FILE.read_text(encoding="utf-8", errors="ignore").splitlines(True) if d_iso not in ln]
                LOG_FILE.write_text("".join(lines), encoding="utf-8")
            st.cache_data.clear()
            st.success("✅ 已清空所選日期紀錄")
            st.rerun()
    else:
        st.success("✅ LIVE TRADING 模式")


# 主標題
st.title("📊 Squeeze Futures 3:1 即時交易監控")

# 盤點紀錄提醒（放在最上方，避免忘記看）
def _read_note(path: Path) -> str:
    """盤點檔讀不到時只顯示提示，不讓整頁失敗。"""
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return f"⚠️ 無法讀取 {path.name}：{exc}" if path.exists() else ""


_weekly_reports = sorted(
    p for p in Path("exports/weekly").glob("review_*.md")
    if re.fullmatch(r"review_\d{4}-\d{2}-\d{2}", p.stem)
)
_questions_file = Path("docs/OPEN_QUESTIONS.md")
_questions = _read_note(_questions_file)
_open_count = sum(1 for line in _questions.splitlines() if "| 開放 |" in line or "| 等資料 |" in line)
_latest = _weekly_reports[-1] if _weekly_reports else None
_age = (datetime.now().date() - datetime.strptime(_latest.stem[7:], "%Y-%m-%d").date()).days if _latest else None
_note = f"📋 待查疑點 {_open_count} 條 ｜ " + (f"最新週報 {_latest.stem[7:]}" if _latest else "尚無週報（每週六 05:30 產生）") + "，詳見頁面最下方「盤點紀錄」"
if _age is not None and _age > 7:
    st.warning(_note + f" ⚠️ 週報已 {_age} 天未更新")
else:
    st.info(_note)
if is_live:
    st.error("🔴 LIVE 實盤模式")
else:
    st.info("🧪 PAPER 模擬交易模式（真實 Bid/Ask 穿價模擬）")
session_label = get_taifex_session_label(datetime.now())
st.markdown(
    f"**TAIFEX 交易日**：`{selected_date.strftime('%Y-%m-%d')}` ｜ **目前盤別**：`{session_label}` ｜ **更新時間**：`{datetime.now().strftime('%H:%M:%S')}`"
)

st.divider()

# 載入當日資料
date_compact = selected_date.strftime("%Y%m%d")
date_iso = selected_date.strftime("%Y-%m-%d")
market_df = load_market_data(date_compact)
trades_df = load_trades(date_compact, date_iso)
metrics = calculate_metrics(trades_df, config)
open_pos = detect_open_position(trades_df)

# 第一列：3:1 期望值核心 KPI（5 欄，均附縮寫提示 help）
k1, k2, k3, k4, k5 = st.columns(5)
k1.metric("💰 總淨利 (TWD)", f"{metrics['total_pnl']:+,.0f}", help="已平倉交易扣除手續費與期交稅後的累計淨損益")
wr_delta = f"{metrics['win_rate'] - 33.0:+.1f}% vs 33%目標" if metrics["total_trades"] > 0 else None
k2.metric("🎯 勝率", f"{metrics['win_rate']:.1f}%", delta=wr_delta, help="獲利筆數 ÷ 總平倉筆數；3:1 策略目標勝率為 ≥ 33%")
rr_str = "∞" if metrics["realized_rr"] == float("inf") else f"{metrics['realized_rr']:.2f} : 1"
k3.metric("⚖️ 實質賺賠比", rr_str, help="平均每筆獲利 ÷ 平均每筆虧損（扣成本後的實際 R:R）")
k4.metric("📐 期望值 (R)", f"{metrics['expectancy_r']:+.2f}R", help="每筆平均淨損益 ÷ 單筆停損風險 1R（60點=600元）；>0 代表長期正期望值")
pf_str = "∞" if metrics["profit_factor"] == float("inf") else f"{metrics['profit_factor']:.2f}"
k5.metric("📈 PF / 最大回撤", pf_str, delta=f"MDD {metrics['max_drawdown']:,.0f}" if metrics["max_drawdown"] < 0 else None, delta_color="inverse", help="PF (Profit Factor 獲利因子) = 總獲利 ÷ 總虧損；MDD (Max Drawdown) = 權益自高點最大回落")

st.divider()

# 第二列：左側市場與即時盤口 BBO；右側持倉與權益曲線
col_left, col_right = st.columns(2)

with col_left:
    st.subheader("📊 市場指標與即時盤口 (BBO)")

    if market_df is not None and not market_df.empty:
        latest = market_df.iloc[-1]
        close_px = float(latest.get("close", 0))
        vwap_px = float(latest.get("vwap", close_px))
        score_val = float(latest.get("score", 0))

        m1, m2, m3 = st.columns(3)
        m1.metric("最新價", f"{close_px:,.0f}", help="最新 5m K 棒收盤價")
        m2.metric("當日 VWAP", f"{vwap_px:,.0f}", delta=f"{close_px - vwap_px:+.0f}", help="VWAP (成交量加權平均價)：15:00 夜盤開盤起累計的市場平均成本線")
        m3.metric("MTF Score", f"{score_val:+.1f}", help="MTF (多週期動能分數，-100~+100)：依 5m(40%)/15m(40%)/1h(20%) 動能方向加權計算")

        # 顯示真實 Bid / Ask / Spread（若有紀錄，附縮寫說明）
        bid_val = latest.get("bid")
        ask_val = latest.get("ask")
        spread_val = latest.get("spread")
        ema_1h_val = latest.get("ema_1h")
        max_spread = float(exec_cfg.get("max_spread_pts", 5.0))

        b1, b2, b3, b4 = st.columns(4)
        b1.metric("買一 (Bid)", f"{float(bid_val):,.0f}" if pd.notna(bid_val) else "—", help="目前盤口最高買價；做空進場與多單停損以此成交")
        b2.metric("賣一 (Ask)", f"{float(ask_val):,.0f}" if pd.notna(ask_val) else "—", help="目前盤口最低賣價；做多進場與空單停損以此成交")
        if pd.notna(spread_val):
            sp = float(spread_val)
            b3.metric("盤口價差", f"{sp:.1f} pts", delta="⚠️ 過寬" if sp > max_spread else "正常", delta_color="inverse" if sp > max_spread else "normal", help="Spread = Ask - Bid；超過上限會拒絕進場以避免滑價")
        else:
            b3.metric("盤口價差", "—", help="Spread = Ask - Bid；超過上限會拒絕進場以避免滑價")
        if pd.notna(ema_1h_val):
            e1h = float(ema_1h_val)
            trend_lbl = "偏多" if close_px > e1h else "偏空"
            b4.metric("1h EMA60", f"{e1h:,.0f}", delta=trend_lbl, help="1 小時 60 週期指數均線：大趨勢方向濾網，價格在上方只做多、下方只做空")
        else:
            b4.metric("1h EMA60", "—", help="1 小時 60 週期指數均線：大趨勢方向濾網，價格在上方只做多、下方只做空")

        # Squeeze / Fired 狀態燈號
        sqz_on = bool(latest.get("sqz_on", False))
        fired = bool(latest.get("fired", False))
        mom_state = int(latest.get("mom_state", 0))
        if fired:
            st.success(f"🔥 Squeeze **FIRED**（突破釋放當根）｜動能狀態：`{mom_state}`")
        elif sqz_on:
            st.info(f"⏸️ Squeeze **ON**（壓縮蓄勢中）｜動能狀態：`{mom_state}`")
        else:
            st.write(f"▶️ Squeeze **OFF**（非首根釋放，等待下次壓縮突破）｜動能狀態：`{mom_state}`")

        # 即時進場門檻檢查表（一眼對照目前數值 vs 3:1 多空進場門檻）
        st.markdown("#### 🎯 即時進場門檻檢查表（Entry Gate Checklist）")
        ema_15m_val = latest.get("ema_15m")
        bbo_q = str(latest.get("bbo_quality", "NONE"))
        skip_hours = risk_cfg.get("skip_hours", [])
        bar_ts = market_df.index[-1]
        in_skip_hr = bool(risk_cfg.get("time_filter_enabled", False) and hasattr(bar_ts, "hour") and bar_ts.hour in skip_hours)
        filter_mode = strategy_cfg.get("regime_filter", "mid")
        ema15_buf = 0.002 if filter_mode == "mid" else (0.001 if filter_mode == "strict" else 1.0)

        long_1h_ok = pd.notna(ema_1h_val) and (close_px > float(ema_1h_val))
        short_1h_ok = pd.notna(ema_1h_val) and (close_px < float(ema_1h_val))
        long_15m_ok = True if filter_mode == "loose" else (pd.notna(ema_15m_val) and close_px > float(ema_15m_val) * (1 - ema15_buf))
        short_15m_ok = True if filter_mode == "loose" else (pd.notna(ema_15m_val) and close_px < float(ema_15m_val) * (1 + ema15_buf))
        long_vwap_ok = close_px > vwap_px
        short_vwap_ok = close_px < vwap_px
        long_score_ok = score_val >= entry_score_th
        short_score_ok = score_val <= -entry_score_th
        fired_ok = fired if strategy_cfg.get("fired_only", True) else (not sqz_on)
        long_mom_ok = (mom_state == 3) if strategy_cfg.get("strict_momentum", True) else (mom_state >= 2)
        short_mom_ok = (mom_state == 0) if strategy_cfg.get("strict_momentum", True) else (mom_state <= 1)
        bbo_ok = (bbo_q == "BBO_VALID") and pd.notna(spread_val) and (float(spread_val) <= max_spread)
        time_ok = not in_skip_hr

        gate_rows = [
            ("1h EMA60 趨勢", f"{close_px:,.0f} vs {float(ema_1h_val):,.0f}" if pd.notna(ema_1h_val) else "暖機中", "Close > 1h EMA / < 1h EMA", "✅" if long_1h_ok else "❌", "✅" if short_1h_ok else "❌"),
            ("15m EMA60 過濾", f"{close_px:,.0f} vs {float(ema_15m_val):,.0f}" if pd.notna(ema_15m_val) else "尚未紀錄", f"{filter_mode} (±{ema15_buf*100:.1f}%)", "✅" if long_15m_ok else ("—" if pd.isna(ema_15m_val) else "❌"), "✅" if short_15m_ok else ("—" if pd.isna(ema_15m_val) else "❌")),
            ("夜/日盤 VWAP", f"{close_px:,.0f} vs {vwap_px:,.0f}", "Close > VWAP / < VWAP", "✅" if long_vwap_ok else "❌", "✅" if short_vwap_ok else "❌"),
            ("MTF Score", f"{score_val:+.1f}", f"≥ +{entry_score_th} / ≤ -{entry_score_th}", "✅" if long_score_ok else "❌", "✅" if short_score_ok else "❌"),
            ("Squeeze 突破", f"fired={fired} (sqz_on={sqz_on})", "fired == True", "✅" if fired_ok else "❌", "✅" if fired_ok else "❌"),
            ("動能加速 (mom)", f"{mom_state}", "多 == 3 / 空 == 0", "✅" if long_mom_ok else "❌", "✅" if short_mom_ok else "❌"),
            ("盤口價差 (BBO)", f"{float(spread_val):.1f} pts ({bbo_q})" if pd.notna(spread_val) else bbo_q, f"BBO_VALID 且 ≤ {max_spread:.0f} pts", "✅" if bbo_ok else "❌", "✅" if bbo_ok else "❌"),
            ("交易時段過濾", bar_ts.strftime("%H:%M") if hasattr(bar_ts, "strftime") else str(bar_ts), f"避開 {skip_hours}", "✅" if time_ok else "❌", "✅" if time_ok else "❌"),
        ]
        gate_df = pd.DataFrame(gate_rows, columns=["條件", "目前數值", "門檻", "做多", "做空"])
        long_pass = sum(r[3] == "✅" for r in gate_rows)
        short_pass = sum(r[4] == "✅" for r in gate_rows)
        st.caption(f"目前達標數：**做多 `{long_pass} / {len(gate_rows)}`** ｜ **做空 `{short_pass} / {len(gate_rows)}`**（全部 ✅ 即觸發進場）")
        st.dataframe(gate_df, use_container_width=True, hide_index=True)

        # 可折疊縮寫與名詞說明卡，方便隨時對照不佔版面
        with st.expander("📖 縮寫與指標說明"):
            st.markdown(
                """
- **MTF Score（多週期動能分數）**：結合 5m（40%）、15m（40%）、1h（20%）動能方向與強弱的加權分數（-100 ～ +100），達 `≥ +70` 偏多、`≤ -70` 偏空。
- **VWAP（成交量加權平均價）**：本交易日（15:00 夜盤起算）的市場平均成本線；多單需在上方、空單需在下方。
- **1h / 15m EMA60**：60 週期指數移動平均線，過濾逆勢進場。
- **Squeeze / Fired（擠壓突破）**：盤整壓縮為 `ON`，脫離壓縮的第一根 K 棒為 `fired=True`。
- **mom_state（動能狀態）**：`3` 多頭加速、`2` 多頭轉弱、`1` 空頭轉弱、`0` 空頭加速。
- **BBO / Spread（五檔買賣價差）**：Best Bid / Offer，模擬做多吃 Ask、做空吃 Bid，價差超標則拒單防滑價。
- **SL / TP / 1R**：停損（60 點 = 1R = 600 元）、停利（180 點 = 3R，3:1 盈虧比）。
- **PF / MDD**：Profit Factor（總獲利 ÷ 總虧損）、Max Drawdown（權益最大回撤）。
"""
            )

        # 價格、VWAP 與 1h EMA60 走勢圖
        if len(market_df) > 1:
            traces = [
                {"x": market_df.index.tolist(), "y": market_df["close"].tolist(), "type": "scatter", "name": "Close"},
                {"x": market_df.index.tolist(), "y": market_df.get("vwap", market_df["close"]).tolist(), "type": "scatter", "name": "VWAP", "line": {"dash": "dash"}},
            ]
            if "ema_1h" in market_df.columns and market_df["ema_1h"].notna().any():
                traces.append(
                    {"x": market_df.index.tolist(), "y": market_df["ema_1h"].tolist(), "type": "scatter", "name": "1h EMA60", "line": {"dash": "dot"}}
                )
            st.plotly_chart(
                {"data": traces, "layout": {"title": "價格 / VWAP / 1h EMA60", "xaxis": {"title": "時間"}, "yaxis": {"title": "點數"}}},
                use_container_width=True,
            )

        # MTF Score 走勢圖（門檻線動態讀取 entry_score）
        if "score" in market_df.columns and len(market_df) > 1:
            st.plotly_chart(
                {
                    "data": [{"x": market_df.index.tolist(), "y": market_df["score"].tolist(), "type": "scatter", "name": "MTF Score"}],
                    "layout": {
                        "title": f"MTF Score（門檻 ±{entry_score_th}）",
                        "xaxis": {"title": "時間"},
                        "yaxis": {"title": "Score"},
                        "shapes": [
                            {"type": "line", "x0": market_df.index[0], "y0": entry_score_th, "x1": market_df.index[-1], "y1": entry_score_th, "line": {"color": "green", "dash": "dash"}},
                            {"type": "line", "x0": market_df.index[0], "y0": -entry_score_th, "x1": market_df.index[-1], "y1": -entry_score_th, "line": {"color": "red", "dash": "dash"}},
                        ],
                    },
                },
                use_container_width=True,
            )
    else:
        st.warning("⚠️ 尚無市場數據（請於盤中啟動 `daily_simulation.py`）")

with col_right:
    st.subheader("📌 即時持倉狀態")

    if open_pos is not None:
        is_long = open_pos["direction"] == "LONG"
        entry_px = open_pos["entry_price"]
        sl_px = entry_px - sl_pts if is_long else entry_px + sl_pts
        tp_px = entry_px + tp_pts if is_long else entry_px - tp_pts
        badge = "🟢 做多 (LONG)" if is_long else "🔴 做空 (SHORT)"
        st.warning(f"持有部位：{badge} `{open_pos['lots']}` 口")

        p1, p2, p3 = st.columns(3)
        p1.metric("進場價", f"{entry_px:,.0f}")
        p2.metric("停損價 (SL)", f"{sl_px:,.0f}")
        p3.metric("停利價 (TP)", f"{tp_px:,.0f}")

        if market_df is not None and not market_df.empty:
            ref_px = float(market_df.iloc[-1].get("bid" if is_long else "ask") or market_df.iloc[-1].get("close", entry_px))
            if pd.notna(ref_px):
                unr_pts = (ref_px - entry_px) * (1 if is_long else -1)
                unr_twd = unr_pts * open_pos["lots"] * 10.0
                st.write(f"**未實現損益（依盤口）**：`{unr_pts:+.0f}` pts（`{unr_twd:+,.0f}` TWD）｜進場時間：`{open_pos['entry_time']}`")
    else:
        st.success("✅ 目前空手，等待下一次 `Squeeze Fired + 1h EMA60` 進場訊號")

    st.divider()
    st.subheader("💰 帳戶權益與損益統計")

    e1, e2, e3 = st.columns(3)
    e1.metric("期初資金", f"{metrics['initial_balance']:,.0f}")
    e2.metric("目前權益", f"{metrics['current_equity']:,.0f}", delta=f"{metrics['total_pnl']:+,.0f}" if metrics["total_pnl"] != 0 else None)
    e3.metric("總成交筆數", f"{metrics['total_trades']} 筆")

    if metrics["total_trades"] > 0:
        s1, s2 = st.columns(2)
        s1.write(f"**獲利次數**：`{metrics['winning_trades']}` ｜ **平均獲利**：`+{metrics['avg_win']:,.0f}` TWD")
        s2.write(f"**虧損次數**：`{metrics['losing_trades']}` ｜ **平均虧損**：`-{metrics['avg_loss']:,.0f}` TWD")

        # 權益曲線圖
        st.plotly_chart(
            {
                "data": [
                    {
                        "x": list(range(len(metrics["equity_curve"]))),
                        "y": metrics["equity_curve"],
                        "type": "scatter",
                        "mode": "lines+markers",
                        "name": "Equity",
                    }
                ],
                "layout": {
                    "title": "模擬權益曲線 (Equity Curve)",
                    "xaxis": {"title": "平倉筆數"},
                    "yaxis": {"title": "權益 (TWD)"},
                },
            },
            use_container_width=True,
        )
    else:
        st.info("所選日期尚無已平倉交易")

st.divider()

# 第三列：交易明細表
st.subheader("📝 交易明細")

if not trades_df.empty:
    display_df = trades_df.copy()
    display_df["type_display"] = display_df["type"].apply(
        lambda x: "🟢 BUY" if x == "BUY" else ("🔴 SELL" if x == "SELL" else ("⚪ EXIT" if x == "EXIT" else f"⚪ {x}"))
    )
    display_df["pnl_display"] = display_df["pnl"].apply(lambda x: f"{x:+,.0f}" if x != 0 else "—")

    st.dataframe(
        display_df[["timestamp", "type_display", "price", "lots", "pnl_display", "reason"]],
        use_container_width=True,
        hide_index=True,
        column_config={
            "timestamp": "時間",
            "type_display": "動作",
            "price": st.column_config.NumberColumn("成交價", format="%.0f"),
            "lots": "口數",
            "pnl_display": "已實現 PnL (TWD)",
            "reason": "原因",
        },
    )
else:
    st.info("所選日期尚無交易記錄")

st.divider()
st.subheader("📋 盤點紀錄")
if _latest:
    with st.expander(f"週報 {_latest.stem[7:]}", expanded=True):
        st.markdown(_read_note(_latest))
    for _older in reversed(_weekly_reports[-5:-1]):
        with st.expander(f"週報 {_older.stem[7:]}"):
            st.markdown(_read_note(_older))
else:
    st.info("尚無週報")
with st.expander(f"待查疑點清單（未結 {_open_count} 條）"):
    st.markdown(_questions or "找不到 docs/OPEN_QUESTIONS.md")

st.divider()
st.caption("資料來源：`logs/market_data/TMF_<日期>_indicators.csv` 與 `exports/trades/TMF_<日期>_trades.json`（備援 `logs/automation.log`）")
