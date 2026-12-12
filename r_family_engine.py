"""
r_family_engine.py — R 家族選股邏輯的單一真相來源 (SSOT)，與 e3a_engine 並列

定位 (2026-11-12，使用者拍板：A3 B3 都用；2026-11-13 00:41 改名：
銀選 S（原 A3）、金選 G（原 B3），跟法人同一套字母；規格
labs/spec_r_family_live_20261112.md)：
  * 銀選 S 主池：五大訊號 S0–S4（去 S3）＋ 年 RS≥80 且季 RS≥80。
    金選 G 為其中更強一層：銀選 S 信號中年 RS≥90 且季 RS≥90 者。
  * 訊號本身仍由 strategy_core.evaluate_candidate() 產生 (S0–S4，SSOT 不動)。
    本模組絕不重寫 S0–S4 的任何條件，只在訊號之上加「tier 分級／進場／出場」這一層。
  * 本模組是 R 進場（原始 trigger 限價單，Phase A 口徑）與 R 出場
    （strategy_core.simulate_exit v2）的唯一 Python 實作。
    auto_detect 後台、Space 選股頁都應讀這裡，不得再各寫一份。
  * e3a_engine 不動，留作歷史對照（E3a／C2 已定案不可執行，不得再用於新訊號）。

凍結來源（數字以回測結果檔為準，本模組不跑回測、不改回測）：
  * R 家族回測：labs/results/rs_nos3_rs90_R0_A1_A2_A3_B1_B2_B3_20261112.json
    （主代理已從逐筆交易親自驗算；R0 控制與存檔逐筆一致 identical=True）：
    A3 n=775、勝率 63.10%、平均 +2.74%、RR 1.888；
    B3 n=516、勝率 63.18%、平均 +2.67%、RR 1.824；
    R3 對照 n=782、勝率 62.66%、平均 +2.70%、RR 1.892；
    R0 對照 n=1,262、勝率 53.17%、RR 2.043。
    期間 2020-01-01～2026-10-30，181 檔宇宙，成本買 0.1425%／賣 0.4425%。
  * 進場：Phase A 口徑（rs_filter_rerun_backtest.py phase_a）：
    開盤 ≤ 訊號×1.028 且開盤＞技術停損；trigger＝round(max(訊號, 開盤×1.003), 2)；
    high≥trigger 且 close≥open×0.998 才算進場。無獨立漲停跳過規則。
  * 出場：strategy_core.simulate_exit v2（TP1 +6% 減 25%／TP2 +14% 減 35%／
    TP3 +25% 減 20%＋硬停損優先＋3 日不漲汰弱＋55 天上限）。
    TP 目標價與鎖定價的比率直接取自 strategy_core.CONFIG，與 simulate_exit 一致。

回測 vs 實盤口徑差異（寫死，不得混用）：
  * 回測是日 K 全知視角：進場的弱收盤濾網（close≥open×0.998）在收盤才知道，
    但限價單是早上掛的。實盤處理：盤中高點碰到 trigger 即視為成交，
    收盤弱濾網未過推「最終未通過」、隔日開盤出掉（r_entry_check 的
    close_below_trigger 即此情況）。弱濾網帶一點點前視，與原始回測同一口徑，
    引用數字時須連同說明。
  * 回測的出場以日 K 收盤判定為主（trail_close／weak_3d／time_exit／day1 停損
    皆收盤觸發），TP 與硬停損以當日高／低觸發。實盤 live：r_exit_check_live()
    供盤中輪詢用（只查高點 TP 與低點停損，Day 1 盤中不停損，與回測一致）；
    r_exit_check_day() 供 13:35 後最終輪詢用（以當日最後一筆價當收盤代理），
    完整重跑 simulate_exit 單根邏輯。不得把 live 觸發筆數拿去對回測數字。
  * 金選 G 與銀選 S 的關係（誠實註記）：訊號層級上，非 S3 且雙 RS≥90 的信號一定
    同時通過銀選 S 與金選 G；但回測 B3 版含 3 筆 S3 交易（勝率 33.33%），
    上線 tier 定義排除 S3，與回測 B3 有 3 筆之差。交易層級上金選 G 並非銀選 S 子集
    （兩版重播槽位競爭不同，金選 G 的 516 筆中僅 395 筆同時在銀選 S 的 775 筆裡）。
    合併投資組合（銀選 S 池、金選 G 優先搶槽位）沒有單獨跑過回測，上線後以實盤
    往前記帳驗證為準。

本模組頂層只用 stdlib（不 import pandas/numpy），純函數可被 auto_detect
（stdlib-only daemon）直接 import；需要 strategy_core 的函數才在函數內 lazy import。
"""

import json
import math

R_VERSION = "R-family v1 (金選G+銀選S)"
R_FROZEN = {
    "strategy": "R-family (銀選S main pool, 金選G strong tier)",
    "entry": "original trigger limit order (Phase A: open gate 1.028, trigger markup 1.003, weak close 0.998)",
    "exit": "simulate_exit v2 (TP1 +6%/-25%, TP2 +14%/-35%, TP3 +25%/-20%, hard stop first, weak 3d, 55d max)",
    "idle_cash": "none (no 0050 leg for new signals)",
    "backtest_A3": {"n": 775, "win_rate_pct": 63.10, "avg_pct": 2.74, "rr": 1.888,
                    "verdict": "adopted (highest win rate with RR>=1.8 and fullest n)"},
    "backtest_B3": {"n": 516, "win_rate_pct": 63.18, "avg_pct": 2.67, "rr": 1.824,
                    "verdict": "adopted as strong tier (only +0.08pp over A3, noise)"},
    "backtest_R3_control": {"n": 782, "win_rate_pct": 62.66, "avg_pct": 2.70, "rr": 1.892},
    "backtest_R0_control": {"n": 1262, "win_rate_pct": 53.17, "avg_pct": 1.86, "rr": 2.043},
}

# ---- 凍結常數 (Phase A 進場 / simulate_exit v2 出場) ----
R_OPEN_UPPER = 1.028        # 開盤 <= 訊號 x 1.028（無獨立漲停規則，此上限已涵蓋）
R_TRIGGER_MARKUP = 1.003   # trigger = max(訊號, 開盤 x 1.003)
R_WEAK_CLOSE = 0.998       # 弱收盤濾網：close >= open x 0.998
TP1_TARGET_PCT = 0.060     # simulate_exit v2 (strategy_core.CONFIG)
TP1_REDUCE_RATIO = 0.25
TP1_LOCK_PCT = 0.015
TP1_TRAIL_DD = 0.055
TP2_TARGET_PCT = 0.140
TP2_REDUCE_RATIO = 0.35
TP2_LOCK_PCT = 0.080
TP2_TRAIL_DD = 0.055
TP3_TARGET_PCT = 0.250
TP3_REDUCE_RATIO = 0.20
TP3_LOCK_PCT = 0.160
TP3_TRAIL_DD = 0.060
MAX_HOLD_DAYS = 55
MAX_CONCURRENT = 5
R_LOT_SHARES = 1000         # 一張
RS_A_THRESHOLD = 80.0
RS_B_THRESHOLD = 90.0
# ---- V5b 凍結濾網（2026-12-12 修復 §2；須與 strategy_core 同步，
# 本模組 stdlib-only 不 import strategy_core，故常數在此複寫一份並註明）----
S2_GAP_LO_MULT = 0.99       # S2 開盤 Gap 下檔 -1%：open < 訊號 x 0.99 不進場
RS_MOUNT_THRESHOLD = 80.0   # 複合 RS 門檻（同 strategy_core.RS_MOUNT_THRESHOLD）
RS_MOUNT = {                # V5b 表 A（同 strategy_core.RS_MOUNT）：S1 不掛，其餘掛
    "S0_VCP收斂": True,
    "S1_破底翻": False,
    "S2_量增突破": True,
    "S3_起漲股": True,
    "S4_強於大盤": True,
}
BUY_COST = 0.001425
SELL_COST = 0.004425


def _r2(x):
    return round(float(x), 2)


# ---------------------------------------------------------------- Tier 分級
def classify_tier(strategy, rs_year, rs_quarter):
    """R 家族 tier 分級（訊號層級）。

    strategy：S0–S4 字串（"S2_量增突破" 等，取前 2 碼判定）。
    rs_year／rs_quarter：訊號日 RS 百分位，None（缺失）視為未通過。
    回傳 (tier, reason)，tier 為 "G"（金選）／"S"（銀選）／None；
    reason 為凍結碼：gold_strong / silver_main / s3_excluded /
    rs_missing / rs_below_80。
    S3 永遠不進池（回測 R1／R3 僅 30% 勝率）；金選 G 須先是銀選 S（雙 RS≥80）
    且雙 RS≥90。"""
    strat = (strategy or "")[:2]
    if strat == "S3":
        return None, "s3_excluded"
    if rs_year is None or rs_quarter is None:
        return None, "rs_missing"
    y, q = float(rs_year), float(rs_quarter)
    if y >= RS_A_THRESHOLD and q >= RS_A_THRESHOLD:
        if y >= RS_B_THRESHOLD and q >= RS_B_THRESHOLD:
            return "G", "gold_strong"
        return "S", "silver_main"
    return None, "rs_below_80"


def rs_composite_values(rs_year, rs_quarter):
    """RS 複合分數純量版（語義同 strategy_core.rs_composite_values）。
    None／NaN 缺失；皆缺取 50.0、缺一取其一、皆有取平均。"""
    def _missing(v):
        return v is None or (isinstance(v, float) and math.isnan(v))

    y_miss, q_miss = _missing(rs_year), _missing(rs_quarter)
    if y_miss and q_miss:
        return 50.0
    if y_miss:
        return float(rs_quarter)
    if q_miss:
        return float(rs_year)
    return (float(rs_year) + float(rs_quarter)) / 2.0


def rs_mount_pass(strategy, rs_year, rs_quarter):
    """V5b RS 掛載閘門（表 A 凍結）：未掛載策略（S1）直接通過；
    掛載策略（S0/S2/S3/S4）須複合 RS >= 80。S3 因此重新可進場。"""
    if not RS_MOUNT.get(strategy, False):
        return True
    return rs_composite_values(rs_year, rs_quarter) >= RS_MOUNT_THRESHOLD


def select_picks(signals, max_concurrent=MAX_CONCURRENT):
    """產檔排序：金選 G → 銀選 S → 無徽章（tier None），各層保持輸入順序，
    取前 max_concurrent 筆（2026-12-12 V5b 修復：進場閘門改 RS 掛載後，
    S1 低 RS／S3 訊號 tier 為 None 仍可進場，排在銀選之後）。

    signals：已通過 RS 掛載閘門的訊號 list（每筆含 tier 欄位，可為 None）。
    回傳 (selected, skipped)，skipped 為被槽位上限擋掉者。
    注意：回測的槽位競爭是依產生順序；上線改金選優先是實務規則，
    合併投資組合未單獨回測（見模組 docstring 誠實註記）。"""
    gold = [s for s in signals if s.get("tier") == "G"]
    silver = [s for s in signals if s.get("tier") == "S"]
    untiered = [s for s in signals if s.get("tier") not in ("G", "S")]
    ordered = gold + silver + untiered
    return ordered[:max_concurrent], ordered[max_concurrent:]


# ---------------------------------------------------------------- R 進場 (Phase A)
def r_entry_check(signal, stop, open_, high, close, strategy=None):
    """R 進場確認（凍結 Phase A 口徑，唯一版本）。

    signal = 訊號價 S（訊號日收盤價），stop = 技術停損價。
    strategy 選填（2026-12-12 V5b 修復 §2.3）：S2 策略另加開盤 Gap 下檔
    檢查，open < S×0.99 不進場（reason=s2_gap_lo，trigger 為 None）；
    上檔 +5% 已被 open≤S×1.028 上限覆蓋且更嚴，不另加。非 S2 不受影響。
    進場窗口僅限次一交易日；當日未觸發訊號作廢。
    回傳 dict {passed, trigger, reason}，reason 為凍結碼：
      pass / no_price / open_le_stop / open_gt_1028 / s2_gap_lo /
      high_below_trigger / close_below_trigger。
    檢查順序即 Phase A 程式順序：開盤關卡（open＞stop 且 open≤S×1.028，
    S2 另須 open≥S×0.99）→ trigger＝round(max(S, Open×1.003), 2)
    → High 碰到 trigger → 弱收盤濾網 Close≥Open×0.998。進場價＝trigger。
    注意：close_below_trigger 在實盤代表「盤中已成交、收盤弱濾網未過」，
    監控端須推「最終未通過」、隔日開盤出掉，不是「沒買到」。"""
    if open_ is None or high is None or close is None:
        return {"passed": False, "trigger": None, "reason": "no_price"}
    if open_ <= stop:
        return {"passed": False, "trigger": None, "reason": "open_le_stop"}
    if open_ > signal * R_OPEN_UPPER:
        return {"passed": False, "trigger": None, "reason": "open_gt_1028"}
    if strategy and str(strategy).startswith("S2") \
            and open_ < signal * S2_GAP_LO_MULT:
        return {"passed": False, "trigger": None, "reason": "s2_gap_lo"}
    trigger = _r2(max(signal, open_ * R_TRIGGER_MARKUP))
    if high < trigger:
        return {"passed": False, "trigger": trigger, "reason": "high_below_trigger"}
    if close < open_ * R_WEAK_CLOSE:
        return {"passed": False, "trigger": trigger, "reason": "close_below_trigger"}
    return {"passed": True, "trigger": trigger, "reason": "pass"}


# ---------------------------------------------------------------- R 出場 (simulate_exit v2)
def r_exit_targets(entry):
    """三階停利目標價（顯示用四捨五入到 2 位；檢查用未四捨五入值，
    與 simulate_exit 一致，差異 < 0.01 元）。

    回傳 {tp1_price, tp2_price, tp3_price, tp1_price_raw, ...,
    tp1_reduce, tp2_reduce, tp3_reduce, tail_remain}。"""
    return {
        "tp1_price": _r2(entry * (1 + TP1_TARGET_PCT)),
        "tp2_price": _r2(entry * (1 + TP2_TARGET_PCT)),
        "tp3_price": _r2(entry * (1 + TP3_TARGET_PCT)),
        "tp1_price_raw": entry * (1 + TP1_TARGET_PCT),
        "tp2_price_raw": entry * (1 + TP2_TARGET_PCT),
        "tp3_price_raw": entry * (1 + TP3_TARGET_PCT),
        "tp1_reduce": TP1_REDUCE_RATIO,
        "tp2_reduce": TP2_REDUCE_RATIO,
        "tp3_reduce": TP3_REDUCE_RATIO,
        "tail_remain": round(1.0 - TP1_REDUCE_RATIO - TP2_REDUCE_RATIO - TP3_REDUCE_RATIO, 4),
    }


def r_exit_lines(entry, hard_stop, hit_tp1, hit_tp2, hit_tp3, highest_close_prev):
    """當前出場線（simulate_exit §4 水位更新規則）。

    highest_close_prev：截至前一根 K 為止的最高收盤（不含盤中高點）。
    回傳 {hard_stop, tp1_price, tp2_price, tp3_price,
    active_hard_floor, active_close_trail, lock_price}，皆四捨五入到 2 位；
    active_close_trail 為 None 時表示尚未碰 TP1、無收盤移動停利。
    鎖定價／移動停利只往有利方向移動（max 累加，與 simulate_exit 一致）。"""
    tg = r_exit_targets(entry)
    floor = hard_stop
    trail = None
    lock = hard_stop
    if hit_tp3:
        floor = max(floor, entry * (1 + TP3_LOCK_PCT))
        trail = max(entry * 1.170, highest_close_prev * (1 - TP3_TRAIL_DD))
        lock = entry * (1 + TP3_LOCK_PCT)
    elif hit_tp2:
        floor = max(floor, entry * (1 + TP2_LOCK_PCT))
        trail = max(entry * 1.085, highest_close_prev * (1 - TP2_TRAIL_DD))
        lock = entry * (1 + TP2_LOCK_PCT)
    elif hit_tp1:
        floor = max(floor, entry * (1 + TP1_LOCK_PCT))
        trail = max(entry * 1.025, highest_close_prev * (1 - TP1_TRAIL_DD))
        lock = entry * (1 + TP1_LOCK_PCT)
    elif highest_close_prev >= entry * 1.045:
        floor = max(floor, entry * 1.010)
    return {
        "hard_stop": _r2(hard_stop),
        "tp1_price": tg["tp1_price"], "tp2_price": tg["tp2_price"],
        "tp3_price": tg["tp3_price"],
        "active_hard_floor": _r2(floor),
        "active_close_trail": _r2(trail) if trail is not None else None,
        "lock_price": _r2(lock),
    }


def new_r_position(entry, hard_stop, entry_date, ma5=None, tier=None,
                   stock_id=None, strategy=None):
    """新建 R 部位狀態（JSON 可序列化，供 auto_detect state 持久化）。

    highest_close_prev 初始＝進場價（simulate_exit 起點）；day_num 由監控端
    以 entry_date 推算（週一至週五計數），不在此函數內算。"""
    return {
        "engine": "R",
        "stock_id": str(stock_id) if stock_id is not None else None,
        "strategy": strategy,
        "tier": tier,
        "entry": _r2(entry),
        "hard_stop": _r2(hard_stop),
        "entry_date": entry_date,
        "day_num": 1,
        "hit_tp1": False, "hit_tp2": False, "hit_tp3": False,
        "rem": 1.0,
        "highest_close_prev": _r2(entry),
        "active_hard_floor": _r2(hard_stop),
        "active_close_trail": None,
        "ma5": _r2(ma5) if ma5 is not None else None,
        "ma5_asof": None,
        "exited": False,
        "exit_reason": None,
        "exit_price": None,
        "exit_date": None,
    }


def _sync_lines(pos):
    """依目前 hit 旗標與最高收盤，重算部位的地板／收盤移動停利（寫回 pos）。"""
    lines = r_exit_lines(pos["entry"], pos["hard_stop"], pos["hit_tp1"],
                         pos["hit_tp2"], pos["hit_tp3"], pos["highest_close_prev"])
    pos["active_hard_floor"] = lines["active_hard_floor"]
    pos["active_close_trail"] = lines["active_close_trail"]
    return lines


def r_exit_check_day(day_num, bar, pos):
    """R 出場逐根檢查（simulate_exit 單根邏輯的完整重現，供 13:35 後最終輪詢用）。

    bar = {open, high, low, close, ma5（可為 None）}，day_num 自進場日起算 1, 2, ...
    ma5 為 None 時以 close 代理（simulate_exit 的 NaN 處理一致）。
    順序與 simulate_exit 完全一致：
      §1 停損／移動停利優先（day1 收盤≤停損→hard_stop_day1；day≥2 開盤≤地板→
          gap_stop（未碰 TP1）／trail_exit（已碰 TP1），否則最低≤地板→
          hard_stop／trail_exit；已碰 TP1 且收盤≤收盤移動停利→trail_close）
      §2 分批停利（高點觸發，成交價＝目標價，須按 TP1→TP2→TP3 順序）
      §3 3 日不漲汰弱（day≥3、未碰 TP1、最高收盤＜進場×1.025、
          收盤＜進場×0.995 且收盤＜MA5→weak_3d）
      §4 更新水位（只用已完成的這根 K；最高收盤只計收盤價）
      持有滿 55 天未出 → time_exit（當日收盤價出）。
    回傳 {"events": [...], "exited": bool}；events 每筆為
      {"kind": "tp1"|"tp2"|"tp3", "price": 目標價, "reduce": 減碼比例}
      或 {"kind": "exit", "reason": ..., "price": ...}。
    pos 會被原地更新（hit 旗標、rem、最高收盤、水位、exited）。"""
    entry = pos["entry"]
    tg = r_exit_targets(entry)
    f_open = float(bar["open"])
    f_high = float(bar["high"])
    f_low = float(bar["low"])
    f_close = float(bar["close"])
    f_ma5 = bar.get("ma5")
    f_ma5 = float(f_ma5) if f_ma5 is not None else f_close
    events = []

    def out(reason, price):
        pos["exited"] = True
        pos["exit_reason"] = reason
        pos["exit_price"] = _r2(price)
        pos["rem"] = 0.0
        events.append({"kind": "exit", "reason": reason, "price": _r2(price)})
        return {"events": events, "exited": True}

    # §1 停損／移動停利先於停利檢查
    if day_num >= 2:
        floor = pos["active_hard_floor"]
        if f_open <= floor:
            return out("trail_exit" if pos["hit_tp1"] else "gap_stop", f_open)
        if f_low <= floor:
            return out("trail_exit" if pos["hit_tp1"] else "hard_stop", floor)
        if pos["hit_tp1"] and pos["active_close_trail"] is not None \
                and f_close <= pos["active_close_trail"]:
            return out("trail_close", f_close)
    else:
        if f_close <= pos["hard_stop"]:
            return out("hard_stop_day1", pos["hard_stop"])

    # §2 分批停利（高點觸發，成交價＝目標價）
    if not pos["hit_tp1"] and f_high >= tg["tp1_price_raw"]:
        pos["hit_tp1"] = True
        pos["rem"] = round(pos["rem"] - TP1_REDUCE_RATIO, 4)
        events.append({"kind": "tp1", "price": tg["tp1_price"],
                       "reduce": TP1_REDUCE_RATIO})
    if pos["hit_tp1"] and not pos["hit_tp2"] and f_high >= tg["tp2_price_raw"]:
        pos["hit_tp2"] = True
        pos["rem"] = round(pos["rem"] - TP2_REDUCE_RATIO, 4)
        events.append({"kind": "tp2", "price": tg["tp2_price"],
                       "reduce": TP2_REDUCE_RATIO})
    if pos["hit_tp2"] and not pos["hit_tp3"] and f_high >= tg["tp3_price_raw"]:
        pos["hit_tp3"] = True
        pos["rem"] = round(pos["rem"] - TP3_REDUCE_RATIO, 4)
        events.append({"kind": "tp3", "price": tg["tp3_price"],
                       "reduce": TP3_REDUCE_RATIO})

    # §3 3 日不漲汰弱
    if (day_num >= 3) and (not pos["hit_tp1"]) and \
            (pos["highest_close_prev"] < entry * 1.025) and \
            (f_close < entry * 0.995) and (f_close < f_ma5):
        return out("weak_3d", f_close)

    # §4 更新水位（只用已完成的這根 K，供下一根使用）
    if f_close > pos["highest_close_prev"]:
        pos["highest_close_prev"] = _r2(f_close)
    _sync_lines(pos)
    pos["day_num"] = day_num
    # 持有上限按 simulate_exit 實作：進場日為第 1 天，last_idx＝entry＋55，
    # 故第 56 天收盤全出（time_exit）。第 56 天的 §1–§4 先跑完才結算。
    if day_num > MAX_HOLD_DAYS:
        return out("time_exit", f_close)
    return {"events": events, "exited": False}


def r_exit_check_live(pos, price, high, low, open_=None, open_checked=False):
    """R 出場盤中檢查（供 5 分鐘輪詢用；只查盤中可判的條件）。

    與 r_exit_check_day 的差異（與 simulate_exit 的日 K 口徑對齊）：
      * Day 1 盤中不停損（回測 day 1 只看收盤），只看 TP 高點。
      * Day ≥2：開盤≤地板→gap_stop／trail_exit（open_ 傳入且尚未檢查過才判，
        open_checked=True 表示今日開盤已檢查過，不重判）；
        最低≤地板→hard_stop／trail_exit（地板價出）；
        收盤移動停利（trail_close）與 weak_3d／time_exit 是收盤條件，
        盤中不判，留給 13:35 後的 r_exit_check_day。
      * TP 高點觸發即記部分出場（成交價＝目標價），並依 §4 更新水位。
    price／high／low 為當日至今的 MIS 值（low 為當日最低，含開盤至今）。
    回傳 {"events": [...], "exited": bool, "open_checked": bool}。"""
    entry = pos["entry"]
    tg = r_exit_targets(entry)
    events = []
    day_num = pos.get("day_num", 1)

    def out(reason, price_):
        pos["exited"] = True
        pos["exit_reason"] = reason
        pos["exit_price"] = _r2(price_)
        pos["rem"] = 0.0
        events.append({"kind": "exit", "reason": reason, "price": _r2(price_)})
        return {"events": events, "exited": True, "open_checked": True}

    if day_num >= 2:
        floor = pos["active_hard_floor"]
        if open_ is not None and not open_checked and open_ <= floor:
            return out("trail_exit" if pos["hit_tp1"] else "gap_stop", open_)
        if low is not None and low <= floor:
            return out("trail_exit" if pos["hit_tp1"] else "hard_stop", floor)
    if high is not None:
        if not pos["hit_tp1"] and high >= tg["tp1_price_raw"]:
            pos["hit_tp1"] = True
            pos["rem"] = round(pos["rem"] - TP1_REDUCE_RATIO, 4)
            events.append({"kind": "tp1", "price": tg["tp1_price"],
                           "reduce": TP1_REDUCE_RATIO})
        if pos["hit_tp1"] and not pos["hit_tp2"] and high >= tg["tp2_price_raw"]:
            pos["hit_tp2"] = True
            pos["rem"] = round(pos["rem"] - TP2_REDUCE_RATIO, 4)
            events.append({"kind": "tp2", "price": tg["tp2_price"],
                           "reduce": TP2_REDUCE_RATIO})
        if pos["hit_tp2"] and not pos["hit_tp3"] and high >= tg["tp3_price_raw"]:
            pos["hit_tp3"] = True
            pos["rem"] = round(pos["rem"] - TP3_REDUCE_RATIO, 4)
            events.append({"kind": "tp3", "price": tg["tp3_price"],
                           "reduce": TP3_REDUCE_RATIO})
        if events:
            _sync_lines(pos)
    return {"events": events, "exited": False,
            "open_checked": open_checked or (open_ is not None)}


def trading_day_num(entry_date, today):
    """進場日起算的第幾天（週一至週五計數，含進場日與今日；國定假日不另處理，
    與 refresh_config.next_trading_day 同一近似）。

    entry_date／today 為 "YYYY-MM-DD" 字串。今日早於進場日回 1。
    用途：C2 legacy 與 R 部位的 day_num 推算（day1 停損規則分界）。"""
    from datetime import date as _date
    e = _date.fromisoformat(entry_date)
    t = _date.fromisoformat(today)
    if t <= e:
        return 1
    n = 1
    d = e
    while d < t:
        d = _date.fromordinal(d.toordinal() + 1)
        if d.weekday() < 5:
            n += 1
    return n


# ---------------------------------------------------------------- 除權息折算（2026-12-12 V5b 修復 §1）
def dividend_factor(prev_close, cash_div, stock_div):
    """除權息折算因子（凍結口徑，同法人前向還原法）。
    cash_div = 每股現金股利 D（元）；stock_div = 股票股利（元，FinMind 口徑），
    比率 r = stock_div/10。法定盈餘公積不納入（呼叫端不得傳入）。
    f_cash = (prev_close - D)/prev_close，D>0 且不在開區間 (0,1) 視為資料異常；
    f_stock = 1/(1+r)，r<0 異常。回傳 (factor, reason)：
    factor 為 None 表示不折算（fail-open，呼叫端記 log）；
    reason: ok / no_dividend / no_prev_close /
    cash_factor_out_of_range / stock_factor_out_of_range。"""
    if prev_close is None or prev_close <= 0:
        return None, "no_prev_close"
    d = float(cash_div) if cash_div is not None else 0.0
    s = float(stock_div) if stock_div is not None else 0.0
    if d == 0 and s == 0:
        return 1.0, "no_dividend"
    if d < 0:
        return None, "cash_factor_out_of_range"
    if d > 0:
        f_cash = (prev_close - d) / prev_close
        if not (0 < f_cash < 1):
            return None, "cash_factor_out_of_range"
    else:
        f_cash = 1.0
    r = s / 10.0
    if r < 0:
        return None, "stock_factor_out_of_range"
    f_stock = 1.0 / (1.0 + r) if r > 0 else 1.0
    return f_cash * f_stock, "ok"


def scale_position_for_dividend(pos, factor):
    """持有部位除權息等比縮放（原地修改 pos，規格 §1.3）。
    縮放 entry（TP 目標價由 entry 推導，縮 entry 即縮 TP）、hard_stop、
    highest_close_prev、active_hard_floor、active_close_trail（None 不動），
    皆 _r2 四捨五入。首次折算保存 entry_original 供記帳對照（不覆寫）。
    回傳 {欄位: (折算前, 折算後)}，只含實際變動欄位。"""
    changes = {}
    if factor is None or factor <= 0:
        return changes
    if "entry_original" not in pos and pos.get("entry") is not None:
        pos["entry_original"] = pos["entry"]
    for field in ("entry", "hard_stop", "highest_close_prev",
                  "active_hard_floor", "active_close_trail"):
        val = pos.get(field)
        if val is None:
            continue
        old = float(val)
        new = _r2(old * factor)
        pos[field] = new
        if new != old:
            changes[field] = (old, new)
    return changes


def scale_signal_for_dividend(signal, stop, factor):
    """待確認訊號除權息等比縮放：回傳 (訊號價, 硬停損) 折算後值（_r2）。"""
    return _r2(signal * factor), _r2(stop * factor)


# ---------------------------------------------------------------- Space / auto_detect 共用的輸出契約
def emit_r_family_picks(signals, signal_date, confirm_date=None,
                        positions_ma=None, generated_at=None):
    """產出 r_family_picks.json：quant 是唯一生產者，Space 只讀此檔、不得重算。

    signals：daily_candidate_pool 的 five_signals（每筆含 stock_id／strategy／
    entry_price／hard_stop／sources／rs_year／rs_quarter，選填 ma5）。
    2026-12-12 V5b 修復 §2.1：進場閘門改 RS 掛載表 A（rs_mount_pass，
    S1 不掛、S0/S2/S3/S4 複合 RS>=80，S3 重新可進場）；classify_tier
    不改、只做金選 G／銀選 S 顯示徽章，tier 為 None 者照樣進場。
    2026-12-12 乾跑修復：S2 另須 s2_vol_pass is True（pool 量能旗標），
    缺失/None/False fail-closed 跳過，對齊回測 S2 量能濾網。
    排序金選→銀選→無徽章取前 5 筆；原值照抄，不得改寫進場價／停損價／RS。
    positions_ma：{stock_id: {"ma5": .., "ma20": .., "asof": "YYYY-MM-DD"}}
      供監控端刷新已開部位的 MA（weak_3d 用 MA5、C2 legacy 用 MA20），
      沒有已開部位時可為 None。
    回傳 dict；無 etf_leg（新訊號不再配 0050 腿）。
    """
    classified = []
    for s in signals:
        tier, reason = classify_tier(s.get("strategy"), s.get("rs_year"),
                                     s.get("rs_quarter"))
        if not rs_mount_pass(s.get("strategy"), s.get("rs_year"),
                             s.get("rs_quarter")):
            continue
        # 2026-12-12 乾跑修復：S2 量能濾網在 emit 層加擋（防呆）。
        # s2_vol_pass 由 pool 產出（bool，非 S2 恆 True）；缺失/None/False
        # 一律 fail-closed 跳過，與回測 apply_s2_vol_filter「量能須滿足
        # 才保留」一致——舊 pool 檔無此旗標的 S2 不得放行。
        if str(s.get("strategy") or "").startswith("S2") \
                and s.get("s2_vol_pass") is not True:
            continue
        classified.append({
            "stock_id": str(s["stock_id"]),
            "strategy": s["strategy"],
            "entry_price": _r2(s["entry_price"]),
            "hard_stop": _r2(s["hard_stop"]),
            "sources": list(s.get("sources", [])),
            "rs_year": s.get("rs_year"),
            "rs_quarter": s.get("rs_quarter"),
            "rs_composite": round(rs_composite_values(
                s.get("rs_year"), s.get("rs_quarter")), 4),
            "gate": "rs_mount_v5b",
            "tier": tier,
            "tier_reason": reason if tier is not None
                           else "rs_mount_pass_no_tier",
            "ma5": _r2(s["ma5"]) if s.get("ma5") is not None else None,
            "signal_date": s.get("signal_date", signal_date),
            "shares": R_LOT_SHARES,
        })
    selected, skipped = select_picks(classified)
    return {
        "version": R_VERSION,
        "strategy": "R-family",
        "entry_rule": "original trigger limit order (Phase A: open gate 1.028, trigger markup 1.003, weak close 0.998)",
        "exit_rule": "simulate_exit v2 (TP1 +6%/-25%, TP2 +14%/-35%, TP3 +25%/-20%, hard stop first, weak 3d, 55d max)",
        "etf_rule": "none (no 0050 leg for new signals)",
        "signal_date": signal_date,
        "confirm_date": confirm_date,
        "generated_at": generated_at,
        "signals": selected,
        "skipped_by_slots": [{"stock_id": s["stock_id"], "tier": s["tier"]}
                             for s in skipped],
        "positions_ma": positions_ma or {},
        "frozen_backtest": R_FROZEN,
        "method_notes": [
            "Signals are strategy_core.evaluate_candidate S0-S4 (SSOT); this module adds only tier/entry/exit layers.",
            "Entry gate (2026-12-12 V5b fix): RS mount table A — S1 exempt, S0/S2/S3/S4 need composite RS (year+quarter)/2 >= 80; S3 can enter again. Tier badge only: 銀選 S = non-S3 with both RS>=80; 金選 G = both RS>=90; tier null signals still enter.",
            "S2 volume gate (2026-12-12 dry-run fix): S2 signals need s2_vol_pass=True from the pool (signal-day volume > 2.5x 5-day mean incl. T); missing/None/False is fail-closed at emit, matching backtest apply_s2_vol_filter.",
            "Weak-close filter (close>=open*0.998) is a slight lookahead, same as the original backtest; live: intraday touch counts as filled, a failed close means exit at next open.",
            "Combined live portfolio (銀選 S pool, 金選 G priority for slots) was NOT backtested as a single portfolio; A3 and B3 were validated as separate replays. Forward logging is the validation.",
            "No 0050 leg. Legacy C2 positions (3147/6112, entered 2026-11-11) are monitored by the daemon, not by this module.",
        ],
    }


def reproduce_signal_via_core(sid, sname, sfx, df_raw, bench_ret_20d, market_ok,
                               bench_series=None):
    """用 strategy_core.evaluate_candidate() 重現單一訊號（驗證用，非實盤路徑）。
    與 e3a_engine.reproduce_signal_via_core 相同，df_raw 為截至訊號日的日 K。"""
    from strategy_core import evaluate_candidate  # lazy：頂層保持 stdlib-only
    return evaluate_candidate(df_raw, sid, sname, sfx, None, bench_ret_20d,
                              market_ok=market_ok, require_chip=False,
                              bench_series=bench_series)


if __name__ == "__main__":
    import sys
    print(json.dumps({"version": R_VERSION, "frozen": R_FROZEN},
                     ensure_ascii=False, indent=1))
    print("classify 3147 (S2, 96.60/96.82) =", classify_tier("S2_量增突破", 96.5968, 96.8173))
    print("classify 6112 (S2, 86.93/92.45) =", classify_tier("S2_量增突破", 86.9319, 92.452))
    print("classify 6757 (S2, 59.45/80.55) =", classify_tier("S2_量增突破", 59.4522, 80.5512))
    print("r_entry_check(351.0, 342.22, open=351.0, high=362.0, close=356.0) =",
          r_entry_check(351.0, 342.22, 351.0, 362.0, 356.0))
    print("r_exit_targets(100.0) =", r_exit_targets(100.0))
