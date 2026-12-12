"""V5b live 修復邊界測試（2026-12-12）：規格 V5B_LIVE_FIX_SPEC §1.4/§2.2/§2.3。
跑法：~/workspace/stock-strategy/venv/bin/python -m pytest tests/test_v5b_fix.py -q
"""
import math
import os
import sys

import pandas as pd

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from strategy_core import (  # noqa: E402
    RS_MOUNT, apply_rs_mount, apply_s2_vol_filter, rs_composite,
    rs_composite_values, rs_mount_pass, s2_gap_ok,
)
from r_family_engine import (  # noqa: E402
    classify_tier, emit_r_family_picks, r_entry_check, select_picks,
)
import r_family_engine as rfam  # noqa: E402
import strategy_core as core  # noqa: E402


# ---------- §2.2 S2 量能邊界 ----------
def _vol_df(vols):
    return pd.DataFrame({"Volume": vols})


def test_s2_vol_exactly_2p5_fails():
    # 前 4 日量 100、T 日量 x：ma5=(400+x)/5；x=2.5*ma5 → x=400 恰好 2.5 倍
    df = _vol_df([100, 100, 100, 100, 400])
    kept, skipped = apply_s2_vol_filter([{"strategy": "S2_量增突破"}], df, 4)
    assert kept == [] and skipped == 1


def test_s2_vol_above_2p5_passes():
    df = _vol_df([100, 100, 100, 100, 401])
    kept, skipped = apply_s2_vol_filter([{"strategy": "S2_量增突破"}], df, 4)
    assert len(kept) == 1 and skipped == 0


def test_s2_vol_below_2p5_fails_and_others_kept():
    df = _vol_df([100, 100, 100, 100, 399])
    sigs = [{"strategy": "S2_量增突破"}, {"strategy": "S0_VCP收斂"},
            {"strategy": "S1_破底翻"}]
    kept, skipped = apply_s2_vol_filter(sigs, df, 4)
    assert [s["strategy"] for s in kept] == ["S0_VCP收斂", "S1_破底翻"]
    assert skipped == 1


def test_s2_vol_insufficient_history():
    df = _vol_df([100, 100, 100, 10000])
    kept, skipped = apply_s2_vol_filter([{"strategy": "S2_量增突破"}], df, 3)
    assert kept == [] and skipped == 1


# ---------- §2.3 S2 Gap 下檔邊界 ----------
def test_s2_gap_exactly_minus1pct_passes():
    # signal=100, open=99.0 恰好 -1%：通過關卡（後續 trigger=100, high 須碰）
    r = r_entry_check(100.0, 95.0, 99.0, 100.5, 100.0, strategy="S2_量增突破")
    assert r["passed"] is True and r["reason"] == "pass", r


def test_s2_gap_below_minus1pct_blocked():
    r = r_entry_check(100.0, 95.0, 98.99, 105.0, 104.0, strategy="S2_量增突破")
    assert r == {"passed": False, "trigger": None, "reason": "s2_gap_lo"}, r


def test_non_s2_gap_not_affected():
    for strat in ("S0_VCP收斂", "S1_破底翻", "S3_起漲股", "S4_強於大盤", None):
        r = r_entry_check(100.0, 95.0, 98.0, 100.5, 100.0, strategy=strat)
        assert r["reason"] != "s2_gap_lo", (strat, r)
        assert r["passed"] is True, (strat, r)


def test_s2_gap_ok_helper_boundaries():
    assert s2_gap_ok("S2_量增突破", 100.0, 99.0) is True
    assert s2_gap_ok("S2_量增突破", 100.0, 98.999) is False
    assert s2_gap_ok("S2_量增突破", 100.0, 105.0) is True
    assert s2_gap_ok("S2_量增突破", 100.0, 105.01) is False
    assert s2_gap_ok("S1_破底翻", 100.0, 90.0) is True


def test_entry_check_old_call_compat():
    # 舊呼叫（無 strategy）行為不變
    r = r_entry_check(351.0, 342.22, 351.0, 362.0, 356.0)
    assert r["passed"] is True and r["trigger"] == 352.05, r


# ---------- §2.1 RS 掛載閘門 ----------
def test_rs_composite_values_missing():
    assert rs_composite_values(None, None) == 50.0
    assert rs_composite_values(float("nan"), None) == 50.0
    assert rs_composite_values(90.0, None) == 90.0
    assert rs_composite_values(None, 70.0) == 70.0
    assert rs_composite_values(95.0, 65.0) == 80.0


def test_rs_mount_gate():
    assert rs_mount_pass("S1_破底翻", 10.0, 10.0) is True       # S1 不掛
    assert rs_mount_pass("S1_破底翻", None, None) is True
    assert rs_mount_pass("S3_起漲股", 85.0, 75.0) is True        # 複合 80 恰好過
    assert rs_mount_pass("S3_起漲股", 85.0, 74.9) is False       # 複合 79.95
    assert rs_mount_pass("S2_量增突破", 95.0, 60.0) is False     # 複合 77.5（舊 pool 任一規則會過）
    assert rs_mount_pass("S0_VCP收斂", None, None) is False      # 皆缺 50 < 80
    assert rs_mount_pass("S4_強於大盤", 88.0, None) is True      # 缺一取其一


def test_rs_mount_table_sync_core_vs_rfam():
    assert core.RS_MOUNT == rfam.RS_MOUNT
    assert core.RS_MOUNT_THRESHOLD == rfam.RS_MOUNT_THRESHOLD


def test_apply_rs_mount_panel():
    idx = pd.to_datetime(["2026-11-13"])
    ry = pd.DataFrame({"2330.TW": [90.0]}, index=idx)
    rq = pd.DataFrame({"2330.TW": [70.0]}, index=idx)  # 複合 80
    sigs = [{"strategy": "S2_量增突破"}, {"strategy": "S1_破底翻"}]
    kept = apply_rs_mount(sigs, ry, rq, idx[0], "2330.TW")
    assert len(kept) == 2
    rq2 = pd.DataFrame({"2330.TW": [69.0]}, index=idx)  # 複合 79.5
    kept2 = apply_rs_mount(sigs, ry, rq2, idx[0], "2330.TW")
    assert [s["strategy"] for s in kept2] == ["S1_破底翻"]
    assert rs_composite(ry, rq, idx[0], "9999.TW") == 50.0


def test_classify_tier_unchanged():
    assert classify_tier("S3_起漲股", 95.0, 95.0) == (None, "s3_excluded")
    assert classify_tier("S2_量增突破", 95.0, 95.0) == ("G", "gold_strong")
    assert classify_tier("S2_量增突破", 85.0, 95.0) == ("S", "silver_main")
    assert classify_tier("S1_破底翻", 10.0, 10.0) == (None, "rs_below_80")


def test_emit_gate_s3_and_s1_enter_tier_null():
    sigs = [
        {"stock_id": "1111", "strategy": "S3_起漲股", "entry_price": 50.0,
         "hard_stop": 48.0, "sources": [], "rs_year": 90.0, "rs_quarter": 80.0},
        {"stock_id": "2222", "strategy": "S1_破底翻", "entry_price": 60.0,
         "hard_stop": 58.0, "sources": [], "rs_year": 10.0, "rs_quarter": 10.0},
        {"stock_id": "3333", "strategy": "S2_量增突破", "entry_price": 70.0,
         "hard_stop": 68.0, "sources": [], "rs_year": 95.0, "rs_quarter": 60.0},
        {"stock_id": "4444", "strategy": "S2_量增突破", "entry_price": 80.0,
         "hard_stop": 78.0, "sources": [], "rs_year": 96.0, "rs_quarter": 96.0},
    ]
    out = emit_r_family_picks(sigs, "2026-11-13", confirm_date="2026-11-16")
    ids = [s["stock_id"] for s in out["signals"]]
    assert ids == ["4444", "1111", "2222"], ids  # G 在前、無徽章在後；3333 複合 77.5 被擋
    by_id = {s["stock_id"]: s for s in out["signals"]}
    assert by_id["1111"]["tier"] is None
    assert by_id["1111"]["tier_reason"] == "rs_mount_pass_no_tier"
    assert by_id["1111"]["rs_composite"] == 85.0
    assert by_id["2222"]["tier"] is None and by_id["2222"]["gate"] == "rs_mount_v5b"
    assert by_id["4444"]["tier"] == "G"


def test_select_picks_three_layers():
    sigs = [{"stock_id": "a", "tier": None}, {"stock_id": "b", "tier": "S"},
            {"stock_id": "c", "tier": "G"}, {"stock_id": "d", "tier": None},
            {"stock_id": "e", "tier": "S"}, {"stock_id": "f", "tier": None}]
    sel, skip = select_picks(sigs, max_concurrent=5)
    assert [s["stock_id"] for s in sel] == ["c", "b", "e", "a", "d"]
    assert [s["stock_id"] for s in skip] == ["f"]
