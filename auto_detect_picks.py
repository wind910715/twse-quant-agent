#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""後台自動偵測 — 選股專用（唯讀、絕無下單程式碼）。
2026-11-11 從 auto_detect.py 拆分：法人繼續用原本的 auto_detect.py，
選股獨立一支，兩支不共用檔案、不打架。
2026-11-12 22:26 起遷移到 R 家族口徑（規格 labs/spec_r_family_live_20261112.md）：
  * 新訊號：R 進場（原始 trigger 限價單，Phase A 口徑）＋ R 出場
    （simulate_exit v2：三階停利＋硬停損優先＋3 日汰弱＋55 天上限）。
    0050 空檔腿已移除（新訊號不再配 0050 腿），etf0050 恆為 null。
  * 既有部位 3147／6112：2026-11-11 依 C 確認進場，沿用 C2 出場。
    2026-11-12 收盤後以 FinMind 日 K＋c2_check_bar 驗算，兩檔皆已於
    11-12 以 hard_stop 出場（3147 @342.22、6112 @55.57），故上線時
    legacy 部位已出場、無需再監控；本程式仍保留 C2 legacy 監控路徑
    （萬一未來又有舊制部位），狀態由 LEGACY_EXIT_SEED 回填。
使用者要求：後台程式連接 API 自動偵測，不要 Muse 每次手動去查、吃 token。

做法：本機常駐程式自己每 5 分鐘輪詢證交所 MIS 公開行情，觸發才推 TG；
沒觸發就靜默，只寫 log＋心跳，不開 Muse 對話、不吃 token。
三件事（凍結規則，見 README.md）：
  0. 盤前掛單提醒（2026-11-11 使用者定：早上先掛限價單才符合實際操作）：
     確認日 08:50-09:30 第一輪推一次 TG，列出當天待確認筆數的 trigger 價、
     停損價，讓使用者開盤前掛限價單在 trigger 價。開盤前不知道開盤價，
     trigger 預估＝訊號價；開盤後若開盤×1.003 高於訊號價、trigger 上調，
     再推一次更新價。成本價＝trigger，與回測一致。
  1. 選股 R 進場確認（確認日＝訊號次一交易日）：開盤＞停損且≤訊號×1.028、
     trigger＝max(訊號, 開盤×1.003)、盤中高點碰到且收盤弱濾網
     （close≥open×0.998）才算進場。
     通知分兩段（2026-11-11 使用者修正：等收盤才推就買不到）：
     (a) 盤中段：13:30 收盤前高點一碰到 trigger 就立刻推 TG 通知進場，
         附 trigger／開盤／現價，讓使用者當下就能掛單買；每檔每天只推一次。
         首次觸碰時驗槽位：已開 R 部位 ≥5 即跳過（記 slot_full，不推 TG）。
     (b) 收盤段：13:35 後只補確認結果（通過／收盤弱濾網未過），不重複推進場。
         盤中已推過的才有確認 TG；沒碰到的只記 log、不推播。
         收盤弱濾網未過＋盤中已通知者：推「最終未通過」，隔日開盤出。
     誠實說明：盤中觸碰只是「可以買的價到了」，不是回測的弱收盤濾網；
     若收盤未過弱濾網，確認 TG 會明說最終未通過。
  2. 部位出場監控（每輪）：R 部位走 simulate_exit v2——盤中查硬停損地板
     （日低）與 TP 高點；13:35 後最終輪詢以當日最後一筆價當收盤代理，
     查 trail_close／weak_3d／time_exit／day1 停損。TP 部分出場與最終
     出場皆推 TG＋記帳。C2 舊部位走 c2_check_live 盤中＋c2_check_bar 收盤。
     MA5（weak_3d）／MA20（C2）由 config 的 positions_ma 供應、夜間刷新；
     缺 MA5 時 weak_3d 的 MA5 條件以收盤價代理（與 simulate_exit 一致），
     缺 MA20 時 ma20_exit 跳過並記 log，不當機。

TG 通道：沿用 touch_monitor.py 同一條線——把 touch_event.json 推上
wind910715/0050-srf-monitor main，再 dispatch tg-notify.yml，由 Actions
用 Secrets 推 TG。本地無 TG token，不直接打 Telegram API。
Space 寫入邊界：本程式不寫 Space 資料庫。選股進場／出場的實際寫入
由 Space 自己的每分鐘 refresh 做；本程式只負責偵測＋TG＋本地記帳，
避免兩個寫入者搶同一份資料。
排程：只在週一至週五 08:50-13:45（台股日盤）輪詢；週六日不跑；
      啟動由 watchdog cron（auto-detect-picks-watchdog，每 10 分鐘檢查）看門，
      已在跑就不重啟第二份。本程式與法人那支 auto_detect.py 各自獨立，
      不共用 config / state / events / log / 心跳。
用法：
  python3 auto_detect_picks.py            # 常駐輪詢（預設 DRY_RUN=0 會真的推 TG）
  DRY_RUN=1 python3 auto_detect_picks.py --once   # 只跑一輪，不推 TG（驗證用）
  python3 auto_detect_picks.py --selftest # 固定假資料驗觸發邏輯，不碰網路、不推 TG
"""
import fcntl
import json
import os
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

# SSOT：R 進場／R 出場的唯一實作在 quant 的 r_family_engine.py，
# C2（legacy 專用）的唯一實作在 quant 的 e3a_engine.py，
# 本程式只做薄包裝，不得再各寫一份。
sys.path.insert(0, os.path.expanduser("~/workspace/stock-strategy/twse-quant-agent"))
from r_family_engine import (  # noqa: E402
    MAX_CONCURRENT, new_r_position, r_entry_check, r_exit_check_day,
    r_exit_check_live, r_exit_targets, trading_day_num,
    dividend_factor, scale_position_for_dividend, scale_signal_for_dividend,
)
from e3a_engine import c2_check_bar, c2_check_live  # noqa: E402 (legacy C2 only)

TAIPEI = timezone(timedelta(hours=8))
BASE = Path(__file__).resolve().parent
CONFIG_FILE = BASE / "config_picks.json"
STATE_FILE = BASE / "state.json"
EVENTS_FILE = BASE / "events.jsonl"
LOG_FILE = BASE / "auto_detect_picks.log"
HEARTBEAT_FILE = BASE / "heartbeat.json"
STAGING = BASE / "staging"
TG_LOCK = Path.home() / "workspace" / "auto-detect" / ".tg_push.lock"
GITHUB_HELPER = Path.home() / "workspace" / "custom-connectors" / "custom.github" / "bin" / "github_api.py"
REPO_OWNER = "wind910715"
REPO_NAME = "0050-srf-monitor"
MIS_URL = ("https://mis.twse.com.tw/stock/api/getStockInfo.jsp"
           "?ex_ch={codes}&json=1&delay=0")
POLL_SECONDS = 300
DRY_RUN = os.environ.get("DRY_RUN", "0") == "1"

# 既有 C2 部位結算（凍結事實，2026-11-12 收盤後驗算）：
# 3147／6112 於 2026-11-11 依 C 確認進場（trigger 352.05／57.0），
# 2026-11-12 日 K（FinMind）＋ c2_check_bar day 2 皆以 hard_stop 出場。
# 上線時兩檔皆已出場，migrate_legacy_positions() 只把此結果回填進 state，
# 不再監控、不推 TG（使用者由對話窗得知，不由本程式重複通知）。
# 出場價為 C2 回測口徑價（停損價）；實際成交價以券商為準。
LEGACY_EXIT_SEED = {
    "3147": {"entry": 352.05, "hard_stop": 342.22, "entry_date": "2026-11-11",
             "peak_high": 362.0, "exit_date": "2026-11-12",
             "exit_reason": "hard_stop", "exit_price": 342.22},
    "6112": {"entry": 57.0, "hard_stop": 55.57, "entry_date": "2026-11-11",
             "peak_high": 63.5, "exit_date": "2026-11-12",
             "exit_reason": "hard_stop", "exit_price": 55.57},
}

R_EXIT_REASON_CN = {
    "hard_stop_day1": "進場當日收盤跌破停損",
    "gap_stop": "跳空跌破停損",
    "hard_stop": "跌破停損",
    "trail_exit": "跌破移動停利",
    "trail_close": "收盤跌破移動停利",
    "weak_3d": "3 日不漲汰弱",
    "time_exit": "持有到期（56 天）",
    "weak_close_exit": "弱收盤未通過",
}
C2_EXIT_REASON_CN = {
    "hard_stop_day1": "進場當日收盤跌破停損",
    "gap_stop": "跳空跌破停損",
    "hard_stop": "跌破停損",
    "trail_exit": "跌破移動停利",
    "trail_close": "收盤跌破移動停利",
    "ma20_exit": "收盤跌破 MA20",
}

# tier 顯示（2026-11-13 使用者定：B3→金選 G、A3→銀選 S，跟法人同一套字母）。
# tier 值存 G／S；TG 訊息顯示中文名；缺失／舊值預設銀選。
TIER_LABEL = {"G": "金選", "S": "銀選"}


def tier_label(tier):
    """tier 值轉 TG 顯示名：G→金選、S→銀選；缺失或舊值（A3／B3）預設銀選。"""
    return TIER_LABEL.get(tier, "銀選")


def now():
    return datetime.now(TAIPEI)


def log(msg):
    line = f"{now().strftime('%Y-%m-%d %H:%M:%S')} {msg}"
    print(line, flush=True)
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def load_config():
    return json.loads(CONFIG_FILE.read_text(encoding="utf-8"))


def load_state():
    if STATE_FILE.exists():
        try:
            st = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            st.setdefault("positions", {})
            st.setdefault("picks_eval", {})
            st.setdefault("picks_intraday", {})
            st.setdefault("premarket_triggers", {})
            return st
        except Exception:
            pass
    return {"picks_eval": {}, "picks_intraday": {}, "premarket_triggers": {},
            "positions": {}, "legacy_seeded": False,
            "etf": {"peak": None, "exited": False,
                    "exit_reason": None, "exit_price": None, "exit_time": None},
            "last_poll": None, "polls": 0, "tg_sent": 0}


def save_state(state):
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")


def heartbeat(state, status="ok"):
    HEARTBEAT_FILE.write_text(json.dumps({
        "updated_at": now().strftime("%Y-%m-%d %H:%M:%S"), "status": status,
        "pid": os.getpid(), "polls": state.get("polls", 0),
        "tg_sent": state.get("tg_sent", 0),
        "last_poll": state.get("last_poll")}, ensure_ascii=False), encoding="utf-8")


def record_event(state, kind, payload):
    rec = {"time": now().strftime("%Y-%m-%d %H:%M:%S"), "kind": kind, **payload}
    with open(EVENTS_FILE, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    return rec


def push_github_files(files, message):
    STAGING.mkdir(parents=True, exist_ok=True)
    for rel, content in files.items():
        p = STAGING / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    cmd = [sys.executable, str(GITHUB_HELPER), "push-main",
           "--owner", REPO_OWNER, "--repo", REPO_NAME,
           "--message", message, "--local-dir", str(STAGING),
           "--files"] + list(files.keys())
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    if r.returncode != 0:
        raise RuntimeError(f"push-main 失敗：{r.stdout[-300:]} {r.stderr[-300:]}")


def dispatch_tg_notify():
    cmd = [sys.executable, str(GITHUB_HELPER), "dispatch",
           "--owner", REPO_OWNER, "--repo", REPO_NAME,
           "--workflow", "tg-notify.yml", "--ref", "main"]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        raise RuntimeError(f"dispatch 失敗：{r.stdout[-300:]} {r.stderr[-300:]}")


def send_tg(state, msg, dedup_key=None):
    """觸發才推。每個 dedup_key 每天只推一次（記在 state，不重推）。"""
    if dedup_key:
        sent = state.setdefault("tg_sent_keys", {})
        today = now().strftime("%Y-%m-%d")
        if sent.get(dedup_key) == today:
            return False
    if DRY_RUN:
        log(f"[DRY_RUN] TG 不發，訊息：{msg[:80]}")
        return False
    event = {"message": msg, "slot": "", "reason": "SIGNAL",
             "time": now().strftime("%Y-%m-%d %H:%M:%S")}
    TG_LOCK.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.time() + 120
    while True:
        try:
            with open(TG_LOCK, "w") as lf:
                fcntl.flock(lf, fcntl.LOCK_EX | fcntl.LOCK_NB)
                try:
                    push_github_files(
                        {"touch_event.json": json.dumps(event, ensure_ascii=False, indent=1)},
                        f"auto-detect-picks: {msg[:40]}")
                    dispatch_tg_notify()
                finally:
                    fcntl.flock(lf, fcntl.LOCK_UN)
            break
        except BlockingIOError:
            if time.time() > deadline:
                log("TG 推播跳過：等不到推播鎖，事件已記 events.jsonl")
                return False
            time.sleep(2)
    if dedup_key:
        state["tg_sent_keys"][dedup_key] = now().strftime("%Y-%m-%d")
    state["tg_sent"] = state.get("tg_sent", 0) + 1
    log(f"TG 已發：{msg[:80]}")
    return True


def _num(v):
    try:
        if v is None or v == "-" or v == "":
            return None
        return float(v)
    except (TypeError, ValueError):
        return None


def parse_mis_item(it):
    """教訓（AGENTS.md）：個股最上層 z 整場回「-」，真實成交價在巢狀 trade.z。
    收盤前 trade 可能還沒出現，退回 top-level z；兩者都不是數字就回 None，
    絕不拿昨收或 0 當價，沒價就不觸發。"""
    trade = it.get("trade") or {}
    price = _num(trade.get("z"))
    if price is None:
        price = _num(it.get("z"))
    return {"stock_id": it.get("c"), "name": it.get("n"), "price": price,
            "open": _num(it.get("o")) or _num(trade.get("o")),
            "high": _num(it.get("h")) or _num(trade.get("h")),
            "low": _num(it.get("l")) or _num(trade.get("l")),
            "prev_close": _num(it.get("y"))}


def mis_get(codes):
    req = urllib.request.Request(MIS_URL.format(codes="|".join(codes)),
                                 headers={"User-Agent": "Mozilla/5.0"})
    last = None
    for i in range(3):
        try:
            with urllib.request.build_opener().open(req, timeout=20) as r:
                return json.loads(r.read().decode("utf-8"))
        except Exception as e:
            last = e
            time.sleep(1.5 * (i + 1))
    try:
        out = subprocess.run(["curl", "-sS", "-m", "20", "-A", "Mozilla/5.0",
                              MIS_URL.format(codes="|".join(codes))],
                             capture_output=True, text=True, timeout=30).stdout
        return json.loads(out)
    except Exception:
        raise last


def fetch_quotes(stock_ids):
    """twdata 同款：tse_ 先試、缺的再試 otc_。回傳 {代號: 解析後報價}。"""
    ids = [str(s).strip() for s in stock_ids]
    out, seen = {}, set()
    for prefix in ("tse_", "otc_"):
        todo = [s for s in ids if s not in seen]
        if not todo:
            break
        try:
            d = mis_get([f"{prefix}{s}.tw" for s in todo])
        except Exception as e:
            log(f"MIS 抓價失敗 {prefix}：{e}")
            continue
        for it in d.get("msgArray", []):
            if it.get("c"):
                row = parse_mis_item(it)
                if row["price"] is not None or row["open"] is not None:
                    out[row["stock_id"]] = row
                    seen.add(it["c"])
        time.sleep(0.5)
    return out


# ---------------------------------------------------------------- 除權息折算（2026-12-12 V5b 修復 §1）
# 事件表為 FinMind TaiwanStockDividend 靜態快照（2026-11-15）；表內無事件
# fail-open 不折算、記 log。折算點：確認日訊號檢查前、持有部位出場檢查前，
# 每除權息日只折一次（state 標記），每次折算寫 events.jsonl。
DIVIDEND_TABLE = Path(os.environ.get(
    "DIVIDEND_TABLE_PATH",
    os.path.expanduser("~/workspace/goals/multi-agent-work-delegation/"
                       "hidden_files/faren-opt/dyn_universe/dividend_all.csv.gz")))
_dividend_cache = {"date": None, "table": {}}


def load_dividend_table(path):
    """讀 gzip CSV 除權息表 → {(stock_id, ex_date): {"cash": float, "stock": float}}。
    現金/股票除權日可能不同日，各自一筆；同檔同日合併累加。
    法定盈餘公積兩欄不納入。檔案不存在/讀取失敗 log 警告回 {}（fail-open）。"""
    import csv
    import gzip
    table = {}
    if not path or not Path(path).exists():
        log(f"除權息表不存在（fail-open 不折算）：{path}")
        return table
    try:
        with gzip.open(path, "rt", encoding="utf-8", newline="") as f:
            for row in csv.DictReader(f):
                sid = str(row.get("stock_id") or "").strip()
                if not sid:
                    continue
                try:
                    cash_amt = float(row.get("CashEarningsDistribution") or 0)
                    stock_amt = float(row.get("StockEarningsDistribution") or 0)
                except (TypeError, ValueError):
                    continue
                cash_date = str(row.get("CashExDividendTradingDate") or "").strip()
                stock_date = str(row.get("StockExDividendTradingDate") or "").strip()
                if cash_date:
                    table.setdefault((sid, cash_date),
                                     {"cash": 0.0, "stock": 0.0})["cash"] += cash_amt
                if stock_date:
                    table.setdefault((sid, stock_date),
                                     {"cash": 0.0, "stock": 0.0})["stock"] += stock_amt
    except Exception as e:
        log(f"讀取除權息表失敗（fail-open 不折算）：{e}")
        return {}
    return table


def dividend_table_for(today):
    """當日事件表（每日開盤前重讀：日期變了才重載）。"""
    if _dividend_cache["date"] != today:
        _dividend_cache["table"] = load_dividend_table(DIVIDEND_TABLE)
        _dividend_cache["date"] = today
        log(f"除權息表載入：{len(_dividend_cache['table'])} 筆事件")
    return _dividend_cache["table"]


def apply_dividend_adjustments(cfg, state, quotes, today, final):
    """除權息日開盤前折算（規格 §1.3），在進場/出場檢查之前呼叫。
    - 待確認訊號（確認日＝今日）：訊號價與硬停損等比縮放後才跑進場關卡；
      以 cfg 淺拷貝回傳，不改原 cfg（cfg 啟動時載入、每輪重用）。
    - 持有 R 部位：entry/停損/水位等比縮放（scale_position_for_dividend），
      每除權息日只折一次（pos["dividend_applied"] 標記）。
    prev_close 來源：MIS 昨收優先；訊號退回訊號價（訊號日收盤）、
    部位退回 last_close。因子異常/無 prev_close：fail-open 不折算、
    記 log＋events（dividend_skip），同日同檔只記一次；
    no_prev_close 在 final 前不標記，下一輪重試。
    回傳 (cfg_view, events)。"""
    table = dividend_table_for(today)
    events = []
    if not table:
        return cfg, events
    checked = state.setdefault("dividend_checked", {})

    def factor_for(sid, prev_close, kind):
        ev = table.get((str(sid), today))
        if ev is None:
            return None
        factor, reason = dividend_factor(prev_close, ev["cash"], ev["stock"])
        if factor is not None and reason == "ok":
            return factor
        if reason == "no_dividend":
            return None
        key = f"{kind}:{sid}:{today}"
        if reason != "no_prev_close" or final:
            if key not in checked:
                checked[key] = reason
                log(f"除權息未折算 {sid} {today}：{reason}"
                    f"（cash={ev['cash']} stock={ev['stock']} prev_close={prev_close}）")
                events.append(record_event(state, "dividend_skip", {
                    "stock_id": str(sid), "ex_date": today, "target": kind,
                    "reason": reason, "cash": ev["cash"], "stock": ev["stock"],
                    "prev_close": prev_close}))
        return None

    # 持有部位
    for sid, pos in list(state.get("positions", {}).items()):
        if pos.get("engine") != "R" or pos.get("exited") \
                or pos.get("pending_weak_exit"):
            continue
        if today in pos.get("dividend_applied", []):
            continue
        q = quotes.get(sid) or {}
        prev_close = q.get("prev_close") or pos.get("last_close")
        factor = factor_for(sid, prev_close, "position")
        if factor is None:
            continue
        changes = scale_position_for_dividend(pos, factor)
        pos.setdefault("dividend_applied", []).append(today)
        log(f"除權息折算部位 {sid} {today} factor={factor:.6f} {changes}")
        events.append(record_event(state, "dividend_adjust", {
            "stock_id": str(sid), "ex_date": today, "target": "position",
            "factor": round(factor, 6), "prev_close": prev_close,
            "changes": {k: list(v) for k, v in changes.items()}}))

    # 待確認訊號（確認日）
    if today != cfg.get("confirm_date"):
        return cfg, events
    adjusted = []
    changed = False
    for s in cfg.get("picks_signals", []):
        sid = s["stock_id"]
        q = quotes.get(sid) or {}
        prev_close = q.get("prev_close") or s.get("signal")
        factor = factor_for(sid, prev_close, "signal")
        if factor is None:
            adjusted.append(s)
            continue
        s2 = dict(s)
        s2["signal"], s2["stop"] = scale_signal_for_dividend(
            s["signal"], s["stop"], factor)
        s2["dividend_factor"] = round(factor, 6)
        adjusted.append(s2)
        changed = True
        key = f"signal-adj:{sid}:{today}"
        if key not in checked:
            checked[key] = "adjusted"
            log(f"除權息折算訊號 {sid} {today} factor={factor:.6f} "
                f"signal {s['signal']}->{s2['signal']} stop {s['stop']}->{s2['stop']}")
            events.append(record_event(state, "dividend_adjust", {
                "stock_id": str(sid), "ex_date": today, "target": "signal",
                "factor": round(factor, 6), "prev_close": prev_close,
                "changes": {"signal": [s["signal"], s2["signal"]],
                            "stop": [s["stop"], s2["stop"]]}}))
    if changed:
        cfg = {**cfg, "picks_signals": adjusted}
    return cfg, events


def r_evaluate(signal, stop, open_, high, last, strategy=None):
    """R 進場確認。回傳 (passed: bool, trigger, reason)。
    薄包裝：邏輯在 quant r_family_engine.r_entry_check（凍結 Phase A，
    reason 為凍結碼 pass / open_le_stop / open_gt_1028 / s2_gap_lo /
    high_below_trigger / close_below_trigger / no_price）。
    strategy 傳入供 S2 開盤 Gap 下檔 -1% 檢查（2026-12-12 V5b 修復 §2.3）。
    判定只用當日已知的開／高／現價；收盤弱濾網以 13:30 後的最後一筆現價
    當收盤代理（MIS 13:30 收盤後 last 即收盤價）。"""
    r = r_entry_check(signal, stop, open_, high, last, strategy=strategy)
    return r["passed"], r["trigger"], r["reason"]


def merge_positions_ma(state, cfg):
    """config 的 positions_ma（夜間刷新）合併進 state 的已開部位。
    只更新未出場部位、有值才覆寫；回傳更新的檔數。"""
    ma_map = cfg.get("positions_ma") or {}
    positions = state.setdefault("positions", {})
    n = 0
    for sid, ma in ma_map.items():
        pos = positions.get(str(sid))
        if pos is None or pos.get("exited"):
            continue
        if ma.get("ma5") is not None:
            pos["ma5"] = ma["ma5"]
        if ma.get("ma20") is not None:
            pos["ma20"] = ma["ma20"]
        if ma.get("asof"):
            pos["ma5_asof"] = ma["asof"]
        n += 1
    return n


def migrate_legacy_positions(state):
    """把 LEGACY_EXIT_SEED 回填進 state["positions"]（只做一次）。

    3147／6112 已於 2026-11-12 以 C2 hard_stop 出場（驗算見模組 docstring），
    回填為 exited=True 的部位紀錄，不再監控、不推 TG。
    回傳事件 payload list（呼叫端用 record_event 寫入 events.jsonl）。
    已回填過（legacy_seeded）或該檔已有部位紀錄時不重複寫入。"""
    if state.get("legacy_seeded"):
        return []
    positions = state.setdefault("positions", {})
    events = []
    for sid, seed in LEGACY_EXIT_SEED.items():
        if sid in positions:
            continue
        positions[sid] = {
            "engine": "C2", "stock_id": sid, "strategy": "S2_量增突破",
            "tier": None, "entry": seed["entry"], "hard_stop": seed["hard_stop"],
            "entry_date": seed["entry_date"], "day_num": 2,
            "peak_high": seed["peak_high"], "ma20": None,
            "exited": True, "exit_reason": seed["exit_reason"],
            "exit_price": seed["exit_price"], "exit_date": seed["exit_date"],
            "exit_note": "C2 回測口徑價（停損價）；實際成交價以券商為準；"
                         "2026-11-12 收盤後由 FinMind 日 K＋c2_check_bar 驗算",
        }
        events.append({"stock_id": sid, "entry": seed["entry"],
                       "exit_reason": seed["exit_reason"],
                       "exit_price": seed["exit_price"],
                       "exit_date": seed["exit_date"]})
    state["legacy_seeded"] = True
    return events


def open_r_positions(state):
    """目前未出場的 R 部位（pending_weak_exit 也算持有中，佔槽位）。"""
    return [p for p in state.get("positions", {}).values()
            if p.get("engine") == "R" and not p.get("exited")]


def in_window(t):
    if t.weekday() >= 5:  # 週六日不跑
        return False
    mins = t.hour * 60 + t.minute
    return 8 * 60 + 50 <= mins <= 13 * 60 + 45


def run_once(cfg, state, quotes, now_dt=None):
    """跑一輪三條邏輯。quotes 由 fetch_quotes 來；測試時可餵假資料。
    now_dt 僅供測試注入假時間（預設用真實時間）。回傳本輪觸發事件 list。

    0. 弱收盤未過的待出場：前一日收盤弱濾網未過、盤中已成交者，
       次一交易日第一輪有開盤價即推「隔日開盤出」TG，記 weak_close_exit。
    0.5 config positions_ma 合併進已開部位（MA5／MA20 夜間刷新）。
    1. 盤前掛單提醒（確認日 08:50-09:30）：列 trigger 預估價＋停損價。
    2. R 進場確認（只在確認日跑）：兩段式通知＋槽位檢查（首次觸碰時驗，
       已開 R 部位 ≥5 即跳過，記 slot_full，不推 TG）。
       收盤段通過 → 建 R 部位，並以當日最終 K 跑 day 1 檢查
       （收盤跌破停損即 hard_stop_day1，當日就出）。
       收盤弱濾網未過＋盤中已通知 → 推「最終未通過」，建 pending_weak_exit
       部位（隔日開盤出）；沒碰到的只記 log、不推播。
    3. 部位出場監控（每輪）：R 部位盤中查硬停損地板／TP 高點，
       13:35 後最終輪詢以當日最後一筆價當收盤代理跑整根檢查；
       C2 舊部位走 c2_check_live 盤中＋c2_check_bar 收盤。"""
    events = []
    t = now_dt or now()
    today = t.strftime("%Y-%m-%d")
    mins = t.hour * 60 + t.minute
    final = mins >= 13 * 60 + 35
    intraday_ok = mins < 13 * 60 + 30  # 13:30 已收盤，之後碰到也買不到，不推進場
    positions = state.setdefault("positions", {})

    # 0.5 MA 合併（每輪都做，config 換了就跟著換；只更新未出場部位）
    merge_positions_ma(state, cfg)

    # 0.6 除權息折算（2026-12-12 V5b 修復 §1）：進場/出場檢查前先折，
    # cfg 以淺拷貝回傳（原 cfg 不動）；部位原地縮放、每日只折一次。
    cfg, div_events = apply_dividend_adjustments(cfg, state, quotes, today, final)
    events.extend(div_events)

    # 0. 弱收盤未過的待出場（次一交易日開盤出）
    for sid, pos in list(positions.items()):
        if not pos.get("pending_weak_exit") or pos.get("exited"):
            continue
        if pos.get("weak_exit_notified") or pos.get("entry_date") == today:
            continue
        q = quotes.get(sid)
        if not q or q.get("open") is None:
            continue
        msg = (f"【選股出場】{sid}（{tier_label(pos.get('tier'))}）昨日收盤未過弱收盤濾網，今日開盤出"
               f"（進場 {pos['entry']}、開盤 {q['open']}）。")
        send_tg(state, msg, dedup_key=f"weak-exit:{sid}:{today}")
        pos["weak_exit_notified"] = True
        pos["exited"] = True
        pos["exit_reason"] = "weak_close_exit"
        pos["exit_price"] = q["open"]
        pos["exit_date"] = today
        events.append(record_event(state, "weak_close_exit", {
            "stock_id": sid, "entry": pos["entry"], "open": q["open"]}))

    # 1. 盤前掛單提醒（2026-11-11 使用者定：早上先掛限價單才符合實際操作）。
    #    確認日 08:50-09:30 第一輪推一次 TG，列出當天待確認筆數的 trigger 價、
    #    停損價。開盤前不知道開盤價，trigger 預估＝訊號價；開盤價已知時用實際
    #    trigger（max(訊號, 開盤×1.003)）。沒價也照推預估價（不依賴 quotes），
    #    每天只推一次（記在 tg_sent_keys）。
    if today == cfg["confirm_date"]:
        pm_key = f"premarket:{today}"
        sent_keys = state.setdefault("tg_sent_keys", {})
        if sent_keys.get(pm_key) != today and mins < 9 * 60 + 30:
            pending = [s for s in cfg["picks_signals"]
                       if f"picks:{s['stock_id']}:{today}" not in state.get("picks_eval", {})]
            if pending:
                lines = []
                pm_trig = state.setdefault("premarket_triggers", {})
                for s in pending:
                    q = quotes.get(s["stock_id"])
                    tier_txt = f"（{tier_label(s.get('tier'))}）"
                    if q and q.get("open") is not None:
                        trig = round(max(s["signal"], q["open"] * 1.003), 2)
                        lines.append(f"{s['stock_id']}{tier_txt} 限價 {trig}（開盤 {q['open']}）、停損 {s['stop']}")
                    else:
                        trig = round(s["signal"], 2)
                        lines.append(f"{s['stock_id']}{tier_txt} 限價 {trig}（預估＝訊號價，開盤後 trigger 上調會再通知）、停損 {s['stop']}")
                    pm_trig[s["stock_id"]] = trig
                msg = (f"【選股盤前掛單】今天 {today} 是 R 確認日，開盤前先掛限價單在 trigger 價：\n"
                       + "\n".join(lines)
                       + "\n進場價＝trigger（盤中碰到就成交，一張 1,000 股）；收盤弱濾網（收盤≥開盤×0.998）未過不算進場，13:35 後再補確認結果。")
                if send_tg(state, msg, dedup_key=pm_key):
                    events.append(record_event(state, "premarket", {"date": today, "count": len(pending)}))

    # 2. R 進場確認（只在確認日跑）
    if today == cfg["confirm_date"]:
        for s in cfg["picks_signals"]:
            sid = s["stock_id"]
            key = f"picks:{sid}:{today}"
            if key in state.get("picks_eval", {}):
                continue
            # 同股持有中不重進（回測口徑）：已有未出場部位即跳過，不推 TG。
            held = positions.get(sid)
            if held is not None and not held.get("exited"):
                state.setdefault("picks_eval", {})[key] = {
                    "passed": False, "trigger": None, "reason": "stock_busy",
                    "open": None, "high": None, "last": None}
                log(f"R 確認跳過 {sid}：stock_busy（持有中不重進）")
                continue
            q = quotes.get(sid)
            if not q:
                continue
            passed, trigger, reason = r_evaluate(s["signal"], s["stop"],
                                                 q["open"], q["high"], q["price"],
                                                 strategy=s.get("strategy"))
            # trigger 更新：盤前推的是預估價（＝訊號價），開盤後開盤×1.003 高於
            # 訊號價時 trigger 上調，推一次更新價讓使用者改掛限價單。每檔每天只推
            # 一次；已盤中觸碰／已定案的不再更新。盤前已用實際 trigger 的不重推。
            if (trigger is not None and q.get("open") is not None
                    and reason not in ("open_le_stop", "open_gt_1028", "s2_gap_lo")):
                stored = state.get("premarket_triggers", {}).get(sid)
                upd_key = f"trigger-update:{sid}:{today}"
                sent_keys = state.setdefault("tg_sent_keys", {})
                if (stored is not None and round(trigger, 2) > round(stored, 2) + 0.005
                        and sent_keys.get(upd_key) != today
                        and key not in state.get("picks_intraday", {})
                        and key not in state.get("picks_eval", {})
                        and intraday_ok):
                    msg = (f"【選股 trigger 更新】{sid}（{tier_label(s.get('tier'))}）開盤 {q['open']}，trigger 由 {stored} 上調至 "
                           f"{trigger}，請把限價單改掛 {trigger}（停損 {s['stop']}）。")
                    if send_tg(state, msg, dedup_key=upd_key):
                        events.append(record_event(state, "trigger_update", {
                            "stock_id": sid, "signal": s["signal"], "trigger": trigger,
                            "prev_trigger": stored, "open": q["open"]}))
            # 開盤條件已過且高點碰到 trigger：reason 為 pass 或 close_below_trigger。
            # 開盤就決定跳過的（open_le_stop / open_gt_1028 / s2_gap_lo）立即定案，不推 TG。
            touched = reason in ("pass", "close_below_trigger")
            if reason in ("open_le_stop", "open_gt_1028", "s2_gap_lo"):
                state.setdefault("picks_eval", {})[key] = {
                    "passed": False, "trigger": trigger, "reason": reason,
                    "open": q["open"], "high": q["high"], "last": q["price"]}
                log(f"R 確認未通過 {sid}：{reason} trigger={trigger}")
                continue
            if final:
                state.setdefault("picks_eval", {})[key] = {
                    "passed": passed, "trigger": trigger, "reason": reason,
                    "open": q["open"], "high": q["high"], "last": q["price"]}
                intra = state.get("picks_intraday", {}).get(key)
                tg = r_exit_targets(trigger) if trigger else None
                if passed:
                    pos = new_r_position(trigger, s["stop"], today,
                                         ma5=s.get("ma5"),
                                         tier=s.get("tier"),
                                         stock_id=sid, strategy=s.get("strategy"))
                    # positions_ma 的 MA5（夜間刷新）優先於訊號日 MA5。
                    ma_map = cfg.get("positions_ma") or {}
                    if ma_map.get(sid, {}).get("ma5") is not None:
                        pos["ma5"] = ma_map[sid]["ma5"]
                        pos["ma5_asof"] = ma_map[sid].get("asof")
                    positions[sid] = pos
                    events.append(record_event(state, "picks_entry", {
                        "stock_id": sid, "signal": s["signal"], "trigger": trigger,
                        "tier": s.get("tier"),
                        "open": q["open"], "high": q["high"], "close": q["price"]}))
                    if intra:
                        msg = (f"【選股確認】{sid}（{tier_label(s.get('tier'))}）收盤 {q['price']} 通過弱收盤濾網，"
                               f"R 確認通過。進場價 {trigger}，停損 {s['stop']}，"
                               f"停利 {tg['tp1_price']}／{tg['tp2_price']}／{tg['tp3_price']}。")
                    else:
                        msg = (f"【選股確認】{sid}（{tier_label(s.get('tier'))}）收盤 {q['price']} 通過弱收盤濾網，"
                               f"R 確認通過。（盤中觸碰未及即時通知，隔日開盤再買）")
                    send_tg(state, msg, dedup_key=f"picks-confirm:{sid}:{today}")
                    events.append(record_event(state, "picks_confirm", {
                        "stock_id": sid, "signal": s["signal"], "trigger": trigger,
                        "open": q["open"], "high": q["high"], "close": q["price"],
                        "passed": True, "intraday_notified": bool(intra)}))
                    # 進場當日即以最終 K 跑 day 1 檢查（收盤跌破停損當日就出）。
                    bar = {"open": q["open"], "high": q["high"], "low": q["low"],
                           "close": q["price"], "ma5": pos.get("ma5")}
                    r1 = r_exit_check_day(1, bar, pos)
                    pos["last_day_bar_date"] = today
                    for e in r1["events"]:
                        _emit_r_exit_events(state, events, sid, pos, [e], today)
                elif intra:
                    msg = (f"【選股確認】{sid}（{tier_label(s.get('tier'))}）收盤 {q['price']} 未過弱收盤濾網，"
                           f"最終未通過。盤中已通知進場者請於隔日開盤出（進場 {trigger}）。")
                    send_tg(state, msg, dedup_key=f"picks-confirm:{sid}:{today}")
                    events.append(record_event(state, "picks_confirm", {
                        "stock_id": sid, "signal": s["signal"], "trigger": trigger,
                        "open": q["open"], "high": q["high"], "close": q["price"],
                        "passed": False, "intraday_notified": True}))
                    # 盤中已成交者持有部位，隔日開盤出（第 0 節處理）。
                    pos = new_r_position(trigger, s["stop"], today,
                                         ma5=s.get("ma5"),
                                         tier=s.get("tier"),
                                         stock_id=sid, strategy=s.get("strategy"))
                    pos["pending_weak_exit"] = True
                    positions[sid] = pos
                else:
                    log(f"R 確認未通過 {sid}：{reason} trigger={trigger}")
                continue
            if touched and intraday_ok:
                if key not in state.get("picks_intraday", {}):
                    # 首次觸碰驗槽位：已開 R 部位 ≥5 即跳過，不推 TG。
                    if len(open_r_positions(state)) >= MAX_CONCURRENT:
                        state.setdefault("picks_eval", {})[key] = {
                            "passed": False, "trigger": trigger, "reason": "slot_full",
                            "open": q["open"], "high": q["high"], "last": q["price"]}
                        log(f"R 確認跳過 {sid}：slot_full（已開 R 部位 ≥{MAX_CONCURRENT}）")
                        continue
                    state.setdefault("picks_intraday", {})[key] = {
                        "trigger": trigger, "open": q["open"], "high": q["high"],
                        "last": q["price"],
                        "time": t.strftime("%Y-%m-%d %H:%M:%S")}
                    msg = (f"【選股進場】{sid}（{tier_label(s.get('tier'))}）盤中碰到觸發價 {trigger}（訊號 "
                           f"{s['signal']}、開盤 {q['open']}、現價 {q['price']}、"
                           f"高點 {q['high']}），現在可以掛單買，進場價={trigger}"
                           f"（一張 1,000 股）。收盤弱濾網未過不算進場，"
                           f"13:35 後再補確認結果。")
                    send_tg(state, msg, dedup_key=key)
                    events.append(record_event(state, "picks_touch", {
                        "stock_id": sid, "signal": s["signal"], "trigger": trigger,
                        "open": q["open"], "high": q["high"], "last": q["price"]}))
            elif touched:
                log(f"R {sid} 盤中已碰 trigger {trigger}，已收盤，等 13:35 最終判定")
    # 3. 部位出場監控（每輪；pending_weak_exit 由第 0 節處理，不在此監控）
    for sid, pos in list(positions.items()):
        if pos.get("exited") or pos.get("pending_weak_exit"):
            continue
        q = quotes.get(sid)
        if not q:
            continue
        if pos.get("engine") == "R":
            day_num = trading_day_num(pos["entry_date"], today)
            pos["day_num"] = day_num
            if final:
                if pos.get("last_day_bar_date") == today:
                    continue
                bar = {"open": q["open"], "high": q["high"], "low": q["low"],
                       "close": q["price"], "ma5": pos.get("ma5")}
                r = r_exit_check_day(day_num, bar, pos)
                pos["last_day_bar_date"] = today
                pos["last_close"] = q["price"]
                _emit_r_exit_events(state, events, sid, pos, r["events"], today)
            elif intraday_ok:
                open_checked = pos.get("open_checked_date") == today
                r = r_exit_check_live(pos, q["price"], q["high"], q["low"],
                                      q.get("open"), open_checked)
                if q.get("open") is not None:
                    pos["open_checked_date"] = today
                _emit_r_exit_events(state, events, sid, pos, r["events"], today)
        elif pos.get("engine") == "C2":
            # Legacy C2：盤中 c2_check_live、收盤 c2_check_bar（含 MA20 線）。
            day_num = trading_day_num(pos["entry_date"], today)
            pos["day_num"] = day_num
            peak = pos.get("peak_high", pos["entry"])
            if final:
                if pos.get("last_day_bar_date") == today:
                    continue
                bar = {"open": q["open"], "high": q["high"], "low": q["low"],
                       "close": q["price"], "ma20": pos.get("ma20")}
                r = c2_check_bar(day_num, bar, pos["entry"], pos["hard_stop"], peak)
                pos["peak_high"] = r["peak_high"]
                pos["last_day_bar_date"] = today
                if r["exited"]:
                    pos["exited"] = True
                    pos["exit_reason"] = r["reason"]
                    pos["exit_price"] = r["exit_price"]
                    pos["exit_date"] = today
                    reason_cn = C2_EXIT_REASON_CN.get(r["reason"], r["reason"])
                    msg = (f"【選股出場】{sid}（C2 舊部位）{reason_cn}，出場價 "
                           f"{r['exit_price']}（進場 {pos['entry']}）。")
                    send_tg(state, msg, dedup_key=f"legacy-exit:{sid}:{today}")
                    events.append(record_event(state, "legacy_exit", {
                        "stock_id": sid, "reason": r["reason"],
                        "exit_price": r["exit_price"], "entry": pos["entry"]}))
            elif intraday_ok:
                trig, reason, new_peak, trail = c2_check_live(
                    pos["entry"], pos["hard_stop"], peak, q["price"], q["high"])
                pos["peak_high"] = new_peak
                if trig:
                    pos["exited"] = True
                    pos["exit_reason"] = reason
                    pos["exit_price"] = q["price"]
                    pos["exit_date"] = today
                    reason_cn = ("技術停損" if reason == "tech_stop" else "回吐 20% 移動停損")
                    trail_txt = f"{trail}" if trail is not None else "未啟動"
                    msg = (f"【選股出場】{sid}（C2 舊部位）{reason_cn}，現價 "
                           f"{q['price']}（停損 {pos['hard_stop']}、移動停損 {trail_txt}、"
                           f"進場 {pos['entry']}）。")
                    send_tg(state, msg, dedup_key=f"legacy-exit:{sid}:{today}")
                    events.append(record_event(state, "legacy_exit", {
                        "stock_id": sid, "reason": reason,
                        "exit_price": q["price"], "entry": pos["entry"]}))
    return events


def _emit_r_exit_events(state, events, sid, pos, ev_list, today):
    """把 R 出場檢查的事件翻成 TG＋記帳。TP 為部分出場（不結清部位），
    exit 為最終出場（結清）。"""
    for e in ev_list:
        if e["kind"] in ("tp1", "tp2", "tp3"):
            pct = {"tp1": 25, "tp2": 35, "tp3": 20}[e["kind"]]
            msg = (f"【選股停利】{sid}（{tier_label(pos.get('tier'))}）碰到 {e['kind'].upper()} {e['price']}，賣 {pct}%"
                   f"（剩 {round(pos['rem'] * 100)}%）；停損線上移至 "
                   f"{pos['active_hard_floor']}（進場 {pos['entry']}）。")
            send_tg(state, msg, dedup_key=f"r-tp:{sid}:{e['kind']}:{today}")
            events.append(record_event(state, "r_tp", {
                "stock_id": sid, "level": e["kind"], "price": e["price"],
                "reduce": e["reduce"], "rem": pos["rem"],
                "entry": pos["entry"]}))
        elif e["kind"] == "exit":
            reason_cn = R_EXIT_REASON_CN.get(e["reason"], e["reason"])
            msg = (f"【選股出場】{sid}（{tier_label(pos.get('tier'))}）{reason_cn}，出場價 "
                   f"{e['price']}（進場 {pos['entry']}）。")
            send_tg(state, msg, dedup_key=f"r-exit:{sid}:{today}")
            events.append(record_event(state, "r_exit", {
                "stock_id": sid, "reason": e["reason"],
                "exit_price": e["price"], "entry": pos["entry"],
                "tier": pos.get("tier")}))


def selftest():
    """固定假資料驗觸發邏輯：不碰網路、不推 TG、不寫 state。"""
    fails = []

    def check(name, got, want):
        ok = got == want
        print(f"{'PASS' if ok else 'FAIL'} {name}: got={got} want={want}")
        if not ok:
            fails.append(name)

    # 1. R 進場：通過／高點不到／弱收盤未過／開盤破停損／開盤超 1.028／無價。
    #    11-11 實例：3147 開 351／高 362／收 356 → 通過，trigger 352.05；
    #    6112 開 56.1／高 58.5／收 58.0 → 通過，trigger 57.0；
    #    5230 開 33.9 → open_gt_1028；6757 R 口徑通過（弱濾網只看收盤 vs 開盤）。
    check("r_pass_3147", r_evaluate(351.0, 342.22, 351.0, 362.0, 356.0),
          (True, 352.05, "pass"))
    check("r_pass_6112", r_evaluate(57.0, 55.57, 56.1, 58.5, 58.0),
          (True, 57.0, "pass"))
    check("r_high_miss", r_evaluate(351.0, 342.22, 352.0, 352.5, 352.5)[0], False)
    check("r_weak_close", r_evaluate(351.0, 342.22, 352.0, 356.0, 350.0)[2],
          "close_below_trigger")
    check("r_6757_passes_under_r", r_evaluate(59.3, 57.82, 58.1, 59.7, 59.0)[0], True)
    check("r_open_stop", r_evaluate(351.0, 342.22, 340.0, 345.0, 345.0)[2], "open_le_stop")
    check("r_open_high_5230", r_evaluate(30.85, 30.08, 33.9, 33.9, 33.9)[2], "open_gt_1028")
    check("r_limit_up_covered", r_evaluate(351.0, 342.22, 390.0, 390.0, 390.0)[2],
          "open_gt_1028")
    check("r_no_price", r_evaluate(351.0, 342.22, None, 356.0, 355.0)[2], "no_price")
    # 2. R 出場（引擎層）：TP1 後 trail_close、hard_stop_day1。
    p = new_r_position(100.0, 97.5, "2026-11-13", stock_id="9999")
    r = r_exit_check_day(2, {"open": 101, "high": 107, "low": 100, "close": 106,
                             "ma5": 100}, p)
    check("r_exit_tp1", [e["kind"] for e in r["events"]], ["tp1"])
    r = r_exit_check_day(3, {"open": 105, "high": 105, "low": 102, "close": 102.0,
                             "ma5": 102}, p)
    check("r_exit_trail_close", (r["exited"], p["exit_reason"]), (True, "trail_close"))
    p = new_r_position(100.0, 97.5, "2026-11-13", stock_id="9999")
    r = r_exit_check_day(1, {"open": 100, "high": 101, "low": 96, "close": 96,
                             "ma5": 99}, p)
    check("r_exit_day1_stop", (r["exited"], p["exit_reason"]), (True, "hard_stop_day1"))
    # 3. Legacy 回填：兩檔皆已出場（hard_stop，11-12），冪等。
    _st = {"picks_eval": {}, "positions": {}, "legacy_seeded": False,
           "last_poll": None, "polls": 0, "tg_sent": 0}
    evs = migrate_legacy_positions(_st)
    check("legacy_seed_count", len(evs), 2)
    check("legacy_3147_exited", (_st["positions"]["3147"]["exited"],
                                 _st["positions"]["3147"]["exit_reason"],
                                 _st["positions"]["3147"]["exit_price"]),
          (True, "hard_stop", 342.22))
    check("legacy_6112_exited", (_st["positions"]["6112"]["exited"],
                                 _st["positions"]["6112"]["exit_reason"],
                                 _st["positions"]["6112"]["exit_price"]),
          (True, "hard_stop", 55.57))
    check("legacy_seed_idempotent", migrate_legacy_positions(_st), [])
    # 4. MIS 解析：trade.z 優先，top-level z 為 "-" 時不拿來當價
    r = parse_mis_item({"c": "0050", "z": "-", "o": "99.55", "h": "100.50", "l": "97.80",
                        "trade": {"z": "99.70", "o": "99.55", "h": "100.50", "l": "97.80"}})
    check("mis_trade_z", r["price"], 99.70)
    r2 = parse_mis_item({"c": "0050", "z": "-", "o": None, "h": None, "l": None})
    check("mis_no_price", r2["price"], None)

    # 5. 兩段式 R 通知：盤中碰到即推、收盤只補確認結果；弱收盤未過隔日開盤出。
    #    用假時間＋假 TG／假記帳樁替換，不碰網路、不推真 TG、不寫真 state。
    from datetime import datetime as _dt
    _sent = []  # (dedup_key, msg)

    def _fake_send_tg(st, msg, dedup_key=None):
        if dedup_key:
            sent = st.setdefault("tg_sent_keys", {})
            if sent.get(dedup_key) == "2026-11-12":
                return False
            sent[dedup_key] = "2026-11-12"
        _sent.append((dedup_key, msg))
        st["tg_sent"] = st.get("tg_sent", 0) + 1
        return True

    def _fake_record_event(st, kind, payload):
        return {"kind": kind, **payload}

    def _new_state():
        return {"picks_eval": {}, "picks_intraday": {}, "positions": {},
                "legacy_seeded": True, "etf": {"peak": None, "exited": False,
                "exit_reason": None, "exit_price": None, "exit_time": None},
                "last_poll": None, "polls": 0, "tg_sent": 0}

    _cfg = {"picks_signals": [
                {"stock_id": "3147", "signal": 351.0, "stop": 342.22,
                 "tier": "G", "strategy": "S2_量增突破", "ma5": 340.0},
                {"stock_id": "6112", "signal": 57.0, "stop": 55.57,
                 "tier": "S", "strategy": "S2_量增突破", "ma5": 55.0}],
            "confirm_date": "2026-11-12", "positions_ma": {}}
    _t10 = _dt(2026, 11, 12, 10, 0, tzinfo=TAIPEI)
    _t1005 = _dt(2026, 11, 12, 10, 5, tzinfo=TAIPEI)
    _t1335 = _dt(2026, 11, 12, 13, 35, tzinfo=TAIPEI)
    _t_next_0850 = _dt(2026, 11, 13, 8, 50, tzinfo=TAIPEI)
    _orig_send, _orig_rec, _orig_log = send_tg, record_event, log
    try:
        globals()["send_tg"] = _fake_send_tg
        globals()["record_event"] = _fake_record_event
        globals()["log"] = lambda *a, **k: None
        # A. 碰到後收盤站住：盤中推進場，收盤記 picks_entry＋補通過確認＋建部位。
        _s = _new_state()
        _q = {"3147": {"open": 351.0, "high": 362.0, "low": 350.0, "price": 356.0}}
        check("two_stage_touch", [e["kind"] for e in run_once(_cfg, _s, _q, _t10)],
              ["picks_touch"])
        check("two_stage_touch_tg", [k for k, _ in _sent], ["picks:3147:2026-11-12"])
        check("two_stage_no_dup", run_once(_cfg, _s, _q, _t1005), [])
        check("two_stage_pass_final",
              [e["kind"] for e in run_once(_cfg, _s, _q, _t1335)],
              ["picks_entry", "picks_confirm"])
        check("two_stage_pass_tg",
              [k for k, _ in _sent],
              ["picks:3147:2026-11-12", "picks-confirm:3147:2026-11-12"])
        check("two_stage_position_created",
              (_s["positions"]["3147"]["engine"], _s["positions"]["3147"]["entry"],
               _s["positions"]["3147"]["tier"]),
              ("R", 352.05, "G"))
        # B. 碰到後收盤弱濾網未過：盤中推進場，收盤補未通過確認＋建 pending_weak_exit，
        #    隔日 08:50 開盤出 TG。
        _s = _new_state()
        _sent.clear()
        _q = {"3147": {"open": 351.0, "high": 362.0, "low": 350.0, "price": 350.0}}
        check("two_stage_weak_touch", [e["kind"] for e in run_once(_cfg, _s, _q, _t10)],
              ["picks_touch"])
        check("two_stage_weak_final",
              [e["kind"] for e in run_once(_cfg, _s, _q, _t1335)],
              ["picks_confirm"])
        check("two_stage_weak_tg",
              [k for k, _ in _sent],
              ["picks:3147:2026-11-12", "picks-confirm:3147:2026-11-12"])
        check("two_stage_weak_pending", _s["positions"]["3147"]["pending_weak_exit"], True)
        _q2 = {"3147": {"open": 349.0, "high": 350.0, "low": 348.0, "price": 349.5}}
        check("two_stage_weak_next_open",
              [e["kind"] for e in run_once(_cfg, _s, _q2, _t_next_0850)],
              ["weak_close_exit"])
        check("two_stage_weak_next_open_tg",
              [k for k, _ in _sent],
              ["picks:3147:2026-11-12", "picks-confirm:3147:2026-11-12",
               "weak-exit:3147:2026-11-13"])
        # C. 從沒碰到：盤中不推，收盤定案不推。
        _s = _new_state()
        _sent.clear()
        _q = {"6112": {"open": 56.1, "high": 56.5, "low": 56.0, "price": 56.5}}
        check("two_stage_no_touch", run_once(_cfg, _s, _q, _t10), [])
        check("two_stage_no_touch_final", run_once(_cfg, _s, _q, _t1335), [])
        check("two_stage_no_touch_tg", _sent, [])
        # D. 開盤超 1.028：立即定案，不推。
        _s = _new_state()
        _sent.clear()
        _q = {"3147": {"open": 370.0, "high": 370.0, "low": 369.0, "price": 370.0}}
        check("two_stage_open_high", run_once(_cfg, _s, _q, _t10), [])
        check("two_stage_open_high_tg", _sent, [])
        check("two_stage_open_high_eval",
              _s["picks_eval"]["picks:3147:2026-11-12"]["reason"], "open_gt_1028")
        # E. 槽位滿了：已有 5 個 R 部位，第 6 檔觸碰即跳過，不推 TG。
        _s = _new_state()
        _sent.clear()
        for i in range(5):
            _s["positions"][f"900{i}"] = new_r_position(
                100.0, 97.5, "2026-11-11", stock_id=f"900{i}")
        _q = {"3147": {"open": 351.0, "high": 362.0, "low": 350.0, "price": 356.0}}
        check("slot_full_skip", run_once(_cfg, _s, _q, _t10), [])
        check("slot_full_tg", _sent, [])
        check("slot_full_eval",
              _s["picks_eval"]["picks:3147:2026-11-12"]["reason"], "slot_full")
        # F. R 部位出場監控：day 2 盤中碰 TP1 推停利，次日收盤 trail_close 推出場。
        _s = _new_state()
        _sent.clear()
        _s["positions"]["3147"] = new_r_position(352.05, 342.22, "2026-11-12",
                                                 stock_id="3147", tier="G")
        _s["positions"]["3147"]["day_num"] = 2
        _q = {"3147": {"open": 353.0, "high": 374.0, "low": 352.0, "price": 370.0}}
        check("r_exit_tp1_live", [e["kind"] for e in run_once(_cfg, _s, _q, _t10)],
              ["r_tp"])
        check("r_exit_tp1_tg", [k for k, _ in _sent], ["r-tp:3147:tp1:2026-11-12"])
        check("r_exit_stock_busy",
              _s["picks_eval"]["picks:3147:2026-11-12"]["reason"], "stock_busy")
        _t_next_1335 = _dt(2026, 11, 13, 13, 35, tzinfo=TAIPEI)
        _q2 = {"3147": {"open": 370.0, "high": 371.0, "low": 360.0, "price": 360.0}}
        evs = run_once(_cfg, _s, _q2, _t_next_1335)
        check("r_exit_trail_close", [e["kind"] for e in evs], ["r_exit"])
        check("r_exit_trail_close_reason",
              _s["positions"]["3147"]["exit_reason"], "trail_close")
        # G. C2 legacy 監控：合成一個未出場舊部位，盤中回吐觸發即推 TG。
        _s = _new_state()
        _sent.clear()
        _s["positions"]["9999"] = {
            "engine": "C2", "stock_id": "9999", "strategy": "S2_量增突破",
            "tier": None, "entry": 100.0, "hard_stop": 97.5,
            "entry_date": "2026-11-11", "day_num": 2, "peak_high": 110.0,
            "ma20": 99.0, "exited": False, "exit_reason": None,
            "exit_price": None, "exit_date": None}
        _q = {"9999": {"open": 105.0, "high": 106.0, "low": 104.0, "price": 104.0}}
        check("legacy_live_trail", [e["kind"] for e in run_once(_cfg, _s, _q, _t10)],
              ["legacy_exit"])
        check("legacy_live_trail_tg",
              [k for k, _ in _sent], ["legacy-exit:9999:2026-11-12"])

        # H. 盤前掛單提醒：08:50 第一輪推一次，列 trigger 預估價與停損價；
        #    開盤後 trigger 上調推一次更新價；已推過不重推。
        _s = _new_state()
        _sent.clear()
        _t0850 = _dt(2026, 11, 12, 8, 50, tzinfo=TAIPEI)
        _q = {}
        evs = run_once(_cfg, _s, _q, _t0850)
        check("premarket_sent", [e["kind"] for e in evs], ["premarket"])
        check("premarket_tg", [k for k, _ in _sent], ["premarket:2026-11-12"])
        check("premarket_msg_has_trigger",
              "3147" in _sent[0][1] and "351.0" in _sent[0][1], True)
        check("premarket_msg_has_tier",
              "金選" in _sent[0][1] and "銀選" in _sent[0][1], True)
        check("premarket_no_dup", run_once(_cfg, _s, _q, _t0850), [])
        check("premarket_stored", _s["premarket_triggers"], {"3147": 351.0, "6112": 57.0})
        # 開盤後 trigger 上調（開盤 355 → trigger 356.07）推一次更新價。
        _q = {"3147": {"open": 355.0, "high": 357.0, "low": 354.0, "price": 356.5}}
        evs = run_once(_cfg, _s, _q, _t10)
        kinds = [e["kind"] for e in evs]
        check("trigger_update_event", "trigger_update" in kinds, True)
        check("trigger_update_tg",
              [k for k, _ in _sent],
              ["premarket:2026-11-12", "trigger-update:3147:2026-11-12",
               "picks:3147:2026-11-12"])
        # I. positions_ma 合併：只更新未出場部位、有值才覆寫。
        _s = _new_state()
        _s["positions"]["3147"] = new_r_position(352.05, 342.22, "2026-11-12",
                                                 stock_id="3147", tier="G")
        _s["positions"]["3147"]["ma5"] = 320.0
        _s["positions"]["6112"] = new_r_position(57.0, 55.57, "2026-11-11",
                                                 stock_id="6112", tier="S")
        _s["positions"]["6112"]["exited"] = True
        _s["positions"]["6112"]["ma5"] = 50.0
        _cfg2 = dict(_cfg)
        _cfg2["positions_ma"] = {
            "3147": {"ma5": 328.6, "ma20": 309.27, "asof": "2026-11-12"},
            "6112": {"ma5": 54.76, "ma20": 49.95, "asof": "2026-11-12"},
            "9999": {"ma5": 100.0, "ma20": 99.0, "asof": "2026-11-12"}}
        check("ma_merge_count", merge_positions_ma(_s, _cfg2), 1)
        check("ma_merge_open", _s["positions"]["3147"]["ma5"], 328.6)
        check("ma_merge_exited_untouched", _s["positions"]["6112"]["ma5"], 50.0)

        # J. in_window（2026-11-12 方案 a：非時段睡眠＋寫心跳，不得退出）
        from datetime import datetime as _dt
        _TZ = timezone(timedelta(hours=8))
        check("window_fri_0850", in_window(_dt(2026, 11, 13, 8, 50, tzinfo=_TZ)), True)
        check("window_fri_1345", in_window(_dt(2026, 11, 13, 13, 45, tzinfo=_TZ)), True)
        check("window_fri_0849", in_window(_dt(2026, 11, 13, 8, 49, tzinfo=_TZ)), False)
        check("window_fri_1346", in_window(_dt(2026, 11, 13, 13, 46, tzinfo=_TZ)), False)
        check("window_fri_2355", in_window(_dt(2026, 11, 13, 23, 55, tzinfo=_TZ)), False)
        check("window_sat", in_window(_dt(2026, 11, 14, 10, 0, tzinfo=_TZ)), False)
    finally:
        globals()["send_tg"] = _orig_send
        globals()["record_event"] = _orig_rec
        globals()["log"] = _orig_log
    print(f"\nSELFTEST {'ALL PASS' if not fails else 'FAIL: ' + ', '.join(fails)}")
    if fails:
        sys.exit(1)


def main():
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true", help="只跑一輪就結束（預設常駐輪詢）")
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args()
    if args.selftest:
        selftest()
        return
    if not CONFIG_FILE.exists():
        print(f"找不到 {CONFIG_FILE}，請先跑 refresh_config.py --apply --picks-only")
        sys.exit(2)
    cfg = load_config()
    if cfg.get("etf0050") is not None:
        print("警告：config 仍有 etf0050，R 家族不應有 0050 腿，忽略該欄位")
    state = load_state()
    for ev in migrate_legacy_positions(state):
        record_event(state, "legacy_exit_seed", ev)
    save_state(state)
    heartbeat(state)  # 啟動即寫一次心跳（重啟驗證／看門狗認 pid 用）
    # 非時段等待（2026-11-12 決定，方案 a）：不得直接退出，否則 systemd
    # Restart=always 會每 10 秒重生一次（23:45 看門狗見 NRestarts=16）。
    # 舊版行為即睡眠＋寫心跳（60 秒一次，遠小於看門 600 秒門檻），
    # Restart=always 與現行看門規則皆不變。--once 在非時段仍直接結束。
    while True:
        while not in_window(now()):
            log("不在輪詢時段（週一至週五 08:50-13:45），等待開盤…")
            heartbeat(state)
            if args.once:
                return
            time.sleep(60)
        while True:
            t = now()
            if not in_window(t):
                log("已出輪詢時段，等待下一交易日…")
                break
            st = load_state()
            codes = set()
            for s in cfg.get("picks_signals", []):
                codes.add(s["stock_id"])
            for sid in st.get("positions", {}):
                if not st["positions"][sid].get("exited"):
                    codes.add(sid)
            try:
                quotes = fetch_quotes(sorted(codes)) if codes else {}
            except Exception as e:
                log(f"抓價失敗：{e}")
                quotes = {}
            log(f"輪詢 quotes={len(quotes)}/{len(codes)}")
            try:
                evs = run_once(cfg, st, quotes)
            except Exception as e:
                log(f"run_once 失敗：{e}")
                evs = []
            st["polls"] = st.get("polls", 0) + 1
            st["last_poll"] = now().strftime("%Y-%m-%d %H:%M:%S")
            save_state(st)
            heartbeat(st)
            if evs:
                log(f"本輪觸發 {len(evs)} 件：{[e.get('kind') for e in evs]}")
            if args.once:
                return
            time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
