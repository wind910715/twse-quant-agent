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
         "hard_stop": 78.0, "sources": [], "rs_year": 96.0, "rs_quarter": 96.0,
         "s2_vol_pass": True},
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


# ---------- §1 除權息折算 ----------
from r_family_engine import (  # noqa: E402
    dividend_factor, new_r_position, r_exit_targets,
    scale_position_for_dividend, scale_signal_for_dividend,
)


def test_dividend_factor_cash_hand_calc():
    # 2454 除息日 2025-07-03 現金股利 25.00021747（事件表實值）；
    # 假設前收 1300：f=(1300-25.00021747)/1300
    f, reason = dividend_factor(1300.0, 25.00021747, 0.0)
    assert reason == "ok"
    assert abs(f - (1300.0 - 25.00021747) / 1300.0) < 1e-12
    # 訊號 1300、停損 1261 折算後
    sig, stop = scale_signal_for_dividend(1300.0, 1261.0, f)
    assert sig == round(1300.0 * f, 2) == 1275.0
    assert stop == round(1261.0 * f, 2)


def test_dividend_factor_cash_plus_stock_same_day():
    # 1229 除權息日 2025-07-24：現金 1.3、股票 0.5（r=0.05）
    f, reason = dividend_factor(100.0, 1.3, 0.5)
    assert reason == "ok"
    assert abs(f - (98.7 / 100.0) * (1 / 1.05)) < 1e-12


def test_dividend_factor_anomalies():
    assert dividend_factor(None, 1.0, 0.0) == (None, "no_prev_close")
    assert dividend_factor(0.0, 1.0, 0.0) == (None, "no_prev_close")
    assert dividend_factor(100.0, 0.0, 0.0) == (1.0, "no_dividend")
    assert dividend_factor(100.0, None, None) == (1.0, "no_dividend")
    # D >= prev_close → f_cash <= 0 越界不折算
    assert dividend_factor(10.0, 10.0, 0.0) == (None, "cash_factor_out_of_range")
    assert dividend_factor(10.0, 12.0, 0.0) == (None, "cash_factor_out_of_range")
    assert dividend_factor(100.0, -1.0, 0.0) == (None, "cash_factor_out_of_range")
    assert dividend_factor(100.0, 0.0, -0.5) == (None, "stock_factor_out_of_range")


def test_scale_position_tp_and_lines():
    pos = new_r_position(100.0, 97.5, "2026-11-13", stock_id="2454",
                         strategy="S2_量增突破")
    pos["hit_tp1"] = True
    pos["highest_close_prev"] = 108.0
    pos["active_hard_floor"] = 101.5
    pos["active_close_trail"] = 102.5
    f, _ = dividend_factor(1300.0, 25.00021747, 0.0)  # ≈0.980769
    changes = scale_position_for_dividend(pos, f)
    assert pos["entry"] == round(100.0 * f, 2) == 98.08
    assert pos["entry_original"] == 100.0
    assert pos["hard_stop"] == round(97.5 * f, 2)
    assert pos["highest_close_prev"] == round(108.0 * f, 2)
    assert pos["active_hard_floor"] == round(101.5 * f, 2)
    assert pos["active_close_trail"] == round(102.5 * f, 2)
    # TP 由 entry 推導：折算後 TP1 = entry*1.06
    tg = r_exit_targets(pos["entry"])
    assert tg["tp1_price"] == round(pos["entry"] * 1.06, 2)
    assert set(changes) == {"entry", "hard_stop", "highest_close_prev",
                            "active_hard_floor", "active_close_trail"}
    # 二次折算不覆寫 entry_original
    scale_position_for_dividend(pos, 0.99)
    assert pos["entry_original"] == 100.0


def test_daemon_dividend_integration(tmp_path, monkeypatch):
    """daemon 整合：假事件表 + 假 quotes，驗訊號/部位折算、只折一次、越界 fail-open。"""
    import gzip
    daemon_dir = os.path.expanduser("~/workspace/auto-detect-picks")
    sys.path.insert(0, daemon_dir)
    import auto_detect_picks as daemon

    table_path = tmp_path / "dividend.csv.gz"
    with gzip.open(table_path, "wt", encoding="utf-8") as fh:
        fh.write("stock_id,date,CashExDividendTradingDate,CashEarningsDistribution,"
                 "StockExDividendTradingDate,StockEarningsDistribution,"
                 "CashStatutorySurplus,StockStatutorySurplus\n")
        fh.write("2454,2025-07-11,2025-07-03,25.0,,0.0,0.0,0.0\n")
        fh.write("9999,2025-07-11,2025-07-03,500.0,,0.0,0.0,0.0\n")  # 越界
    monkeypatch.setattr(daemon, "DIVIDEND_TABLE", table_path)
    monkeypatch.setattr(daemon, "EVENTS_FILE", tmp_path / "events.jsonl")
    daemon._dividend_cache.update({"date": None, "table": {}})

    today = "2025-07-03"
    cfg = {"confirm_date": today, "picks_signals": [
        {"stock_id": "2454", "signal": 1300.0, "stop": 1261.0,
         "strategy": "S2_量增突破", "tier": "G"},
        {"stock_id": "9999", "signal": 100.0, "stop": 97.0,
         "strategy": "S2_量增突破", "tier": "G"},
    ], "positions_ma": {}}
    pos = new_r_position(1300.0, 1261.0, "2025-07-01", stock_id="2454",
                         strategy="S2_量增突破")
    state = {"positions": {"2454": pos}}
    quotes = {"2454": {"prev_close": 1300.0}, "9999": {"prev_close": 100.0}}

    cfg2, events = daemon.apply_dividend_adjustments(cfg, state, quotes, today, False)
    f = (1300.0 - 25.0) / 1300.0
    s2454 = cfg2["picks_signals"][0]
    assert s2454["signal"] == round(1300.0 * f, 2) == 1275.0
    assert s2454["stop"] == round(1261.0 * f, 2)
    assert cfg["picks_signals"][0]["signal"] == 1300.0  # 原 cfg 不動
    assert pos["entry"] == 1275.0 and pos["dividend_applied"] == [today]
    kinds = [e["kind"] for e in events]
    assert kinds.count("dividend_adjust") == 2  # 部位 + 訊號
    assert kinds.count("dividend_skip") == 1    # 9999 越界 fail-open
    assert cfg2["picks_signals"][1]["signal"] == 100.0  # 越界不折

    # 第二輪：部位不重折、事件不重記
    cfg3, events2 = daemon.apply_dividend_adjustments(cfg, state, quotes, today, False)
    assert pos["entry"] == 1275.0
    assert events2 == []
    assert cfg3["picks_signals"][0]["signal"] == 1275.0


# ---------- 2026-12-12 乾跑修復：emit S2 量能閘門 + pool 遞補 ----------

def test_emit_s2_vol_gate_fail_closed():
    base = {"strategy": "S2_量增突破", "entry_price": 80.0,
            "hard_stop": 78.0, "sources": [], "rs_year": 96.0,
            "rs_quarter": 96.0}
    sigs = [
        {**base, "stock_id": "1001", "s2_vol_pass": True},
        {**base, "stock_id": "1002", "s2_vol_pass": False},
        {**base, "stock_id": "1003", "s2_vol_pass": None},
        {**base, "stock_id": "1004"},  # 缺失（舊 pool 檔）fail-closed
        {"stock_id": "1005", "strategy": "S4_強於大盤", "entry_price": 50.0,
         "hard_stop": 48.0, "sources": [], "rs_year": 90.0,
         "rs_quarter": 90.0},  # 非 S2 無旗標不受影響
    ]
    out = emit_r_family_picks(sigs, "2026-11-13", confirm_date="2026-11-16")
    ids = [x["stock_id"] for x in out["signals"]]
    assert ids == ["1001", "1005"], ids


def test_pool_select_primary_signal_fallback():
    pytest = __import__("pytest")
    # pool 依賴 ~/workspace/tsm-srf-sim/labs 的 revenue_backtest；
    # 先補路徑再檢查，CI 無此環境則跳過（不假裝通過）。
    sys.path.insert(0, os.path.expanduser("~/workspace/tsm-srf-sim/labs"))
    pytest.importorskip("revenue_backtest")
    # labs 目錄也有同名舊檔，須以 repo 副本路徑明確載入，避免吃到舊版
    import importlib.util
    _spec = importlib.util.spec_from_file_location(
        "daily_candidate_pool_repo",
        os.path.join(os.path.dirname(__file__), "..",
                     "daily_candidate_pool.py"))
    pool = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(pool)

    def _sl(vols):
        return pd.DataFrame({"Open": [10.0] * len(vols),
                             "High": [10.0] * len(vols),
                             "Low": [10.0] * len(vols),
                             "Close": [10.0] * len(vols), "Volume": vols})

    def _s(strat):
        return {"strategy": strat, "entry_price": 10.0, "hard_stop": 9.0}

    low = _sl([100, 100, 100, 100, 100])       # S2 量能不足
    high = _sl([100, 100, 100, 100, 1000])     # S2 量能足
    # S2 量能不足 -> S4 遞補
    sig, rp, vp = pool.select_primary_signal(
        [_s("S2_量增突破"), _s("S4_強於大盤")], 90.0, 90.0, low)
    assert sig["strategy"].startswith("S4") and rp and vp
    # S0 RS 不過 -> S1（不掛 RS）遞補
    sig, rp, vp = pool.select_primary_signal(
        [_s("S0_VCP收斂"), _s("S1_破底翻")], 50.0, 50.0, low)
    assert sig["strategy"].startswith("S1") and rp and vp
    # S2 量能足 -> 維持 primary
    sig, rp, vp = pool.select_primary_signal(
        [_s("S2_量增突破"), _s("S4_強於大盤")], 90.0, 90.0, high)
    assert sig["strategy"].startswith("S2") and rp and vp
    # 無一全過 -> primary + 實際旗標（下游閘門擋下）
    sig, rp, vp = pool.select_primary_signal(
        [_s("S2_量增突破"), _s("S4_強於大盤")], 50.0, 50.0, low)
    assert sig["strategy"].startswith("S2") and not rp and not vp
