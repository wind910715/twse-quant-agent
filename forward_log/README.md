# 往前記帳（forward log）— V5b live 修復 §3

- 啟動：修復完成、移植上線後的第一批新訊號開始記。修復期間不記
  （live 仍是 R 家族邏輯，記了也對不上 V5b）。
- 主檔：`forward_YYYY-MM.jsonl`（每月一檔，每列一筆 JSON，
  格式見 `forward_record_template.json`）。
- 紙上軌資料源：daemon `~/workspace/auto-detect-picks/events.jsonl`
  （`picks_entry`／`picks_confirm`／`r_tp`／`r_exit`／`weak_close_exit`／
  `dividend_adjust`／`dividend_skip`）。daemon `record_event` 不動。
- 週報：`forward_weekly_YYYY-Www.md`（模板 `forward_weekly_template.md`），
  每週五收盤後產出。

## 回測參照值（V5b Base，凍結）

| 策略 | n | 勝率 | 平均 |
|---|---|---|---|
| S0_VCP收斂 | 68 | 70.6% | +3.25% |
| S1_破底翻 | 115 | 53.9% | +1.73% |
| S2_量增突破 | 122 | 63.1% | +2.23% |
| S3_起漲股 | 50 | 50.0% | +1.58% |
| S4_強於大盤 | 360 | 59.4% | +2.47% |
| 總體 | 715 | 59.6% | +2.32%（RR 1.87、MDD −7.4%） |

## 判讀門檻（規格 §3，含 2026-11-16 修正）

- 判讀時點：4–8 週且累計已出場 ≥15 筆才判。
- 通過：勝率 49.6%–69.6% 且 RR ≥1.5 且平均滑價 ≤0.3%／筆
  且零未折算除權息假停損。
- 延長觀察：任一低於通過線但高於失敗線，或樣本 <15。
- 失敗（停下檢討、交使用者決定、不自動停用）：勝率 <45% 或 RR <1.2
  或平均滑價 >0.5% 或單筆實際虧損 >模型最大虧損 2 倍
  或結構性事件重複發生。
- 紙上軌與券商軌勝率／RR 差 >5pp 以券商軌為準。
- 手續費與槽位溢出僅記錄、不列通過／失敗條件（使用者定）。
- TP-before-stop 同日交易單獨標註（`tp_before_stop_same_day`），
  對帳不與一般交易混算（規格 §4）。
