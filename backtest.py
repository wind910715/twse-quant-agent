"""
backtest.py v2 — 與實盤共用 strategy_core 的回測

v1 -> v2 修正 (2026-10-23):
1. 策略邏輯不再自己複製一份: 直接呼叫 strategy_core.evaluate_candidate(df.iloc[:i+1]),
   與 screener.py 完全同一函數。大盤濾網也共用 market_regime_ok()。
2. 法人濾網誠實揭露: 無歷史法人資料, 以 require_chip=False 執行,
   summary 標記 chip_filter_applied=False, 每筆標記 chip_unverified。
3. 組合層級約束: 同時持倉上限 MAX_CONCURRENT_POSITIONS (5 檔), 同一檔股票持倉期間不重複進場,
   同日同股多策略只取第一個。v1 是每筆都以 35% 資金獨立複利, 等於無限槓桿。
   v2 每筆權重 = 1/5 = 20%。
4. 成本逐段計 (strategy_core.simulate_exit): 分批賣出每一筆都扣賣出成本, 不再只扣固定 0.5%。
5. 未走完持有期就遇到資料結尾的交易標記 censored 並剔除, 不再用最後收盤假裝已實現。
6. 揭露限制: universe 仍為「目前」成分/熱門股 (point-in-time 名單未取得),
   summary 明確標記 universe_point_in_time=False, 數字仍有倖存者偏誤, 僅供相對比較。
7. 期間切分: 依進場日筆數切前/後半段分別統計, 讓過度最佳化至少在後半段現形。
"""
import os
import json
import datetime
import requests
import pandas as pd
import yfinance as yf

from screener import build_dynamic_index_universe
from strategy_core import (
    CONFIG, STRATEGY_NAMES as ALL_STRATEGIES, prepare_indicators,
    evaluate_candidate, market_regime_ok, simulate_exit,
    compute_rs_panels, apply_rs_mount, apply_s2_vol_filter, s2_gap_ok,
)

# 2026-12-12 V5b live 修復 §2：V5b 凍結濾網（RS 掛載表 A＋S2 量能＋S2 Gap）
# 以環境變數閘門控制，預設關閉、main 行為與修復前完全相同；
# 重現 V5b Base（n=715）時設 V5B_FILTERS=1 BACKTEST_START=2016-01-01。
V5B_FILTERS = os.environ.get("V5B_FILTERS", "0") == "1"
BACKTEST_START = os.environ.get("BACKTEST_START", "2020-01-01")

BACKTEST_FILE = "latest_backtest.json"
# 報表層策略名單 (v3.6 更名後 SSOT 已列齊 S0/S1/S2，本名單即 SSOT 本身；
# 2026-10-24 報表修正的 append hack 已不再需要：當時 SSOT 只列 S0/S3，
# evaluate_candidate 自 v3.4 起也產出 BRK20 訊號，導致 TG 細項漏列該支。
# v3.6 起 SSOT 直接列出三支，細項缺口一併補上。)
REPORT_STRATEGIES = ALL_STRATEGIES
MAX_CONCURRENT = CONFIG["MAX_CONCURRENT_POSITIONS"]
SLOT_WEIGHT = 1.0 / MAX_CONCURRENT  # 每筆占組合 20%
VARIANT_NAME = "V5-Gap35Risk"  # 2026-12-15 V5 三組變體同批對照（註冊檔 V5_VARIANTS_REGISTRATION_2026-12-15.md）
IS_END = "2022-07-26"  # IS/OOS 切分寫死：IS 2016-01-01~2022-07-26，OOS 2022-07-27 起


def summarize_rows(rows: list) -> dict:
    if not rows:
        return {"trades": 0, "win_rate": 0.0, "avg_return_pct": 0.0}
    wins = sum(r["win"] for r in rows)
    return {
        "trades": len(rows),
        "win_rate": round(wins / len(rows) * 100, 1),
        "avg_return_pct": round(sum(r["net_return_pct"] for r in rows) / len(rows), 2),
    }


def segment_stats(rows: list, years: float) -> dict:
    """分段統計（全窗/IS/OOS/OOS 後半）：筆數/勝率/平均/RR/累計/MDD/年均密度。
    累計與 MDD 以段內 port_impact（net_return_pct*SLOT_WEIGHT*scale）複利計算。"""
    if not rows:
        return {"trades": 0, "win_rate": 0.0, "avg_return_pct": 0.0, "rr_ratio": 0.0,
                "cum_return_pct": 0.0, "mdd_pct": 0.0, "trades_per_year": 0.0}
    wins = [r["net_return_pct"] for r in rows if r["net_return_pct"] > 0]
    losses = [r["net_return_pct"] for r in rows if r["net_return_pct"] <= 0]
    avg_win = sum(wins) / len(wins) if wins else 0.0
    avg_loss = abs(sum(losses) / len(losses)) if losses else 1.0
    eq, peak, mdd = 100.0, 100.0, 0.0
    for r in rows:
        eq *= (1.0 + r["port_impact"] / 100.0)
        peak = max(peak, eq)
        mdd = min(mdd, (eq - peak) / peak * 100.0)
    return {
        "trades": len(rows),
        "win_rate": round(sum(r["win"] for r in rows) / len(rows) * 100, 1),
        "avg_return_pct": round(sum(r["net_return_pct"] for r in rows) / len(rows), 2),
        "rr_ratio": round(avg_win / max(avg_loss, 0.1), 2),
        "cum_return_pct": round(eq - 100.0, 2),
        "mdd_pct": round(mdd, 2),
        "trades_per_year": round(len(rows) / years, 2) if years > 0 else 0.0,
    }


def run_portfolio_backtest() -> dict:
    universe = build_dynamic_index_universe()
    sample_items = list(universe.items())[:220]
    tickers = ["0050.TW", "^TWII"] + [f"{sid}{sfx}" for sid, (_, sfx) in sample_items]
    data = yf.download(tickers, start=BACKTEST_START, group_by="ticker", threads=True, progress=False)

    bench_df = None
    if "0050.TW" in data.columns.get_level_values(0):
        bench_df = data["0050.TW"].dropna(subset=["Close"]).copy()
        bench_df["B_MA20"] = bench_df["Close"].rolling(20).mean()
        bench_df["B_RET20"] = bench_df["Close"].pct_change(20)

    twii_series = None
    if "^TWII" in data.columns.get_level_values(0):
        twii_series = data["^TWII"]["Close"].dropna()
        if twii_series.empty:
            twii_series = None

    trades = []
    shadow_trades = []  # v3: 同日同股的次要策略訊號也做影子模擬統計 (不占組合資金), 避免次要訊號被優先序吞掉而看不見表現
    censored_count = 0
    skipped_portfolio_full = 0
    skipped_stock_busy = 0
    skipped_rs_mount = 0   # V5B_FILTERS 診斷計數（關閉時恆 0）
    skipped_s2_vol = 0
    skipped_s2_open = 0
    variant_counters = {"gap35_scaled_trades": 0, "gap35_scale_min": None,
                        "gap35_scale_mean": None, "gap_limit_orders": 0,
                        "gap_limit_filled": 0, "gap_limit_unfilled": 0}
    _gap35_scales = []
    open_positions = []  # [{stock_id, entry_date, exit_date}]

    # ---- 2026-11-14 日曆併發修復（使用者核准併進 live）----
    # 原版逐檔外圈迴圈的漏洞：處理某檔時，尚未處理到的其他檔、進場日較早的部位
    # 不在 open_positions 內，overlap 判定少算，組合可超持 MAX_CONCURRENT。
    # 修法：先逐檔收集全部候選（訊號評估＋隔日進場確認），再按進場日升序、
    # 同日按 universe 順序依序分配。進出場、停損、sizing、大盤閘門、universe、
    # 成本、期間全部不動。不含 RS 排序（V2b 歸因：排序無功，此路不追）；
    # 起算日維持 2020（live 口徑，不改 V 系列 2016 測試口徑）。
    per_stock = {}
    for u_idx, (sid, (sname, sfx)) in enumerate(sample_items):
        t_sym = f"{sid}{sfx}"
        if t_sym not in data.columns.get_level_values(0):
            continue
        df_raw = data[t_sym].dropna(subset=["Close", "High", "Low", "Open", "Volume"]).copy()
        if len(df_raw) < 110:
            continue
        df = prepare_indicators(df_raw)
        per_stock[sid] = {"u_idx": u_idx, "sname": sname, "sfx": sfx,
                          "df_raw": df_raw, "df": df}

    # V5b：RS 面板（年+季百分位，只用訊號日以前收盤價，無前視）
    rs_year = rs_quarter = None
    if V5B_FILTERS:
        stock_syms = [f"{sid}{sfx}" for sid, (_, sfx) in sample_items]
        try:
            close_m = data.xs("Close", level=1, axis=1)
            close_m = close_m[[c for c in stock_syms if c in close_m.columns]]
        except Exception as e:
            raise RuntimeError(f"V5B: 無法建立 RS 收盤價面板: {e}")
        if close_m.empty:
            raise RuntimeError("V5B: RS 收盤價面板為空")
        rs_year, rs_quarter = compute_rs_panels(close_m)

    # 收集階段：只做訊號評估＋隔日進場確認；槽位／忙碌判定留待分配階段依序判定
    cands_by_entry = {}
    for sid, st in per_stock.items():
        df_raw = st["df_raw"]
        df = st["df"]
        start_idx = 60
        end_idx = len(df) - 2  # 至少要有隔日 K 做進場確認

        for i in range(start_idx, end_idx):
            dt_idx = df.index[i]
            if bench_df is None or dt_idx not in bench_df.index:
                continue
            b_row = bench_df.loc[dt_idx]
            if pd.isna(b_row["B_MA20"]) or pd.isna(b_row["B_RET20"]):
                continue
            cur_close = float(df["Close"].iloc[i])
            stock_ret20 = (cur_close - float(df["Close"].iloc[i - 20])) / float(df["Close"].iloc[i - 20])
            m_ok = market_regime_ok(float(b_row["Close"]), float(b_row["B_MA20"]), stock_ret20)
            bench_ret20 = float(b_row["B_RET20"])

            # 與實盤同一函數; 切片只到訊號日, 無未來資料
            sigs = evaluate_candidate(df_raw.iloc[:i + 1], sid, st["sname"], st["sfx"],
                                      chip_info=None, bench_ret_20d=bench_ret20,
                                      market_ok=m_ok, require_chip=False, bench_series=twii_series)
            if V5B_FILTERS and sigs:
                # V5b 凍結順序：先 RS 掛載、再 S2 量能（同 variant 分支）
                n_sigs = len(sigs)
                sigs = apply_rs_mount(sigs, rs_year, rs_quarter, dt_idx,
                                      f"{sid}{st['sfx']}")
                skipped_rs_mount += n_sigs - len(sigs)
                sigs, s2_vol_skipped = apply_s2_vol_filter(sigs, df_raw, i)
                skipped_s2_vol += s2_vol_skipped
            if not sigs:
                continue
            sig = sigs[0]  # 同日同股多策略只取優先序第一個, 不重複曝險
            signal_close = sig["entry_price"]
            stop_p = sig["hard_stop"]

            # 隔日進場確認 (與原版相同規則, 保留)
            next_bar = df.iloc[i + 1]
            n_open = float(next_bar["Open"])
            n_high = float(next_bar["High"])
            n_close = float(next_bar["Close"])
            # V5-Gap35Risk（2026-12-15 註冊凍結）：跳空上限 +2.8%→+3.5%＋固定風險縮倉。
            # 縮倉 scale=(trigger_ref-hard_stop)/(entry_price-hard_stop) 夾 [0.5,1.0]，
            # trigger_ref=開盤恰在 +2.8% 上限時的原 trigger（原風險水準），
            # entry_price=實際 trigger_buy。僅跳空 (+2.8%,+3.5%] 進場適用。
            if n_open > signal_close * 1.035 or n_open <= stop_p:
                continue
            if V5B_FILTERS and not s2_gap_ok(sig["strategy"], signal_close, n_open):
                skipped_s2_open += 1
                continue
            trigger_buy = round(max(signal_close, n_open * 1.003), 2)
            if n_high < trigger_buy or n_close < n_open * 0.998:
                continue
            cand_scale = 1.0
            if n_open > signal_close * 1.028:
                trigger_ref = round(max(signal_close, signal_close * 1.028 * 1.003), 2)
                denom = trigger_buy - stop_p
                cand_scale = (trigger_ref - stop_p) / denom if denom > 0 else 0.5
                cand_scale = min(1.0, max(0.5, cand_scale))
                _gap35_scales.append(cand_scale)

            entry_date = df.index[i + 1]
            cands_by_entry.setdefault(entry_date, []).append({
                "stock_id": sid, "u_idx": st["u_idx"],
                "sigs": sigs, "sig": sig, "signal_date": dt_idx,
                "entry_date": entry_date, "entry_idx": i + 1,
                "trigger_buy": trigger_buy, "stop_p": stop_p,
                "n_open": n_open, "n_high": n_high, "n_close": n_close,
                "n_low": float(next_bar["Low"]), "scale": cand_scale,
                "df": df,
            })

    # 分配階段：按進場日升序；同日候選按 universe 順序依序填槽
    for entry_date in sorted(cands_by_entry.keys()):
        day_cands = sorted(cands_by_entry[entry_date], key=lambda c: c["u_idx"])
        for cand in day_cands:
            sid = cand["stock_id"]
            sig = cand["sig"]
            df = cand["df"]
            # 組合約束: 同股未出場不重進; 同時持倉未滿才進（與原版相同）
            overlapping = [p for p in open_positions if p["entry_date"] <= entry_date < p["exit_date"]]
            if any(p["stock_id"] == sid for p in overlapping):
                skipped_stock_busy += 1
                continue
            if len(overlapping) >= MAX_CONCURRENT:
                skipped_portfolio_full += 1
                continue

            result = simulate_exit(df, cand["entry_idx"], cand["trigger_buy"], cand["stop_p"])
            if result["censored"]:
                censored_count += 1
                continue
            exit_date = df.index[result["exit_idx"]]
            trades.append({
                "stock_id": sid,
                "strategy": sig["strategy"],
                "entry_date": entry_date.strftime("%Y-%m-%d"),
                "exit_date": exit_date.strftime("%Y-%m-%d"),
                "exit_reason": result["exit_reason"],
                "net_return_pct": result["net_ret_pct"],
                "win": result["win"],
                "entry_price": cand["trigger_buy"],
                "scale": cand.get("scale", 1.0),
                "chip_unverified": True,
            })
            open_positions.append({"stock_id": sid, "entry_date": entry_date, "exit_date": exit_date})

            # v3 shadow: 次要策略僅統計, 用同一套隔日進場確認與出場模擬（只對已進場的 primary）
            for extra in cand["sigs"][1:]:
                e_stop = extra["hard_stop"]
                if cand["n_open"] > extra["entry_price"] * 1.035 or cand["n_open"] <= e_stop:
                    continue
                if V5B_FILTERS and not s2_gap_ok(extra["strategy"],
                                                 extra["entry_price"], cand["n_open"]):
                    continue
                e_trigger = round(max(extra["entry_price"], cand["n_open"] * 1.003), 2)
                if cand["n_high"] < e_trigger or cand["n_close"] < cand["n_open"] * 0.998:
                    continue
                e_res = simulate_exit(df, cand["entry_idx"], e_trigger, e_stop)
                if e_res["censored"]:
                    continue
                shadow_trades.append({
                    "strategy": extra["strategy"],
                    "net_return_pct": e_res["net_ret_pct"],
                    "win": e_res["win"],
                })

    df_t = pd.DataFrame(trades)
    if df_t.empty:
        summary = {
            "generated_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "version": "v3_strategy_optimization", "total_trades": 0, "win_rate": 0.0,
            "rr_ratio": 0.0, "mdd_pct": 0.0, "cum_return_pct": 0.0, "by_strategy": {},
            "period_split": {"first_half": summarize_rows([]), "second_half": summarize_rows([])},
            "censored_trades_excluded": censored_count,
            "skipped_portfolio_full": skipped_portfolio_full,
            "skipped_stock_busy": skipped_stock_busy,
            "v5b_filters": V5B_FILTERS,
            "backtest_start": BACKTEST_START,
            "skipped_rs_mount": skipped_rs_mount,
            "skipped_s2_vol": skipped_s2_vol,
            "skipped_s2_open": skipped_s2_open,
            "max_concurrent_positions": MAX_CONCURRENT,
            "slot_weight_pct": SLOT_WEIGHT * 100,
            "chip_filter_applied": False, "universe_point_in_time": False,
        }
        with open(BACKTEST_FILE, "w", encoding="utf-8") as f:
            json.dump(summary, f, ensure_ascii=False, indent=2)
        return summary

    df_t = df_t.sort_values("entry_date").reset_index(drop=True)
    df_t["port_impact"] = df_t["net_return_pct"] * SLOT_WEIGHT * df_t["scale"]
    equity_curve = 100.0 * (1.0 + df_t["port_impact"] / 100.0).cumprod()
    peak = equity_curve.cummax()
    dd = ((equity_curve - peak) / peak) * 100.0

    wins = df_t[df_t["net_return_pct"] > 0]["net_return_pct"]
    losses = df_t[df_t["net_return_pct"] <= 0]["net_return_pct"]
    avg_win = float(wins.mean()) if not wins.empty else 0.0
    avg_loss = abs(float(losses.mean())) if not losses.empty else 1.0

    by_strat = {}
    for s_name in REPORT_STRATEGIES:
        grp = df_t[df_t["strategy"] == s_name]
        by_strat[s_name] = summarize_rows(grp.to_dict("records"))

    mid = len(df_t) // 2
    period_split = {
        "first_half": summarize_rows(df_t.iloc[:mid].to_dict("records")),
        "second_half": summarize_rows(df_t.iloc[mid:].to_dict("records")),
    }

    # IS/OOS 分段（註冊檔 §0/§5）：以進場日切分，OOS 後半以 OOS 筆數中位切
    data_end = bench_df.index.max().strftime("%Y-%m-%d") if bench_df is not None else None
    recs = df_t.to_dict("records")
    is_rows = [r for r in recs if r["entry_date"] <= IS_END]
    oos_rows = [r for r in recs if r["entry_date"] > IS_END]
    oos_mid = len(oos_rows) // 2
    is_years = (pd.Timestamp(IS_END) - pd.Timestamp(BACKTEST_START)).days / 365.25
    oos_years = ((pd.Timestamp(data_end) - pd.Timestamp("2022-07-27")).days / 365.25
                 if data_end else 0.0)
    full_years = is_years + oos_years
    _final_scales = [r["scale"] for r in recs if r.get("scale", 1.0) < 1.0]
    if _final_scales:
        variant_counters["gap35_scaled_trades"] = len(_final_scales)
        variant_counters["gap35_scale_min"] = round(min(_final_scales), 4)
        variant_counters["gap35_scale_mean"] = round(sum(_final_scales) / len(_final_scales), 4)
    segments = {
        "full": segment_stats(recs, full_years),
        "is": segment_stats(is_rows, is_years),
        "oos": segment_stats(oos_rows, oos_years),
        "oos_second_half": segment_stats(oos_rows[oos_mid:], oos_years / 2 if oos_years else 0.0),
    }

    summary = {
        "generated_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "version": "v3_strategy_optimization",
        "universe_scope": "台灣50 + 中型100 + 富櫃50 + 富櫃200 + MSCI成分股 (目前名單, 非 point-in-time)",
        "total_trades": int(len(df_t)),
        "win_rate": round(float(df_t["win"].mean() * 100), 1),
        "rr_ratio": round(avg_win / max(avg_loss, 0.1), 2),
        "avg_win_pct": round(avg_win, 2),
        "avg_loss_pct": round(-avg_loss, 2),
        "cum_return_pct": round(float(equity_curve.iloc[-1] - 100.0), 2),
        "mdd_pct": round(float(dd.min()), 2),
        "by_strategy": by_strat,
        "shadow_by_strategy": {s: summarize_rows([t for t in shadow_trades if t["strategy"] == s]) for s in REPORT_STRATEGIES},
        "period_split": period_split,
        "censored_trades_excluded": censored_count,
        "skipped_portfolio_full": skipped_portfolio_full,
        "skipped_stock_busy": skipped_stock_busy,
        "v5b_filters": V5B_FILTERS,
        "backtest_start": BACKTEST_START,
        "skipped_rs_mount": skipped_rs_mount,
        "skipped_s2_vol": skipped_s2_vol,
        "skipped_s2_open": skipped_s2_open,
        "max_concurrent_positions": MAX_CONCURRENT,
        "slot_weight_pct": SLOT_WEIGHT * 100,
        "chip_filter_applied": False,
        "universe_point_in_time": False,
        "variant": VARIANT_NAME,
        "data_end": data_end,
        "universe_count": len(sample_items),
        "segments": segments,
        "variant_counters": variant_counters,
        "trades": [{"stock_id": r["stock_id"], "strategy": r["strategy"],
                    "entry_date": r["entry_date"], "exit_date": r["exit_date"],
                    "entry_price": r["entry_price"], "scale": r["scale"],
                    "net_return_pct": r["net_return_pct"], "win": r["win"]}
                   for r in recs],
        "notes": "回測與實盤共用 strategy_core.evaluate_candidate; 法人濾網未套用 (無歷史資料); 名單為目前成分股, 仍有倖存者偏誤, 數字僅供相對比較。",
    }
    with open(BACKTEST_FILE, "w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=2)
    return summary


def send_weekly_backtest_tg(summary: dict):
    lines = [
        f"📈【週六回測 v2 統一核心版｜{datetime.date.today().strftime('%Y-%m-%d')}】",
        f"• 總交易筆數：{summary['total_trades']} 筆 (另剔除未完交易 {summary.get('censored_trades_excluded', 0)} 筆)",
        f"• 整體勝率：{summary['win_rate']}%｜盈虧比 {summary['rr_ratio']} : 1",
        f"• 組合累計報酬 (每筆權重 {summary.get('slot_weight_pct', 20)}%, 最多同時 {summary.get('max_concurrent_positions', 5)} 檔)：{summary['cum_return_pct']:+.2f}%",
        f"• 最大回撤 (MDD)：{summary['mdd_pct']:.2f}%",
        "• ⚠️ 法人濾網未套用於回測 (無歷史資料)，且名單為目前成分股，數字僅供相對比較。",
        "\n📊【各策略細項】：",
    ]
    for s_name in REPORT_STRATEGIES:
        v = summary.get("by_strategy", {}).get(s_name, {"trades": 0, "win_rate": 0.0, "avg_return_pct": 0.0})
        lines.append(f" - {s_name}：勝率 {v['win_rate']}% ({v['trades']}筆)｜單筆平均 {v['avg_return_pct']:+.2f}%")

    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if api_key:
        try:
            from google import genai
            client = genai.Client(api_key=api_key)
            resp = client.models.generate_content(
                model="gemini-2.5-flash",
                contents=f"請根據以下台股六大策略(S0~S5) v2 回測數據，用 3 句話給主人下週操作重點與資金配置建議：{json.dumps(summary, ensure_ascii=False)}"
            )
            if resp and resp.text:
                lines.append(f"\n💡【Gemini 操盤診斷】：\n{resp.text.strip()}")
        except Exception:
            pass

    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    text = "\n".join(lines)
    print(text)
    if token and chat_id:
        requests.post(f"https://api.telegram.org/bot{token}/sendMessage", json={"chat_id": chat_id, "text": text}, timeout=10)


if __name__ == "__main__":
    res = run_portfolio_backtest()
    send_weekly_backtest_tg(res)
