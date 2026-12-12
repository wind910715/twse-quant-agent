#!/usr/bin/env python3
"""gen_r_family_picks.py — 從 daily_candidate_pool 產出 r_family_picks.json 上線檔。

R 家族夜間產線（2026-11-12 上線版）：daily pool 的 five_signals
→ r_family_engine.emit_r_family_picks（tier 分級＋金選在前取前 5 筆）
→ twse-quant-agent/r_family_picks.json（refresh_config 與 Space 的唯一輸入）。

用法：
  ~/workspace/stock-strategy/venv/bin/python gen_r_family_picks.py \
      --pool ~/workspace/tsm-srf-sim/labs/results/daily_candidate_pool_20261112.json \
      --signal-date 2026-11-12
  （--confirm-date 未給時取訊號日下一交易日；--out 預設 repo 的 r_family_picks.json）
舊檔先備份為 r_family_picks.<signal-date>.verify.json（驗證檔不丟失）。
寫檔後印出摘要並逐筆核對 pick 的 entry／stop／RS 與 pool 訊號一致；
任一核對失敗即不寫檔、退出碼 1。
positions_ma：無已開部位時為 {}（2026-11-12：3147／6112 已出場，無已開部位）。
"""
import argparse
import json
import os
import sys
from datetime import date, datetime, timedelta, timezone

REPO = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, REPO)

from r_family_engine import emit_r_family_picks  # noqa: E402

TAIPEI = timezone(timedelta(hours=8))


def next_trading_day(d):
    n = d + timedelta(days=1)
    while n.weekday() >= 5:
        n += timedelta(days=1)
    return n


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--pool", default=os.path.expanduser(
        "~/workspace/tsm-srf-sim/labs/results/daily_candidate_pool_20261112.json"))
    ap.add_argument("--signal-date", default="2026-11-12")
    ap.add_argument("--confirm-date", default=None)
    ap.add_argument("--out", default=os.path.join(REPO, "r_family_picks.json"))
    args = ap.parse_args()

    pool = json.load(open(args.pool, encoding="utf-8"))
    assert pool["sday"] == args.signal_date, \
        f"pool sday={pool['sday']} != --signal-date {args.signal_date}，拒絕產檔"
    sigs = pool["five_signals"]
    sig_d = date.fromisoformat(args.signal_date)
    confirm = args.confirm_date or next_trading_day(sig_d).isoformat()
    generated_at = datetime.now(TAIPEI).strftime("%Y-%m-%d %H:%M:%S") + " CST"

    out = emit_r_family_picks(sigs, args.signal_date, confirm_date=confirm,
                              positions_ma={},
                              generated_at=generated_at)
    # 逐筆核對：pick 的 entry／stop／RS 須與 pool 訊號一字不差
    by_id = {str(s["stock_id"]): s for s in sigs}
    for p in out["signals"]:
        s = by_id[p["stock_id"]]
        assert p["entry_price"] == s["entry_price"], (p["stock_id"], "entry")
        assert p["hard_stop"] == s["hard_stop"], (p["stock_id"], "stop")
        assert (p["rs_year"], p["rs_quarter"]) == (s["rs_year"], s["rs_quarter"]), \
            (p["stock_id"], "rs")
    assert out["signal_date"] == args.signal_date
    assert out["confirm_date"] == confirm
    assert "etf_leg" not in out

    if os.path.exists(args.out):
        bak = args.out + f".bak.{args.signal_date.replace('-', '')}-verify"
        with open(args.out, encoding="utf-8") as f:
            old = f.read()
        with open(bak, "w", encoding="utf-8") as f:
            f.write(old)
        print(f"舊檔已備份到 {bak}")
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
        f.write("\n")
    print(f"signal_date={out['signal_date']} confirm_date={out['confirm_date']} "
          f"picks={len(out['signals'])} skipped_by_slots={len(out['skipped_by_slots'])}")
    for p in out["signals"]:
        print(f"  {p['tier']} {p['stock_id']} {p['strategy']} "
              f"entry={p['entry_price']} stop={p['hard_stop']} "
              f"RSy={p['rs_year']} RSq={p['rs_quarter']}")
    for s in out["skipped_by_slots"]:
        print(f"  跳過（槽位滿）：{s['stock_id']} {s['tier']}")
    print(f"寫入 {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
