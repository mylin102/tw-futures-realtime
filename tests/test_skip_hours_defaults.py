"""Guard: skip_hours must default to no skipped hours.

21:00 and 22:00 were removed from config/trade_config.yaml on 2026-12-25.
Scripts must not reintroduce them as a fallback when the key is missing.
"""
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
FILES = [
    "scripts/tools/compare_strategies.py",
    "scripts/archive/daily_simulation_v2.py",
    "scripts/daily_simulation.py",
]


@pytest.mark.parametrize("rel", FILES)
def test_no_hardcoded_21_22_fallback(rel):
    text = (ROOT / rel).read_text(encoding="utf-8")
    assert "skip_hours', [21, 22]" not in text
    assert 'skip_hours", [21, 22]' not in text


def test_trade_config_has_no_skip_hours():
    yaml = pytest.importorskip("yaml")
    cfg = yaml.safe_load((ROOT / "config/trade_config.yaml").read_text(encoding="utf-8"))
    assert cfg["risk_mgmt"]["skip_hours"] == []
