#!/usr/bin/env python3
"""每週盤點彙整（只讀本機檔案，不登入券商、不改任何設定）。

輸出 exports/weekly/review_YYYY-MM-DD.md，供 dashboard 顯示。
"""
from __future__ import annotations

import csv
import json
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from statistics import median

BASE_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE_DIR / "src"))

from squeeze_futures.utils.date_utils import is_holiday_or_weekend  # noqa: E402

START_DAY = date(2026, 12, 29)  # 1 分 K 資料與成交紀錄的起點
STATS_START = "2026-12-31 17:30:00"  # 每秒停損檢查上線（出場行為改變）；之前進場的成交不併入統計
TARGET_TRADES = 50


def _day(text: str) -> date:
    return datetime.strptime(text, "%Y%m%d").date()


def load_round_trips(base_dir: Path) -> tuple[list[dict], int]:
    """配成完整交易（含分批出場）；回傳 (交易, 沒有出場紀錄就被下一次進場取代的筆數)。

    不用日曆日截斷：週五夜盤的成交歸屬下週一的檔案，週六就要看得到。
    """
    trips, entry, orphans = [], None, 0
    for path in sorted((base_dir / "exports" / "trades").glob("TMF_*_trades.json")):
        day = _day(path.name.split("_")[1])
        if day < START_DAY:
            continue
        for row in json.loads(path.read_text(encoding="utf-8")):
            kind = row.get("type")
            if kind in ("BUY", "SELL"):
                orphans += entry is not None
                entry = {**row, "day": day, "points": 0.0, "cash": 0.0}
            elif kind in ("PARTIAL_EXIT", "EXIT") and entry is not None:
                entry["points"] += float(row.get("pnl_pts", 0)) * float(row.get("lots", 1))
                entry["cash"] += float(row.get("pnl_cash", 0))
                if kind == "PARTIAL_EXIT":
                    continue
                minutes = None
                if entry.get("exec_time") and row.get("exec_time"):
                    fmt = "%Y-%m-%d %H:%M:%S"
                    span = datetime.strptime(row["exec_time"], fmt) - datetime.strptime(entry["exec_time"], fmt)
                    minutes = span.total_seconds() / 60
                trips.append({
                    "day": entry["day"], "side": entry["type"], "entry_time": entry.get("exec_time", ""),
                    "points": entry["points"], "cash": entry["cash"],
                    "minutes": minutes, "reason": row.get("reason", ""),
                })
                entry = None
    return trips, orphans


def in_week(trip: dict, today: date) -> bool:
    """依實際進場日期歸週，避免同一筆出現在兩份週報。"""
    text = trip["entry_time"][:10]
    when = date.fromisoformat(text) if text else trip["day"]
    return when > today - timedelta(days=7)


def data_gaps(base_dir: Path, today: date) -> list[str]:
    """START_DAY 至今天之前，每個交易日、每個合約都應有完整的紀錄與實際檔案。"""
    folder = base_dir / "data" / "clean" / "TMF_1m"
    log = folder / "quality.csv"
    seen: set[date] = set()
    problems: list[str] = []
    if log.exists():
        with log.open(encoding="utf-8", errors="replace", newline="") as handle:
            for number, row in enumerate(csv.DictReader(handle), start=2):
                try:
                    text, contract = row["trading_day"], row["contract"]
                    day, complete = _day(text), row["complete"] == "True"
                except (KeyError, TypeError, ValueError):
                    problems.append(f"quality.csv 第 {number} 行無法解析")
                    continue
                if day < START_DAY or day >= today:
                    continue
                seen.add(day)
                if not (folder / f"{text}_{contract}.csv").exists():
                    problems.append(f"{day} {contract} 資料檔不存在")
                elif not complete:
                    problems.append(f"{day} {contract} 不完整")
    day = START_DAY
    while day < today:
        if not is_holiday_or_weekend(day) and day not in seen:
            problems.append(f"{day} 缺檔")
        day += timedelta(days=1)
    return sorted(problems)


def _summary(trips: list[dict]) -> str:
    if not trips:
        return "沒有成交"
    wins = sum(t["cash"] > 0 for t in trips)
    held = [t["minutes"] for t in trips if t["minutes"] is not None]
    middle = f"，持倉中位數 {median(held):.0f} 分" if held else ""
    return (f"{len(trips)} 筆，{wins} 勝 {len(trips) - wins} 敗，"
            f"{sum(t['points'] for t in trips):+.0f} 點，{sum(t['cash'] for t in trips):+,.0f} 元{middle}")


def build_report(base_dir: Path, today: date) -> str:
    all_trips, orphans = load_round_trips(base_dir)
    trips = [t for t in all_trips if t["entry_time"] >= STATS_START]
    older = [t for t in all_trips if t["entry_time"] < STATS_START]
    week = [t for t in trips if in_week(t, today)]
    gaps = data_gaps(base_dir, today)
    lines = [
        f"# 週報 {today}",
        "",
        f"- 本週：{_summary(week)}",
        f"- 累計（{STATS_START[:16]} 起）：{_summary(trips)}",
        f"- 修正前（不併入）：{_summary(older)}",
        f"- 樣本進度：{len(trips)} / {TARGET_TRADES} 筆（未滿前不改策略參數）",
        f"- 1 分 K 資料：{'、'.join(gaps) if gaps else '全部完整'}",
        *([f"- ⚠️ {orphans} 筆進場沒有對應的出場紀錄"] if orphans else []),
        "",
        "## 本週成交",
        "",
    ]
    if week:
        lines += ["| 交易日 | 方向 | 進場時間 | 點數 | 淨損益 | 持倉(分) | 出場原因 |", "|---|---|---|---|---|---|---|"]
        for t in week:
            held = "" if t["minutes"] is None else f"{t['minutes']:.0f}"
            lines.append(f"| {t['day']} | {t['side']} | {t['entry_time']} | {t['points']:+.0f} | "
                         f"{t['cash']:+,.0f} | {held} | {t['reason']} |")
    else:
        lines.append("無")
    return "\n".join(lines) + "\n"


def main() -> None:
    today = date.today()
    out_dir = BASE_DIR / "exports" / "weekly"
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"review_{today}.md"
    path.write_text(build_report(BASE_DIR, today), encoding="utf-8")
    print(f"weekly review written: {path}")


if __name__ == "__main__":
    main()
