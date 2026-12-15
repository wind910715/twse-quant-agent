"""
strategy_core.py — S0~S5 策略的單一真相來源 (SSOT) v2

設計原則 (2026-10-23 統一回測修正版):
1. screener.py (實盤選股) 與 backtest.py (回測) 必須呼叫同一個 evaluate_candidate()，
   不允許兩邊各寫一份策略邏輯。差異只能來自「輸入資料不同」，且必須被明確標示
   (例如回測無歷史法人資料 -> require_chip=False 且每筆交易標記 chip_unverified)。
2. 停損不做假: 不再把結構停損夾進 -1.8%~-2.6%。停損距離是多少就用多少算部位；
   若 1 股就超過資金上限或風險預算，回傳 shares=0 並附 reason，不再強制買進。
3. 法人濾網不再「無資料自動通過」: has_data=False 時 require_chip=True 直接不給訊號。
4. 大盤濾網進實盤: screener 與 backtest 共用 market_regime_ok()。
5. 出場計畫欄位明確化: TP3 有獨立的 tp3_reduce_shares / tp3_reduce_pct 與 tail_shares，
   monitor.py 不再用「賣剩餘 50%」這種推測寫法。
6. 2026-10-31 使用者定：權益改 10 萬、進出場改零股（單位：股）。舊制（張、300 萬）
   的持倉／觀察紀錄由 migrate_position_record() 一次性轉換：HOLDING 張數 ×1000 轉股數，
   WATCHING 以新制重算（舊張數是 300 萬 sizing，不可直接 ×1000）。
"""
import datetime

import numpy as np
import pandas as pd

CONFIG = {
    # 2026-10-31 使用者定：假設權益改 10 萬（原 300 萬），進出場改零股
    "ACCOUNT_EQUITY": 100_000,
    "RISK_PER_TRADE": 0.012,        # 單筆最大容許虧損 1.2%
    "MAX_POS_RATIO": 0.35,          # 單筆最大持倉上限 35%
    "MAX_CONCURRENT_POSITIONS": 5,  # 組合同時持倉上限 (回測與實盤共用)
    "MIN_MV20_LOTS": 1000,
    "MIN_PRICE": 25.0,
    "REQUIRE_CHIP_DATA": True,      # 實盤: 無法人資料就不給訊號 (上櫃需另接 TPEx 法人資料源)
    # 交易成本 (逐筆分批賣出都計): 買入手續費 0.1425%; 賣出 = 手續費 0.1425% + 證交稅 0.3%
    "BUY_COST_RATE": 0.001425,
    "SELL_COST_RATE": 0.004425,
    "ROUNDTRIP_FRICTION_EST": 0.005,  # 僅用於部位 sizing 的每股風險預估
    # 三階停利 (SSOT, screener/backtest/monitor 共用)
    "TP1_TARGET_PCT": 0.060, "TP1_REDUCE_RATIO": 0.25, "TP1_LOCK_PCT": 0.015, "TP1_TRAIL_DD": 0.055,
    "TP2_TARGET_PCT": 0.140, "TP2_REDUCE_RATIO": 0.35, "TP2_LOCK_PCT": 0.080, "TP2_TRAIL_DD": 0.055,
    "TP3_TARGET_PCT": 0.250, "TP3_REDUCE_RATIO": 0.20, "TP3_LOCK_PCT": 0.160, "TP3_TRAIL_DD": 0.060,
    "MAX_HOLD_DAYS": 55,
}

# v3.3 決策 (使用者指示): 不適用策略直接刪除, 只留通過標準者 (小賠大賺/小賠小賺, 期望值為正)。
# v3.4 (2026-10-24, 使用者拍板): 併入 BRK20_突破量增 (breakout_lab 組合級驗證過關:
#   BRK_ONLY 375 筆 RR 2.14, MERGED RR 2.10 > S_ONLY 1.95, 累計 +398.6% vs +41.1%, MDD -7.36%)。
#   已刪除: S1 口袋支點拉回、S2 主升段3浪、S5 強勢回檔反彈 (理由見 CHANGES_V32.md / CHANGES_V33.md)。
# v3.5 (2026-10-24, 使用者拍板): S0 收斂門檻放寬為 amp_4d ≤0.060 (S0-V1, 預註冊優化實驗過關:
#   長視窗 62 筆、勝率 50.0%、平均 +2.10%、RR 2.51); S4 威力跳空剃除 (三種放寬變體全數平均轉負)。
# v3.6 (2026-10-25, 使用者拍板): 策略重新命名為 S0–S2（邏輯、門檻、優先序全不動）：
#   S0 VCP收斂（留任）、S3 破底翻2B → S1、BRK20 突破量增 → S2。
#   現行: S0 VCP收斂 / S1 破底翻 / S2 量增突破。
#   另定：盤中觸及觸發價即買進（monitor 原有行為，不加尾盤確認）；觸發當下 monitor
#   立即發 TG 通知（含完整進出場劇本），不批次、不延遲。
# v3.7 (2026-10-30, 使用者拍板): 併入 XQ 夜班通過者 S3 起漲股（原 C21 烏龜買進）、S4 強於大盤（原 C02 領先大盤創新高）
#   （主系統引擎重測過關：S3 RR 2.9554、S4 RR 2.028、combined 優於 baseline；S02 RR 1.7121 未過剃除不併入）。
#   優先序：S0 > S1 > S2 > S3 > S4（既有優先，與重測口徑一致）；新策略停損皆採 S2 式（重測假設凍結）。
STRATEGY_NAMES = [
    "S0_VCP收斂", "S1_破底翻", "S2_量增突破", "S3_起漲股", "S4_強於大盤",
]

# ---------------------------------------------------------------- V5b 凍結濾網（共用實作）
# 2026-12-12 V5b live 修復 §2：RS 掛載表 A＋S2 量能＋S2 開盤 Gap，
# 自 variant/v5b-s2-vol-open 的 backtest.py 原樣搬入共用路徑，
# backtest／screener／pool／live 進池一律呼叫同一份，不得各自複寫。
# 凍結值：複合 RS＝(年+季)/2（缺一取其一、皆缺取 50），門檻 >=80；
# S1 不掛，其餘 S0/S2/S3/S4 掛。S2 量能嚴格大於含 T 日 5 日均量 2.5 倍。
RS_MOUNT_THRESHOLD = 80.0
S2_VOL_MULT = 2.0  # V5-Vol20 變體（2026-12-15 註冊凍結）：2.5→2.0，單一變因
S2_OPEN_GAP_LO = -0.01
S2_OPEN_GAP_HI = 0.05

RS_MOUNT = {
    "S0_VCP收斂": True,
    "S1_破底翻": False,
    "S2_量增突破": True,
    "S3_起漲股": True,
    "S4_強於大盤": True,
}


def compute_rs_panels(close_m: pd.DataFrame):
    """年+季 RS 百分位面板（R 家族口徑，與 variant backtest 逐字相同）。
    rs_year：O'Neil 加權四季報酬 (0.4*ret63 + 0.2*ret126 + 0.2*ret189 + 0.2*ret252)
             的全宇宙截面百分位 ×99（1-99）；rs_quarter：63 日報酬的截面百分位 ×99。
    ret{q} = close / close.shift(q) - 1，只用當日以前的收盤價；排名為當日截面排名，
    不含未來資料，無前視。回傳 (rs_year, rs_quarter)，皆與 close_m 同 index/columns。
    """
    rets = {}
    for q in (63, 126, 189, 252):
        rets[q] = close_m / close_m.shift(q) - 1
    rs_weighted = 0.4 * rets[63] + 0.2 * rets[126] + 0.2 * rets[189] + 0.2 * rets[252]
    rs_year = rs_weighted.rank(axis=1, pct=True) * 99
    rs_quarter = rets[63].rank(axis=1, pct=True) * 99
    return rs_year, rs_quarter


def rs_composite(rs_year, rs_quarter, signal_date, symbol) -> float:
    """單檔單日 RS 複合分數（面板版，只用訊號日當下已知的資料）。
    年+季皆有取平均；缺一取其一；皆缺取 50.0（中性，掛載時 50.0 < 80 會被擋下）。
    面板為空或日期/代號不在索引內視為缺失；NaN 視為缺失。"""
    def _get(panel):
        if panel is None or panel.empty:
            return None
        if signal_date not in panel.index or symbol not in panel.columns:
            return None
        v = float(panel.at[signal_date, symbol])
        return None if pd.isna(v) else v

    y, q = _get(rs_year), _get(rs_quarter)
    if y is None and q is None:
        return 50.0
    if y is None:
        return q
    if q is None:
        return y
    return (y + q) / 2.0


def rs_composite_values(rs_year, rs_quarter) -> float:
    """RS 複合分數純量版（live 進池用；語義與面板版 rs_composite 相同）。
    參數為 float 或 None；None／NaN 視為缺失；皆缺取 50.0、缺一取其一、皆有取平均。"""
    import math

    def _valid(v):
        return v is not None and not (isinstance(v, float) and math.isnan(v))

    has_y, has_q = _valid(rs_year), _valid(rs_quarter)
    if not has_y and not has_q:
        return 50.0
    if has_y and not has_q:
        return float(rs_year)
    if has_q and not has_y:
        return float(rs_quarter)
    return (float(rs_year) + float(rs_quarter)) / 2.0


def rs_mount_pass(strategy, rs_year, rs_quarter) -> bool:
    """RS 掛載閘門（純量版，V5b 表 A 凍結）。
    未掛載策略（S1 與未知策略）直接通過；掛載策略須複合 RS >= 80。"""
    if not RS_MOUNT.get(strategy, False):
        return True
    return rs_composite_values(rs_year, rs_quarter) >= RS_MOUNT_THRESHOLD


def apply_rs_mount(sigs, rs_year, rs_quarter, signal_date, symbol):
    """分策略 RS 掛載（面板版，凍結規則）。
    RS_MOUNT 表中標 True 的策略，其訊號須複合 RS >= RS_MOUNT_THRESHOLD 才保留；
    未掛載策略原樣保留。回傳過濾後的新 list（不改動輸入 list 本身）。"""
    kept = []
    for s in sigs:
        if not RS_MOUNT.get(s.get("strategy"), False):
            kept.append(s)
            continue
        if rs_composite(rs_year, rs_quarter, signal_date, symbol) >= RS_MOUNT_THRESHOLD:
            kept.append(s)
    return kept


def apply_s2_vol_filter(sigs, df_raw, i):
    """V5b 條件 A：S2_量增突破 訊號日 T 量能須嚴格大於含 T 日 5 日均量的 2.5 倍。
    僅處理 S2_量增突破，其他策略原樣保留；交易日不足 5 日（i < 4）視為不滿足。
    回傳 (kept, s2_vol_skipped)。"""
    kept = []
    s2_vol_skipped = 0
    for s in sigs:
        if s.get("strategy") != "S2_量增突破":
            kept.append(s)
            continue
        if i < 4:
            s2_vol_skipped += 1
            continue
        vol_t = float(df_raw["Volume"].iloc[i])
        ma5 = float(df_raw["Volume"].iloc[i - 4:i + 1].mean())
        if vol_t > S2_VOL_MULT * ma5:
            kept.append(s)
        else:
            s2_vol_skipped += 1
    return kept, s2_vol_skipped


def s2_gap_ok(strategy, signal_close, open_price) -> bool:
    """S2 開盤 Gap 檢查（V5b 凍結）：非 S2 直接通過；
    S2 須 gap = open/signal - 1 落在 [S2_OPEN_GAP_LO, S2_OPEN_GAP_HI]（含邊界）。"""
    if strategy != "S2_量增突破":
        return True
    if not signal_close:
        return False
    # 乘法形式（與 live r_entry_check 的 open < signal*0.99 一致）：
    # 除法形式在恰好 -1% 邊界會因浮點誤差誤擋（99/100-1 = -0.010000000000000009）。
    return (signal_close * (1.0 + S2_OPEN_GAP_LO) <= open_price
            <= signal_close * (1.0 + S2_OPEN_GAP_HI))


# ---------------------------------------------------------------- indicators
def calc_rsi(series: pd.Series, period: int = 14) -> pd.Series:
    delta = series.diff()
    gain = delta.where(delta > 0, 0.0).ewm(alpha=1 / period, adjust=False).mean()
    loss = (-delta.where(delta < 0, 0.0)).ewm(alpha=1 / period, adjust=False).mean()
    rs = gain / loss.replace(0, np.nan)
    return 100 - (100 / (1 + rs))


def calc_up_down_vol_ratio(df_10: pd.DataFrame) -> float:
    up_days = df_10[df_10["Close"] >= df_10["Open"]]["vol_lots"]
    down_days = df_10[df_10["Close"] < df_10["Open"]]["vol_lots"]
    up_avg = float(up_days.mean()) if not up_days.empty else 1.0
    down_avg = float(down_days.mean()) if not down_days.empty else max(up_avg * 0.5, 1.0)
    return round(up_avg / max(down_avg, 1.0), 2)


def prepare_indicators(df: pd.DataFrame) -> pd.DataFrame:
    """在 df (OHLCV) 上補齊所有策略共用指標。screener/backtest 共用，不可各自計算。"""
    df = df.copy()
    df["vol_lots"] = df["Volume"] / 1000.0
    for p in [5, 10, 20, 60]:
        df[f"MA{p}"] = df["Close"].rolling(p).mean()
    df["MV5"] = df["vol_lots"].rolling(5).mean()
    df["MV20"] = df["vol_lots"].rolling(20).mean()
    df["RSI14"] = calc_rsi(df["Close"], 14)
    std20 = df["Close"].rolling(20).std()
    df["BB_UP"] = df["MA20"] + 2.0 * std20
    df["BB_LOW"] = df["MA20"] - 2.0 * std20
    df["BB_WIDTH"] = (df["BB_UP"] - df["BB_LOW"]) / df["MA20"]
    ema12 = df["Close"].ewm(span=12, adjust=False).mean()
    ema26 = df["Close"].ewm(span=26, adjust=False).mean()
    df["DIF"] = ema12 - ema26
    df["MACD"] = df["DIF"].ewm(span=9, adjust=False).mean()
    df["MACD_HIST"] = df["DIF"] - df["MACD"]
    return df


def calc_volume_poc_and_max_bar(df_60: pd.DataFrame) -> dict:
    typical_price = (df_60["High"] + df_60["Low"] + df_60["Close"]) / 3.0
    vols = df_60["vol_lots"].values
    p_min, p_max = typical_price.min(), typical_price.max()
    if p_max <= p_min:
        poc_price = float(df_60["Close"].iloc[-1])
    else:
        bins = np.linspace(p_min, p_max, 16)
        inds = np.clip(np.digitize(typical_price.values, bins) - 1, 0, 14)
        bin_vols = np.bincount(inds, weights=vols, minlength=15)
        best_bin = int(np.argmax(bin_vols))
        poc_price = round(float((bins[best_bin] + bins[best_bin + 1]) / 2.0), 2)
    df_20 = df_60.iloc[-20:]
    max_bar = df_20.loc[df_20["vol_lots"].idxmax()]
    return {
        "poc_price": poc_price,
        "max_vol_high": round(float(max_bar["High"]), 2),
        "max_vol_low": round(float(max_bar["Low"]), 2),
    }


def calc_cdp_levels(high: float, low: float, close: float) -> dict:
    cdp = (high + low + 2.0 * close) / 4.0
    rng = high - low
    return {
        "cdp": round(cdp, 2), "ah": round(cdp + rng, 2), "nh": round(2 * cdp - low, 2),
        "nl": round(2 * cdp - high, 2), "al": round(cdp - rng, 2),
    }


# ---------------------------------------------------------------- gates
def chip_is_positive(chip_info: dict | None) -> bool:
    """
    法人濾網 v2: 必須真的有資料，且三大法人合計買超 > 0，且外資或投信至少一方買超。
    v1 的 bug: 無資料預設 0 也能通過 (total >= 0)，上櫃股永遠自動通過。
    """
    if not chip_info or not chip_info.get("has_data", False):
        return False
    foreign = chip_info.get("foreign_net", 0)
    invest_trust = chip_info.get("it_net", 0)
    total = chip_info.get("total_inst", foreign + invest_trust)
    return bool(total > 0 and (foreign > 0 or invest_trust > 0))


def market_regime_ok(bench_close: float, bench_ma20: float, stock_ret_20d: float) -> bool:
    """
    大盤濾網 (screener 與 backtest 共用同一函數):
    0050 跌破月線 1.2% 以上且個股 20 日漲幅 < 3% 時，不發新訊號。
    """
    if bench_ma20 is None or pd.isna(bench_ma20) or bench_ma20 <= 0:
        return True  # 無大盤資料時不擋，但呼叫端應記錄
    return not ((bench_close < bench_ma20 * 0.988) and (stock_ret_20d < 0.03))


# ---------------------------------------------------------------- sizing / exit plan
def calc_position_size(entry: float, stop: float) -> dict:
    """
    v2 修正:
    - 不再把停損夾進固定區間: adjusted_stop 永遠等於結構停損 stop。
    - 零股制 (2026-10-31 起): 股數直接以股為單位取整；若 1 股就超過資金上限 (35%)
      或風險預算 (1.2%)，回傳 shares=0 + reason="min_share_exceeds_limits"，呼叫端應跳過該訊號。
    """
    base = {"shares": 0, "stop_pct": 0.0, "max_loss_twd": 0, "capital_used": 0,
            "capital_pct": 0.0, "adjusted_stop": stop, "reason": ""}
    if entry <= 0 or stop <= 0 or entry <= stop:
        base["reason"] = "invalid_stop"
        return base
    risk_per_share = (entry - stop) + entry * CONFIG["ROUNDTRIP_FRICTION_EST"]
    max_risk_twd = CONFIG["ACCOUNT_EQUITY"] * CONFIG["RISK_PER_TRADE"]
    raw_shares = max_risk_twd / risk_per_share
    max_cap_shares = (CONFIG["ACCOUNT_EQUITY"] * CONFIG["MAX_POS_RATIO"]) / entry
    shares = int(min(raw_shares, max_cap_shares))
    if shares < 1:
        one_share_capital_pct = round(1 * entry / CONFIG["ACCOUNT_EQUITY"] * 100, 1)
        one_share_loss = int(1 * risk_per_share)
        base.update({
            "reason": "min_share_exceeds_limits",
            "one_share_capital_pct": one_share_capital_pct,
            "one_share_max_loss_twd": one_share_loss,
            "stop_pct": round(((stop - entry) / entry) * 100, 2),
        })
        return base
    base.update({
        "shares": shares,
        "adjusted_stop": stop,
        "stop_pct": round(((stop - entry) / entry) * 100, 2),
        "max_loss_twd": int(shares * risk_per_share),
        "capital_used": int(shares * entry),
        "capital_pct": round((shares * entry / CONFIG["ACCOUNT_EQUITY"]) * 100, 1),
        "reason": "ok",
    })
    return base


def calc_exit_plan(entry: float, hard_stop: float, total_shares: int) -> dict:
    """三階停利計畫 (SSOT)。TP3 減碼股數獨立欄位，不再與尾倉混在一起。"""
    tp1_price = round(entry * (1 + CONFIG["TP1_TARGET_PCT"]), 2)
    tp2_price = round(entry * (1 + CONFIG["TP2_TARGET_PCT"]), 2)
    tp3_price = round(entry * (1 + CONFIG["TP3_TARGET_PCT"]), 2)
    if total_shares >= 4:
        tp1_shares = max(1, int(round(total_shares * CONFIG["TP1_REDUCE_RATIO"])))
        tp2_shares = max(1, int(round(total_shares * CONFIG["TP2_REDUCE_RATIO"])))
        tp3_shares = max(1, int(round(total_shares * CONFIG["TP3_REDUCE_RATIO"])))
        tail_shares = max(0, total_shares - tp1_shares - tp2_shares - tp3_shares)
    elif total_shares == 3:
        tp1_shares, tp2_shares, tp3_shares, tail_shares = 1, 1, 1, 0
    elif total_shares == 2:
        tp1_shares, tp2_shares, tp3_shares, tail_shares = 1, 1, 0, 0
    else:
        tp1_shares, tp2_shares, tp3_shares, tail_shares = 1, 0, 0, 0

    def pct(n):
        return int(round(n / max(total_shares, 1) * 100))

    return {
        "entry_low": round(entry, 2),
        "entry_high": round(entry * 1.028, 2),
        "be_trigger_price": tp1_price,
        "be_lock_price": round(entry * (1 + CONFIG["TP1_LOCK_PCT"]), 2),
        "tp1_price": tp1_price, "tp1_reduce_pct": pct(tp1_shares), "tp1_reduce_shares": tp1_shares,
        "tp1_trail_drawdown": CONFIG["TP1_TRAIL_DD"],
        "tp2_price": tp2_price, "tp2_reduce_pct": pct(tp2_shares), "tp2_reduce_shares": tp2_shares,
        "tp2_trail_drawdown": CONFIG["TP2_TRAIL_DD"],
        "tp3_price": tp3_price, "tp3_reduce_pct": pct(tp3_shares), "tp3_reduce_shares": tp3_shares,
        "tp3_remain_pct": pct(tp3_shares + tail_shares), "tp3_remain_shares": tp3_shares + tail_shares,
        "tail_shares": tail_shares, "tail_pct": pct(tail_shares),
        "tp3_trail_drawdown": CONFIG["TP3_TRAIL_DD"],
        "dynamic_trailing_stop": hard_stop,
    }


# ---------------------------------------------------------------- 台北時間與舊制遷移
def _taipei_tz():
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo("Asia/Taipei")
    except Exception:
        return datetime.timezone(datetime.timedelta(hours=8))


def taipei_today() -> str:
    """台北今日日期 (YYYY-MM-DD)。Actions runner 為 UTC，必須顯式轉台北時間。"""
    return datetime.datetime.now(_taipei_tz()).strftime("%Y-%m-%d")


def taipei_now_str() -> str:
    """台北現在時間 (YYYY-MM-DD HH:MM:SS)，供進場時間與訊息顯示用。"""
    return datetime.datetime.now(_taipei_tz()).strftime("%Y-%m-%d %H:%M:%S")


_LOTS_TO_SHARES_KEYS = [
    ("suggested_lots", "suggested_shares"),
    ("remaining_lots", "remaining_shares"),
    ("tp1_reduce_lots", "tp1_reduce_shares"),
    ("tp2_reduce_lots", "tp2_reduce_shares"),
    ("tp3_reduce_lots", "tp3_reduce_shares"),
    ("tp3_remain_lots", "tp3_remain_shares"),
    ("tail_lots", "tail_shares"),
]


def migrate_position_record(pos: dict) -> dict | None:
    """舊制（張、300 萬 sizing）紀錄轉新制（股、10 萬）。

    已是新制（含 suggested_shares）則原樣回傳。
    HOLDING 與已出場紀錄：張數 ×1000 轉股數（實際部位不變，繼續追蹤）。
    WATCHING：舊張數是 300 萬 sizing，不可直接 ×1000，改以新制重算 sizing＋出場計畫；
    重算為 0 股者回傳 None（新制下不可交易，直接剔除）。
    """
    if "suggested_shares" in pos:
        return pos
    status = pos.get("status", "")
    if status == "WATCHING":
        sizing = calc_position_size(pos["entry_price"], pos["hard_stop"])
        if sizing["shares"] < 1:
            return None
        ep = calc_exit_plan(pos["entry_price"], pos["hard_stop"], sizing["shares"])
        new = dict(pos)
        new.update({
            "suggested_shares": sizing["shares"],
            "remaining_shares": sizing["shares"],
            "capital_used": sizing["capital_used"],
            "capital_pct": sizing["capital_pct"],
            "max_loss_twd": sizing["max_loss_twd"],
            "stop_pct": sizing["stop_pct"],
            "tp1_price": ep["tp1_price"], "tp1_reduce_pct": ep["tp1_reduce_pct"],
            "tp1_reduce_shares": ep["tp1_reduce_shares"],
            "tp2_price": ep["tp2_price"], "tp2_reduce_pct": ep["tp2_reduce_pct"],
            "tp2_reduce_shares": ep["tp2_reduce_shares"],
            "tp3_price": ep["tp3_price"], "tp3_reduce_shares": ep["tp3_reduce_shares"],
            "tp3_reduce_pct": ep["tp3_reduce_pct"],
            "tp3_remain_pct": ep["tp3_remain_pct"],
            "tp3_remain_shares": ep["tp3_remain_shares"],
            "tail_shares": ep["tail_shares"],
            "entry_high": ep["entry_high"],
            "be_trigger_price": ep["be_trigger_price"],
            "be_lock_price": ep["be_lock_price"],
            "dynamic_trailing_stop": pos.get("dynamic_trailing_stop", pos["hard_stop"]),
        })
        for old_k, _ in _LOTS_TO_SHARES_KEYS:
            new.pop(old_k, None)
        return new
    new = dict(pos)
    for old_k, new_k in _LOTS_TO_SHARES_KEYS:
        if old_k in new:
            new[new_k] = int(new.pop(old_k)) * 1000
    return new


# ---------------------------------------------------------------- strategy evaluation (SSOT)
def evaluate_candidate(df_raw: pd.DataFrame, sid: str, sname: str, sfx: str,
                       chip_info: dict | None, bench_ret_20d: float,
                       market_ok: bool = True, require_chip: bool | None = None,
                       bench_series: pd.Series | None = None) -> list:
    """
    唯一策略評估函數。df_raw 為「截至訊號日為止」的 OHLCV (最後一列 = 訊號日)，
    回測以 df.iloc[:i+1] 切片呼叫、實盤以最新資料呼叫，邏輯完全相同。

    require_chip=None 時使用 CONFIG["REQUIRE_CHIP_DATA"] (實盤預設 True)。
    回測因無歷史法人資料傳入 False，所有訊號會被標記 chip_unverified=True，
    報表必須揭露，不能假裝測過法人濾網。
    bench_series 為加權收盤序列 (DatetimeIndex)，僅供 S4 使用；未提供時跳過 S4，
    不影響 S0/S1/S2/S3（呼叫端傳入完整序列，本函數以日期交集截斷至訊號日，無前視）。
    """
    if require_chip is None:
        require_chip = CONFIG["REQUIRE_CHIP_DATA"]
    if df_raw is None or len(df_raw) < 65:
        return []
    df = df_raw.dropna(subset=["Close", "High", "Low", "Open", "Volume"])
    if len(df) < 65:
        return []
    df = prepare_indicators(df)

    cur = df.iloc[-1]
    prev = df.iloc[-2]
    if pd.isna(cur["MA60"]) or cur["MV20"] < CONFIG["MIN_MV20_LOTS"] or cur["Close"] < CONFIG["MIN_PRICE"]:
        return []

    stock_ret_20d = (float(cur["Close"]) - float(df.iloc[-21]["Close"])) / max(float(df.iloc[-21]["Close"]), 1.0)
    stock_ret_40d = (float(cur["Close"]) - float(df.iloc[-41]["Close"])) / max(float(df.iloc[-41]["Close"]), 1.0)
    rs_score = round((0.6 * stock_ret_20d + 0.4 * stock_ret_40d) * 100, 2)
    rs_strong = (stock_ret_20d >= bench_ret_20d + 0.015) and (rs_score >= 3.5)

    ud_vol_ratio = calc_up_down_vol_ratio(df.iloc[-10:])
    s_gates_ok = rs_strong and ud_vol_ratio >= 1.30
    if not market_ok:
        return []

    # S2 (v3.4 併入，原 BRK20): 20 日突破+量增。驗證規格獨立於 S0/S1 的 rs_strong/ud 閘門,
    # 僅受 market_ok、基本有效性與法人閘門約束 (與 breakout_lab 驗證口徑一致)。
    prev_20_high = df.iloc[-21:-1]["High"].max()
    brk_hit = (float(cur["Close"]) > float(prev_20_high)) and \
              (cur["vol_lots"] >= 1.5 * cur["MV20"]) and (cur["Close"] > cur["MA60"])

    chip_positive = chip_is_positive(chip_info)
    chip_unverified = not (chip_info and chip_info.get("has_data", False))
    if require_chip and not chip_positive:
        return []

    vol_profile = calc_volume_poc_and_max_bar(df.iloc[-60:])
    cdp_info = calc_cdp_levels(float(cur["High"]), float(cur["Low"]), float(cur["Close"]))
    ind_pack = {
        "ma5": round(float(cur["MA5"]), 2), "ma10": round(float(cur["MA10"]), 2),
        "ma20": round(float(cur["MA20"]), 2), "ma60": round(float(cur["MA60"]), 2),
        "bb_up": round(float(cur["BB_UP"]), 2), "bb_mid": round(float(cur["MA20"]), 2),
        "bb_low": round(float(cur["BB_LOW"]), 2),
        "poc_price": vol_profile["poc_price"],
        "max_vol_high": vol_profile["max_vol_high"], "max_vol_low": vol_profile["max_vol_low"],
        "cdp": cdp_info["cdp"], "cdp_ah": cdp_info["ah"], "cdp_nh": cdp_info["nh"],
        "cdp_nl": cdp_info["nl"], "cdp_al": cdp_info["al"],
        "swing_high_20": round(float(df.iloc[-20:]["High"].max()), 2),
        "swing_high_60": round(float(df.iloc[-60:]["High"].max()), 2),
        "ud_vol_ratio": ud_vol_ratio, "rs_score": rs_score,
    }

    last5 = df.iloc[-5:]
    prev_4_high = df.iloc[-5:-1]["High"].max()
    prev_10_high = df.iloc[-11:-1]["High"].max()
    prev_15_high = df.iloc[-16:-1]["High"].max()

    trend_up = (cur["Close"] > cur["MA20"] > cur["MA60"]) and \
               (cur["MA20"] > df.iloc[-5]["MA20"]) and (cur["MA60"] > df.iloc[-5]["MA60"])
    candle_pos = (cur["Close"] - cur["Low"]) / max(cur["High"] - cur["Low"], 0.01)

    matched = []

    # S0: VCP 收斂帶量點火突破
    amp_4d = (df.iloc[-5:-1]["High"].max() - df.iloc[-5:-1]["Low"].min()) / max(df.iloc[-5:-1]["Low"].min(), 1)
    vdu_ok = (df.iloc[-5:-1]["vol_lots"] < 0.65 * cur["MV20"]).any()
    # v3.1: 量縮收緊與 MA20 延伸上限經回測證實有害 (S0 交易 5->1, S3 11->2, 後半段轉負), 已退回 v2 條件。
    # v3.5: 收斂門檻放寬為 0.060 (S0-V1, 預註冊優化實驗過關, 其餘 S0 門檻不動)。
    if s_gates_ok and trend_up and (amp_4d <= 0.060) and vdu_ok and (cur["Close"] > prev_4_high) and \
       (cur["Close"] > cur["Open"] * 1.012) and (cur["vol_lots"] >= 1.20 * cur["MV5"]) and \
       (candle_pos >= 0.70) and (55 <= cur["RSI14"] <= 72):
        entry = round(float(cur["Close"]), 2)
        stop = round(float(max(last5["Low"].min() * 0.996, entry * 0.975)), 2)
        matched.append(("S0_VCP收斂", entry, stop))

    # S1: 強勢洗盤破底翻 (2B，原 S3)
    dipped_ma10 = (df.iloc[-4:-1]["Low"] < df.iloc[-4:-1]["MA10"] * 0.996).any()
    power_reclaim = (cur["Close"] > prev_4_high) and (cur["Close"] >= cur["MA5"]) and \
                    (cur["Close"] >= cur["MA10"]) and (cur["Close"] >= cur["Open"] * 1.025) and \
                    (candle_pos >= 0.75) and (cur["vol_lots"] >= 1.35 * cur["MV5"])
    if s_gates_ok and trend_up and dipped_ma10 and power_reclaim and (ud_vol_ratio >= 1.40) and (55 <= cur["RSI14"] <= 68):
        entry = round(float(cur["Close"]), 2)
        stop = round(float(max(cur["Low"] * 0.996, entry * 0.975)), 2)
        matched.append(("S1_破底翻", entry, stop))

    # S2_量增突破 (v3.4 併入，原 BRK20): 優先序在 S0/S1 之後、S3/S4 之前
    # (同日同股多策略時取優先序第一個，S2 不再是最低，S3/S4 在後)。
    # 停損 = max(訊號日低點 x0.995, 進場 x0.975); 驗證版以隔日 trigger 計地板, 差異僅出現在
    # 跳空且結構停損較淺的子集 (<=0.3%), 已於 CHANGES_V34.md 揭露。
    if brk_hit:
        entry = round(float(cur["Close"]), 2)
        stop = round(float(max(cur["Low"] * 0.995, entry * 0.975)), 2)
        matched.append(("S2_量增突破", entry, stop))

    # S3_起漲股 (v3.7 併入，XQ 夜班通過者，主系統引擎重測過關）：
    # 今日最高價 = 100 日最高價（含今日）且上一次同條件距今日 > 100 根（無前次則為首現）。
    # 僅受 market_ok、基本有效性（MV20/價格）與法人閘門約束（與 S2 相同；
    # 重測口徑為 XQ 訊號 + 主系統閘門，不另設 XQ 大盤濾網/5 日均量門檻）。
    # 停損 = S2 式 max(訊號日低點 x0.995, 進場 x0.975)（重測假設，凍結為實盤停損）。
    # 間隔計算必須與夜班 loop_turtle 完全一致：只計位置 >= 100 的前次同條件日
    # （loop_turtle 從 i=100 起算，100 根之前的同條件日不計入間隔，否則會誤殺首現訊號）。
    if len(df) >= 101:
        high_roll_max = df["High"].rolling(100).max()
        is_100_high = (df["High"] == high_roll_max)
        if bool(is_100_high.iloc[-1]):
            prior = is_100_high.iloc[100:-1]
            if not prior.any():
                c21_hit = True
            else:
                prior_idx = 100 + int(np.where(prior.values)[0][-1])
                c21_hit = ((len(df) - 1 - prior_idx) > 100)
            if c21_hit:
                entry = round(float(cur["Close"]), 2)
                stop = round(float(max(cur["Low"] * 0.995, entry * 0.975)), 2)
                matched.append(("S3_起漲股", entry, stop))

    # S4_強於大盤 (v3.7 併入，XQ 夜班通過者，主系統引擎重測過關）：
    # value1 = 個股收盤 / 加權收盤；up = value1 之 20 日布林上限（均值 + 2x 標準差，ddof=0）；
    # 連續 3 日（含今日）value1 >= up；加權 5MA > 20MA。
    # 僅受 market_ok、基本有效性與法人閘門約束。需 bench_series，未提供時跳過 S4。
    # 停損 = S2 式（重測假設，凍結為實盤停損）。S4 區塊包 try/except：
    # 加權資料異常時只跳過 S4，絕不可拖垮 S0/S1/S2/S3 或整批選股。
    if bench_series is not None and len(df) >= 22:
        try:
            common_idx = df.index.intersection(bench_series.index)
            if len(common_idx) >= 22:
                v1 = (df.loc[common_idx, "Close"] / bench_series.loc[common_idx]).dropna()
                if len(v1) >= 22:
                    v_up = v1.rolling(20).mean() + 2.0 * v1.rolling(20).std(ddof=0)
                    last3 = v1.iloc[-3:]
                    up3 = v_up.iloc[-3:]
                    if bool((last3 >= up3).all()) and not up3.isna().any():
                        tw = bench_series.loc[:df.index[-1]].dropna()
                        if len(tw) >= 20 and float(tw.iloc[-5:].mean()) > float(tw.iloc[-20:].mean()):
                            entry = round(float(cur["Close"]), 2)
                            stop = round(float(max(cur["Low"] * 0.995, entry * 0.975)), 2)
                            matched.append(("S4_強於大盤", entry, stop))
        except Exception:
            pass

    results = []
    trade_d = df.index[-1].strftime("%Y-%m-%d") if hasattr(df.index[-1], "strftime") else str(df.index[-1])
    ex_prefix = "otc" if sfx == ".TWO" else "tse"
    for strat, entry, raw_stop in matched:
        pos = calc_position_size(entry, raw_stop)
        if pos["shares"] <= 0:
            continue  # v2: 部位不合格直接跳過, 不硬買
        exit_plan = calc_exit_plan(entry, pos["adjusted_stop"], pos["shares"])
        results.append({
            "date": trade_d, "stock_id": sid, "stock_name": sname, "ex_prefix": ex_prefix,
            "strategy": strat, "close": round(float(cur["Close"]), 2),
            "entry_price": entry, "hard_stop": pos["adjusted_stop"], "stop_pct": pos["stop_pct"],
            "suggested_shares": pos["shares"], "capital_used": pos["capital_used"],
            "capital_pct": pos["capital_pct"], "max_loss_twd": pos["max_loss_twd"],
            "chip_unverified": chip_unverified,
            "indicators_backend": ind_pack, "exit_plan": exit_plan,
        })
    return results


# ---------------------------------------------------------------- exit simulation (backtest SSOT)
def simulate_exit(df_ind: pd.DataFrame, entry_idx: int, actual_entry: float, raw_stop: float) -> dict:
    """
    出場模擬 v2 (df_ind 需先經 prepare_indicators):
    - 成本逐段計: 每一段賣出 (TP1/TP2/TP3/最終出場) 都扣 SELL_COST_RATE, 買入扣一次 BUY_COST_RATE。
      v1 只扣一筆固定 0.5%, 低估分批賣出的稅費。
    - 移動停利以「截至前一根 K 為止的最高收盤」計算, 避免同根 K 先創高再用新停利自我觸發的lookahead。
    - 資料不足以走完 MAX_HOLD_DAYS 且部位未出場 -> censored=True, 呼叫端必須剔除不計勝率
      (v1 直接用最後收盤結算, 把未完成交易當已實現)。
    回傳: {net_ret_pct, win, exit_idx, exit_reason, censored}
    """
    sell_cost = CONFIG["SELL_COST_RATE"]
    hard_stop = raw_stop
    tp1_p = actual_entry * (1 + CONFIG["TP1_TARGET_PCT"])
    tp2_p = actual_entry * (1 + CONFIG["TP2_TARGET_PCT"])
    tp3_p = actual_entry * (1 + CONFIG["TP3_TARGET_PCT"])
    r1, r2, r3 = CONFIG["TP1_REDUCE_RATIO"], CONFIG["TP2_REDUCE_RATIO"], CONFIG["TP3_REDUCE_RATIO"]

    last_idx = min(entry_idx + CONFIG["MAX_HOLD_DAYS"], len(df_ind) - 1)
    window_complete = (entry_idx + CONFIG["MAX_HOLD_DAYS"]) <= (len(df_ind) - 1)
    future = df_ind.iloc[entry_idx:last_idx + 1]

    highest_close_prev = actual_entry
    active_hard_floor = hard_stop
    active_close_trail = hard_stop
    hit_tp1 = hit_tp2 = hit_tp3 = False
    realized = 0.0
    rem = 1.0
    exit_idx = last_idx
    exit_reason = "time_exit" if window_complete else "censored"
    closed = False

    def settle(weight: float, exit_price: float) -> float:
        return weight * (((exit_price - actual_entry) / actual_entry) - sell_cost)

    for offset, (idx_pos, fbar) in enumerate(future.iterrows()):
        day_num = offset + 1
        f_open, f_high, f_low, f_close = float(fbar["Open"]), float(fbar["High"]), float(fbar["Low"]), float(fbar["Close"])
        f_ma5 = float(fbar["MA5"]) if not pd.isna(fbar["MA5"]) else f_close

        # 1) 停損/移動停利先於停利檢查 (保守順序, 與 v1 相同)
        if day_num >= 2:
            if f_open <= active_hard_floor:
                realized += settle(rem, f_open); rem = 0.0
                exit_idx, exit_reason, closed = entry_idx + offset, "gap_stop" if not hit_tp1 else "trail_exit", True
                break
            if f_low <= active_hard_floor:
                realized += settle(rem, active_hard_floor); rem = 0.0
                exit_idx, exit_reason, closed = entry_idx + offset, "hard_stop" if not hit_tp1 else "trail_exit", True
                break
            if hit_tp1 and f_close <= active_close_trail:
                realized += settle(rem, f_close); rem = 0.0
                exit_idx, exit_reason, closed = entry_idx + offset, "trail_close", True
                break
        else:
            if f_close <= hard_stop:
                realized += settle(rem, hard_stop); rem = 0.0
                exit_idx, exit_reason, closed = entry_idx + offset, "hard_stop_day1", True
                break

        # 2) 分批停利 (以除權息調整後價格的高點觸發, 成交價 = 目標價)
        if not hit_tp1 and f_high >= tp1_p:
            hit_tp1 = True; realized += settle(r1, tp1_p); rem = round(rem - r1, 4)
        if hit_tp1 and not hit_tp2 and f_high >= tp2_p:
            hit_tp2 = True; realized += settle(r2, tp2_p); rem = round(rem - r2, 4)
        if hit_tp2 and not hit_tp3 and f_high >= tp3_p:
            hit_tp3 = True; realized += settle(r3, tp3_p); rem = round(rem - r3, 4)

        # 3) 3 日不漲汰弱
        if (day_num >= 3) and (not hit_tp1) and (highest_close_prev < actual_entry * 1.025) and \
           (f_close < actual_entry * 0.995) and (f_close < f_ma5):
            realized += settle(rem, f_close); rem = 0.0
            exit_idx, exit_reason, closed = entry_idx + offset, "weak_3d", True
            break

        # 4) 更新停利/停損水位 (只用已完成的這根 K, 供下一根使用)
        if f_close > highest_close_prev:
            highest_close_prev = f_close
        if hit_tp3:
            active_hard_floor = max(active_hard_floor, actual_entry * (1 + CONFIG["TP3_LOCK_PCT"]))
            active_close_trail = max(active_close_trail, actual_entry * 1.170,
                                     highest_close_prev * (1 - CONFIG["TP3_TRAIL_DD"]))
        elif hit_tp2:
            active_hard_floor = max(active_hard_floor, actual_entry * (1 + CONFIG["TP2_LOCK_PCT"]))
            active_close_trail = max(active_close_trail, actual_entry * 1.085,
                                     highest_close_prev * (1 - CONFIG["TP2_TRAIL_DD"]))
        elif hit_tp1:
            active_hard_floor = max(active_hard_floor, actual_entry * (1 + CONFIG["TP1_LOCK_PCT"]))
            active_close_trail = max(active_close_trail, actual_entry * 1.025,
                                     highest_close_prev * (1 - CONFIG["TP1_TRAIL_DD"]))
        elif highest_close_prev >= actual_entry * 1.045:
            active_hard_floor = max(active_hard_floor, actual_entry * 1.010)
        exit_idx = entry_idx + offset

    if rem > 0 and not closed:
        if not window_complete:
            return {"net_ret_pct": None, "win": None, "exit_idx": last_idx,
                    "exit_reason": "censored", "censored": True}
        last_c = float(future.iloc[-1]["Close"])
        realized += settle(rem, last_c)
        rem = 0.0
        exit_reason = "time_exit"

    net_ret_pct = round((realized - CONFIG["BUY_COST_RATE"]) * 100, 2)
    return {"net_ret_pct": net_ret_pct, "win": 1 if net_ret_pct > 0 else 0,
            "exit_idx": exit_idx, "exit_reason": exit_reason, "censored": False}
