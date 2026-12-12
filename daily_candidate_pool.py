"""Daily candidate pool scan -- 2026-11-10 close.

User decision (2026-11-10): monthly strategies (A / RS60 / RS52) are scanned
DAILY as a candidate pool; entry/exit uses the five daily strategies
(S0-S4, strategy_core.evaluate_candidate). No monthly rebalance here.

Pipeline:
  1. Local prices.csv (to 2026-10-30) + yfinance extension 2026-10-29~2026-11-11
     -> close/amt/vol matrices extended to the actual latest trading day.
  2. build_indicators (revenue_backtest engine) on the extended matrices.
  3. Monthly-strategy signals evaluated DIRECTLY at sday (see NOTE below).
  4. Union = candidate pool; per-candidate OHLCV from yfinance (2025-01-01~)
     -> evaluate_candidate (rs_filter_five_strategies.py calling convention).
  5. RS filter (S0/S2/S3/S4 need yearly RS>=80 or quarterly RS>=80; S1 exempt),
     calc_position_size + v1.0 NT$3,000 single-trade cap check.
  6. All passers are "待明日確認進場" -- 2026-11-11 has not happened, so no
     entry-confirm check is possible yet.

NOTE on sday vs rdate (why signals_* are NOT called with rdate=2026-11-11):
  revenue_backtest._signal_day(close_m, rdate) returns cal[pos-1], where pos
  is the pad-index of rdate in the trading calendar. With close_m ending on
  2026-11-10, ANY rdate >= 2026-11-11 pads to 2026-11-10, so _signal_day
  would return 2026-11-09, NOT 2026-11-10. The rdate trick only works when
  close_m already contains the trading day AFTER the signal day. Here the
  signal day IS the last available day, so the three signal functions are
  replicated below with an explicit sday (logic copied verbatim from
  signals_A / signals_RS_52 / signals_RS_HI: same ind keys, same sort order,
  same top_n / ratio_min). _rev_row is reused as-is (latest revenue
  availability date <= sday is 2026-11-01 either way).
"""
import json
import os
import sys
import warnings

warnings.filterwarnings("ignore")

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.expanduser("~/workspace/tsm-srf-sim/labs"))
sys.path.insert(0, os.path.expanduser("~/workspace/stock-strategy/twse-quant-agent"))

from revenue_backtest import _rev_row, build_indicators, load_data  # noqa: E402
from strategy_core import (  # noqa: E402
    calc_position_size, evaluate_candidate, market_regime_ok,
    apply_s2_vol_filter, rs_composite_values, rs_mount_pass,
)

HERE = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.expanduser("~/workspace/stock-strategy/twse-quant-agent/labs/data_cache")
OUT_PATH = os.path.join(HERE, "results", "daily_candidate_pool_20261110.json")
AUDIT_CSV = os.path.join(HERE, "results", "close_ext_20261110.csv")
EXT_CACHE = os.path.join(HERE, "results", "_ext_rows_20261110.csv")

TARGET_SDAY = pd.Timestamp("2026-11-10")
EXT_START = "2026-10-29"   # one overlap day (2026-10-30) for verification
EXT_END = "2026-11-11"     # yfinance end is exclusive -> covers through 11-10
CAND_START = "2025-01-01"
NEXT_DAY = "2026-11-11"    # next trading day after sday (Wed; to confirm)


def _ticker(sid, typ):
    return f"{sid}.{'TW' if typ == 'twse' else 'TWO'}"


def _norm_index(idx):
    idx = pd.to_datetime(idx)
    try:
        idx = idx.tz_localize(None)
    except Exception:
        pass
    if isinstance(idx, pd.Series):
        return idx.dt.normalize()
    return idx.normalize()


def fetch_close_extension(tickers, start, end, chunk=100):
    """tickers: list of (sid:int, symbol). Returns (new_rows_df, failed_sids).

    new_rows_df columns: stock_id, date, open, high, low, close, volume, amount.
    Only dates in [start, end) are fetched; caller filters to > local last date.
    """
    import yfinance as yf
    rows, failed = [], []
    for i in range(0, len(tickers), chunk):
        part = tickers[i:i + chunk]
        syms = [s for _, s in part]
        data = None
        try:
            data = yf.download(syms, start=start, end=end, group_by="ticker",
                               auto_adjust=False, threads=True, progress=False)
        except Exception as e:
            print(f"[ext] chunk {i // chunk + 1} download failed: {e}", flush=True)
        if data is not None and not data.empty:
            if isinstance(data.columns, pd.MultiIndex):
                for sid, sym in part:
                    try:
                        fr = data[sym][["Open", "High", "Low", "Close", "Volume"]]
                        fr = fr.dropna(subset=["Close"])
                        fr = fr[fr["Close"] > 0]
                        for d, r in fr.iterrows():
                            vol = float(r["Volume"]) if pd.notna(r["Volume"]) else 0.0
                            rows.append({"stock_id": sid, "date": d,
                                         "open": float(r["Open"]), "high": float(r["High"]),
                                         "low": float(r["Low"]), "close": float(r["Close"]),
                                         "volume": vol, "amount": float(r["Close"]) * vol})
                    except Exception:
                        failed.append(sid)
            else:  # single ticker
                sid, sym = part[0]
                try:
                    fr = data[["Open", "High", "Low", "Close", "Volume"]]
                    fr = fr.dropna(subset=["Close"])
                    fr = fr[fr["Close"] > 0]
                    for d, r in fr.iterrows():
                        vol = float(r["Volume"]) if pd.notna(r["Volume"]) else 0.0
                        rows.append({"stock_id": sid, "date": d,
                                     "open": float(r["Open"]), "high": float(r["High"]),
                                     "low": float(r["Low"]), "close": float(r["Close"]),
                                     "volume": vol, "amount": float(r["Close"]) * vol})
                except Exception:
                    failed.append(sid)
        else:
            # per-ticker fallback
            for sid, sym in part:
                try:
                    h = yf.Ticker(sym).history(start=start, end=end, auto_adjust=False)
                    h = h[["Open", "High", "Low", "Close", "Volume"]].dropna(subset=["Close"])
                    h = h[h["Close"] > 0]
                    for d, r in h.iterrows():
                        vol = float(r["Volume"]) if pd.notna(r["Volume"]) else 0.0
                        rows.append({"stock_id": sid, "date": d,
                                     "open": float(r["Open"]), "high": float(r["High"]),
                                     "low": float(r["Low"]), "close": float(r["Close"]),
                                     "volume": vol, "amount": float(r["Close"]) * vol})
                    if h.empty:
                        failed.append(sid)
                except Exception:
                    failed.append(sid)
        print(f"[ext] {min(i + chunk, len(tickers))}/{len(tickers)} "
              f"rows={len(rows)} failed={len(failed)}", flush=True)
    df = pd.DataFrame(rows)
    if not df.empty:
        df["date"] = _norm_index(df["date"])
    return df, sorted(set(failed))


def fetch_ohlcv_frames(tickers, start, end, chunk=100):
    """Per-ticker OHLCV frames (for evaluate_candidate). Returns dict sid->df."""
    import yfinance as yf
    frames = {}
    for i in range(0, len(tickers), chunk):
        part = tickers[i:i + chunk]
        syms = [s for _, s in part]
        data = None
        try:
            data = yf.download(syms, start=start, end=end, group_by="ticker",
                               auto_adjust=False, threads=True, progress=False)
        except Exception as e:
            print(f"[ohlcv] chunk download failed: {e}", flush=True)
        if data is not None and not data.empty:
            if isinstance(data.columns, pd.MultiIndex):
                for sid, sym in part:
                    try:
                        fr = data[sym][["Open", "High", "Low", "Close", "Volume"]].copy()
                        fr.index = _norm_index(fr.index)
                        fr = fr.dropna(subset=["Close"])
                        fr = fr[fr["Close"] > 0]
                        fr = fr[~fr.index.duplicated(keep="last")].sort_index()
                        if not fr.empty:
                            frames[sid] = fr
                    except Exception:
                        pass
            else:
                sid = part[0][0]
                fr = data[["Open", "High", "Low", "Close", "Volume"]].copy()
                fr.index = _norm_index(fr.index)
                fr = fr.dropna(subset=["Close"])
                fr = fr[fr["Close"] > 0]
                if not fr.empty:
                    frames[sid] = fr
        if len(frames) < min(i + chunk, len(tickers)):
            for sid, sym in part:
                if sid in frames:
                    continue
                try:
                    h = yf.Ticker(sym).history(start=start, end=end, auto_adjust=False)
                    h = h[["Open", "High", "Low", "Close", "Volume"]].copy()
                    h.index = _norm_index(h.index)
                    h = h.dropna(subset=["Close"])
                    h = h[h["Close"] > 0]
                    if not h.empty:
                        frames[sid] = h
                except Exception:
                    pass
        print(f"[ohlcv] {min(i + chunk, len(tickers))}/{len(tickers)} "
              f"frames={len(frames)}", flush=True)
    return frames


# ---- direct-sday replicas of signals_A / signals_RS_52 / signals_RS_HI ----
# (verbatim logic, explicit sday; see module NOTE for why rdate is not used)
def signals_A_sday(ind, close_m, rev_m, sday, top_n=10, rev_win=12):
    rrow = _rev_row(rev_m, sday)
    if rrow is None:
        return []
    last = close_m.loc[sday]
    cond = (last >= ind["ma20"].loc[sday]) & (last >= ind["ma60"].loc[sday]) \
        & (last >= ind["ma120"].loc[sday]) \
        & (ind["rev_mean_3"].loc[rrow] > ind[f"rev_mean_{rev_win}"].loc[rrow])
    cand = cond[cond].index.tolist()
    if not cand:
        return []
    high = (rev_m.loc[rrow] == ind["rev_max_12"].loc[rrow]).reindex(cand)
    score = pd.DataFrame({"high": high.fillna(False).astype(int),
                          "ret5": ind["ret5"].loc[sday].reindex(cand)})
    score = score.dropna().sort_values(["high", "ret5"], ascending=[False, False])
    return score.index.tolist()[:top_n]


def signals_RS52_sday(ind, close_m, sday, top_n=30, ratio_min=0.95):
    if "high52_ratio" not in ind:
        return []
    ratio = ind["high52_ratio"].loc[sday].dropna()
    cand = ratio[ratio >= ratio_min].sort_values(ascending=False)
    return cand.index.tolist()[:top_n]


def signals_RSHI_sday(ind, close_m, sday, window=60, top_n=30, ratio_min=0.95):
    key = f"high{window}_ratio"
    if key not in ind:
        return []
    ratio = ind[key].loc[sday].dropna()
    cand = ratio[ratio >= ratio_min].sort_values(ascending=False)
    return cand.index.tolist()[:top_n]


def rs_val(ind, key, sday, sid):
    try:
        v = ind[key].loc[sday, sid]
    except KeyError:
        return None
    return None if pd.isna(v) else round(float(v), 4)


def fnum(x):
    return None if x is None or (isinstance(x, float) and pd.isna(x)) else round(float(x), 4)


def select_primary_signal(sigs, rs_year, rs_quarter, sl):
    """依優先序（sigs 已排序 S0>S1>S2>S3>S4）挑第一個同時通過
    RS 掛載＋S2 量能濾網的訊號（2026-12-12 乾跑修復）。

    與回測口徑等價：apply_rs_mount(全部) → apply_s2_vol_filter(保留者)
    → 取第一。primary 被濾掉時遞補下一個策略（舊版先取 sigs[0] 再套
    閘門、無遞補，乾跑實測漏掉 28.6% 回測保留訊號）。
    sl 為截至訊號日的 OHLCV（訊號日為最後一根）。
    回傳 (sig, rs_pass, s2_vol_pass)；無一全過時回傳 primary 及其
    實際旗標，讓 five_signals 紀錄與 emit 閘門照常擋下。
    s2_vol_pass 定義為 apply_s2_vol_filter skipped == 0（非 S2 恆 True）。
    """
    idx = len(sl) - 1
    primary_flags = None
    for pos, sig in enumerate(sigs):
        rs_pass = rs_mount_pass(sig["strategy"], rs_year, rs_quarter)
        _, skipped = apply_s2_vol_filter([sig], sl, idx)
        s2_vol_pass = skipped == 0
        if pos == 0:
            primary_flags = (rs_pass, s2_vol_pass)
        if rs_pass and s2_vol_pass:
            return sig, rs_pass, s2_vol_pass
    return sigs[0], primary_flags[0], primary_flags[1]


def main():
    print("=== 1. load local data ===", flush=True)
    rev_m, close_m, amt_m, vol_m, bench, trust_m = load_data(DATA_DIR)
    local_last = close_m.index.max()
    print(f"local close_m: {close_m.index.min().date()} ~ {local_last.date()}, "
          f"{close_m.shape[1]} stocks, {close_m.shape[0]} rows", flush=True)
    print(f"local bench 0050: {bench.index.min().date()} ~ {bench.index.max().date()}, "
          f"last={float(bench.iloc[-1]):.2f}", flush=True)
    print(f"local rev_m latest availability date: {rev_m.index.max().date()}", flush=True)

    uni = pd.read_csv(os.path.join(DATA_DIR, "universe.csv"))
    typemap = {int(r.stock_id): r.type for r in uni.itertuples()}
    tickers = [(_ticker(sid, typemap[sid]), sid) for sid in sorted(close_m.columns)
               if sid in typemap]
    tickers = [(sid, sym) for sym, sid in tickers]  # (sid, symbol)
    print(f"universe tickers for extension: {len(tickers)}", flush=True)

    print("=== 2. yfinance extension (close) ===", flush=True)
    if os.path.exists(EXT_CACHE):
        ext_df = pd.read_csv(EXT_CACHE, parse_dates=["date"])
        ext_failed = []
        print(f"[ext] loaded cached extension rows: {len(ext_df)}", flush=True)
    else:
        ext_df, ext_failed = fetch_close_extension(tickers, EXT_START, EXT_END, chunk=100)
        ext_df.to_csv(EXT_CACHE, index=False)
    if ext_df.empty:
        raise RuntimeError("yfinance extension returned no rows -- cannot scan")
    ext_df.to_csv(AUDIT_CSV, index=False)
    print(f"extension rows: {len(ext_df)}, dates: "
          f"{sorted(set(ext_df['date'].dt.date))}", flush=True)

    # overlap check on 2026-10-30 (local vs yfinance)
    overlap = ext_df[ext_df["date"] == local_last]
    ov = overlap.set_index("stock_id")["close"]
    loc = close_m.loc[local_last].dropna()
    common = ov.index.intersection(loc.index)
    diff = (ov.loc[common] / loc.loc[common] - 1).abs()
    overlap_check = {
        "date": str(local_last.date()), "n_common": int(len(common)),
        "median_abs_pct_diff": fnum(diff.median() * 100),
        "n_diff_gt_1pct": int((diff > 0.01).sum()),
        "max_abs_pct_diff": fnum(diff.max() * 100),
    }
    print(f"overlap check {overlap_check}", flush=True)

    new_rows = ext_df[ext_df["date"] > local_last].copy()
    new_close = new_rows.pivot_table(index="date", columns="stock_id",
                                     values="close", aggfunc="first").sort_index()
    new_amt = new_rows.pivot_table(index="date", columns="stock_id",
                                   values="amount", aggfunc="first").sort_index()
    new_vol = new_rows.pivot_table(index="date", columns="stock_id",
                                   values="volume", aggfunc="first").sort_index()
    close_m = pd.concat([close_m, new_close]).sort_index()
    close_m = close_m.loc[~close_m.index.duplicated(keep="last")]
    close_m = close_m.where(close_m > 0)
    amt_m = pd.concat([amt_m, new_amt]).sort_index()
    amt_m = amt_m.loc[~amt_m.index.duplicated(keep="last")]
    vol_m = pd.concat([vol_m, new_vol]).sort_index()
    vol_m = vol_m.loc[~vol_m.index.duplicated(keep="last")]
    new_dates = sorted(set(new_close.index))
    latest_date = close_m.index.max()
    n_with_latest = int(close_m.loc[latest_date].notna().sum())
    print(f"extended close_m to {latest_date.date()}: +{len(new_dates)} rows "
          f"({[str(d.date()) for d in new_dates]}), stocks with latest close: "
          f"{n_with_latest}/{close_m.shape[1]}", flush=True)

    # signal day = latest trading day <= target
    sday = close_m.index[close_m.index <= TARGET_SDAY].max()
    sday_is_target = bool(sday == TARGET_SDAY)
    print(f"sday={sday.date()} (target 2026-11-10: {'OK' if sday_is_target else 'NOT REACHED'})",
          flush=True)

    print("=== 3. extend 0050 bench + TWII ===", flush=True)
    import yfinance as yf
    b50 = yf.download("0050.TW", start=EXT_START, end=EXT_END,
                      auto_adjust=True, progress=False)
    b50_close = b50["Close"]
    if isinstance(b50_close, pd.DataFrame):
        b50_close = b50_close.iloc[:, 0]
    b50_close.index = _norm_index(b50_close.index)
    b50_close = b50_close.dropna()
    bench_ov = None
    if local_last in b50_close.index and local_last in bench.index:
        bench_ov = float(b50_close.loc[local_last] / bench.loc[local_last] - 1) * 100
    bench_new = b50_close[b50_close.index > bench.index.max()]
    bench = pd.concat([bench, bench_new]).sort_index()
    bench = bench[~bench.index.duplicated(keep="last")]
    print(f"bench 0050 extended to {bench.index.max().date()}, "
          f"overlap 10-30 diff vs local: "
          f"{round(bench_ov, 4) if bench_ov is not None else None}%", flush=True)

    twii_cache = os.path.join(HERE, "twii_close.csv")
    twii = pd.read_csv(twii_cache, parse_dates=["date"]).set_index("date")["close"].sort_index()
    twii.index = _norm_index(twii.index)
    tw = yf.download("^TWII", start=EXT_START, end=EXT_END,
                     auto_adjust=False, progress=False)
    tw_close = tw["Close"]
    if isinstance(tw_close, pd.DataFrame):
        tw_close = tw_close.iloc[:, 0]
    tw_close.index = _norm_index(tw_close.index)
    tw_close = tw_close.dropna()
    twii = pd.concat([twii, tw_close[tw_close.index > twii.index.max()]]).sort_index()
    twii = twii[~twii.index.duplicated(keep="last")]
    print(f"TWII extended to {twii.index.max().date()}, last={float(twii.iloc[-1]):.2f}",
          flush=True)

    print("=== 4. build indicators ===", flush=True)
    ind = build_indicators(rev_m, close_m, amt_m, vol_m, None)
    print("indicators built", flush=True)

    print("=== 5. monthly-strategy signals at sday ===", flush=True)
    pool_A = signals_A_sday(ind, close_m, rev_m, sday, top_n=10, rev_win=12)
    pool_RS60 = signals_RSHI_sday(ind, close_m, sday, window=60, top_n=30, ratio_min=0.95)
    pool_RS52 = signals_RS52_sday(ind, close_m, sday, top_n=30, ratio_min=0.95)
    print(f"A={len(pool_A)} RS60={len(pool_RS60)} RS52={len(pool_RS52)}", flush=True)

    def pool_entry(sid, sources):
        return {
            "stock_id": int(sid),
            "sources": sources,
            "close": fnum(close_m.loc[sday, sid]),
            "high60_ratio": rs_val(ind, "high60_ratio", sday, sid),
            "high52_ratio": rs_val(ind, "high52_ratio", sday, sid),
            "rs_year": rs_val(ind, "rs_rating", sday, sid),
            "rs_quarter": rs_val(ind, "rs_q63", sday, sid),
            "rs_short": rs_val(ind, "rs_short", sday, sid),
            "sfx": (".TW" if typemap.get(int(sid)) == "twse" else
                    ".TWO" if typemap.get(int(sid)) == "tpex" else None),
            "sfx_unresolved": int(sid) not in typemap,
        }

    srcmap = {}
    for sid in pool_A:
        srcmap.setdefault(int(sid), []).append("A")
    for sid in pool_RS60:
        srcmap.setdefault(int(sid), []).append("RS60")
    for sid in pool_RS52:
        srcmap.setdefault(int(sid), []).append("RS52")
    pool_union = [pool_entry(sid, srcmap[sid]) for sid in sorted(srcmap)]
    print(f"candidate pool union: {len(pool_union)}", flush=True)

    print("=== 6. benchmark gate ===", flush=True)
    bench_close = float(bench.loc[sday])
    bench_ma20 = float(bench.rolling(20).mean().loc[sday])
    bench_ret20 = float(bench.pct_change(20).loc[sday])
    doc_gate = bool(bench_close > bench_ma20 and bench_ret20 > -0.08)
    print(f"0050 close={bench_close:.2f} MA20={bench_ma20:.2f} "
          f"ret20={bench_ret20 * 100:.2f}% doc_gate={doc_gate}", flush=True)

    print("=== 7. five-strategy signals on candidate pool ===", flush=True)
    cand_tickers = [(sid, _ticker(sid, typemap[sid])) for sid in sorted(srcmap)
                    if sid in typemap]
    frames = fetch_ohlcv_frames(cand_tickers, CAND_START, EXT_END, chunk=100)
    gaps = []
    five_signals = []
    passed = []
    n_market_ok = 0
    n_evaluated = 0
    for entry in pool_union:
        sid = entry["stock_id"]
        sfx = entry["sfx"]
        if sfx is None:
            gaps.append({"stock_id": sid, "reason": "sfx_unresolved_no_universe_type"})
            continue
        fr = frames.get(sid)
        if fr is None:
            gaps.append({"stock_id": sid, "reason": "yf_ohlcv_missing"})
            continue
        if fr.index.max() < sday:
            gaps.append({"stock_id": sid, "reason": "ohlcv_latest_before_sday",
                         "ohlcv_latest": str(fr.index.max().date())})
            continue
        sl = fr.loc[:sday]
        if len(sl) < 22:
            gaps.append({"stock_id": sid, "reason": "history_too_short",
                         "rows": int(len(sl))})
            continue
        n_evaluated += 1
        stock_ret20 = float((sl["Close"].iloc[-1] - sl["Close"].iloc[-21])
                            / sl["Close"].iloc[-21])
        m_ok = market_regime_ok(bench_close, bench_ma20, stock_ret20)
        if m_ok:
            n_market_ok += 1
        try:
            sigs = evaluate_candidate(sl, str(sid), str(sid), sfx,
                                      chip_info=None, bench_ret_20d=bench_ret20,
                                      market_ok=m_ok, require_chip=False,
                                      bench_series=twii)
        except Exception as e:
            gaps.append({"stock_id": sid, "reason": f"evaluate_error: {e}"})
            continue
        if not sigs:
            continue
        all_strats = [s["strategy"] for s in sigs]
        rs_y = entry["rs_year"]
        rs_q = entry["rs_quarter"]
        # 2026-12-12 V5b 修復 §2.1：RS 閘門對齊凍結表 A（複合 (年+季)/2>=80，
        # S1 不掛）；舊規則「年或季任一>=80」與 V5b 不同，已退場。
        # 2026-12-12 乾跑修復：全部訊號先套 RS 掛載＋S2 量能濾網再依
        # 優先序取第一（同回測），primary 被濾掉時遞補下一個策略。
        sig, rs_pass, s2_vol_pass = select_primary_signal(
            sigs, rs_y, rs_q, sl)
        strat = sig["strategy"]
        rs_comp = rs_composite_values(rs_y, rs_q)
        if strat.startswith("S1"):
            rs_reason = "S1_exempt_no_filter"
        elif rs_pass:
            rs_reason = "pass"
        elif rs_y is None and rs_q is None:
            rs_reason = "rs_missing"
        else:
            rs_reason = "rs_below_80"
        rec = {
            "stock_id": sid, "strategy": strat,
            "all_matched_strategies": all_strats,
            "entry_price": sig["entry_price"], "hard_stop": sig["hard_stop"],
            "close": sig["close"], "signal_date": str(sday.date()),
            "sources": entry["sources"],
            "rs_year": rs_y, "rs_quarter": rs_q, "rs_short": entry["rs_short"],
            "high60_ratio": entry["high60_ratio"],
            "high52_ratio": entry["high52_ratio"],
            "market_ok_programmatic": bool(m_ok),
            "stock_ret20_pct": round(stock_ret20 * 100, 2),
            "rs_filter_pass": rs_pass, "rs_filter_reason": rs_reason,
            "rs_composite": round(rs_comp, 4),
            "s2_vol_pass": s2_vol_pass,
            "primary_strategy": all_strats[0],
            "fallback_applied": strat != all_strats[0],
        }
        five_signals.append(rec)
        if not rs_pass or not s2_vol_pass:
            continue
        pos = calc_position_size(sig["entry_price"], sig["hard_stop"])
        shares = int(pos["shares"])
        tech_loss = int(shares * (sig["entry_price"] - sig["hard_stop"])) if shares else 0
        cap_ok = bool(shares > 0 and tech_loss <= 3000)
        passed.append({
            **rec,
            "shares": shares,
            "capital_used": pos["capital_used"],
            "capital_pct": pos["capital_pct"],
            "max_loss_twd_calc": pos["max_loss_twd"],
            "tech_loss_twd": tech_loss,
            "cap_3000_ok": cap_ok,
            "cap_note": ("ok" if cap_ok else
                         "DO_NOT_ENTER_wait_pullback" if shares == 0 or tech_loss > 3000
                         else "ok"),
            "status": "待明日確認進場" if cap_ok else "不進／等拉回",
            "entry_confirm_next_day": NEXT_DAY,
            "entry_confirm_rules": ("open<=signal*1.028, open>stop, "
                                    "high>=trigger_buy, close>=open*0.998; "
                                    "trigger_buy=round(max(signal,open*1.003),2)"),
        })
    print(f"evaluated={n_evaluated} market_ok={n_market_ok} "
          f"five_signals={len(five_signals)} passed_rs={len(passed)} gaps={len(gaps)}",
          flush=True)

    out = {
        "date": "2026-11-10",
        "sday": str(sday.date()),
        "sday_is_target_2026_11_10": sday_is_target,
        "latest_date": str(latest_date.date()),
        "next_trading_day": NEXT_DAY,
        "note": ("sday is the latest trading day in the extended close matrix. "
                 "All passers are 待明日確認進場; 11-11 has not happened, "
                 "no entry-confirm check was done, nothing is marked entered."),
        "universe_n": int(close_m.shape[1]),
        "close_extension": {
            "local_last": str(local_last.date()),
            "new_rows_added": int(len(new_dates)),
            "new_dates": [str(d.date()) for d in new_dates],
            "stocks_with_latest_close": n_with_latest,
            "yf_failed_sids_extension": ext_failed,
            "overlap_check_2026_10_30_local_vs_yf": overlap_check,
            "audit_csv": AUDIT_CSV,
        },
        "benchmark_0050": {
            "close": round(bench_close, 2), "ma20": round(bench_ma20, 2),
            "ret20_pct": round(bench_ret20 * 100, 2),
            "doc_gate_close_gt_ma20_and_ret20_gt_minus8pct": doc_gate,
            "doc_gate_conclusion": ("PASS" if doc_gate else "FAIL"),
            "programmatic_gate_note": ("market_regime_ok() is per-stock "
                                       "(bench<MA20*0.988 AND stock_ret20<3% blocks); "
                                       "pass/fail below is per-stock, doc gate is the "
                                       "v1.0 file version. Programmatic version governs "
                                       "the RS-filter backtest."),
            "n_market_ok_programmatic_among_evaluated": n_market_ok,
            "n_evaluated": n_evaluated,
            "bench_0050_overlap_10_30_yf_adj_vs_local_pct": (
                round(bench_ov, 4) if bench_ov is not None else None),
        },
        "twii_latest": str(twii.index.max().date()),
        "pools": {
            "A_top10": [pool_entry(sid, ["A"]) for sid in pool_A],
            "RS60_top30": [pool_entry(sid, ["RS60"]) for sid in pool_RS60],
            "RS52_top30": [pool_entry(sid, ["RS52"]) for sid in pool_RS52],
        },
        "pool_counts": {"A": len(pool_A), "RS60": len(pool_RS60),
                        "RS52": len(pool_RS52), "union": len(pool_union)},
        "candidate_pool": pool_union,
        "five_signals": five_signals,
        "passed_rs_filter": passed,
        "counts": {"candidate_union": len(pool_union),
                   "five_signals_primary": len(five_signals),
                   "passed_rs_filter": len(passed)},
        "gaps": gaps,
        "method_notes": {
            "sday_vs_rdate": ("signals evaluated DIRECTLY at sday; see module NOTE: "
                              "_signal_day(rdate=2026-11-11) would return 2026-11-09 "
                              "because close_m ends 2026-11-10."),
            "revenue_row_used": str(_rev_row(rev_m, sday).date()),
            "rs_filter": "V5b mount A: S0/S2/S3/S4 need composite (rs_year+rs_quarter)/2>=80; S1 exempt; S2 also needs vol>2.5x MA5(incl T).",
            "position_sizing": ("calc_position_size caps risk at 1.2% of NT$100k "
                                "(NT$1,200); the NT$3,000 v1.0 cap is checked on "
                                "tech_loss=shares*(entry-stop)."),
        },
    }
    os.makedirs(os.path.dirname(OUT_PATH), exist_ok=True)
    with open(OUT_PATH, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
    print(f"saved {OUT_PATH}", flush=True)
    print(f"SUMMARY pool={len(pool_union)} A={len(pool_A)} RS60={len(pool_RS60)} "
          f"RS52={len(pool_RS52)} five={len(five_signals)} "
          f"passed={len(passed)} gaps={len(gaps)}", flush=True)
    for p in passed:
        print(f"  PASS {p['stock_id']} {p['strategy']} entry={p['entry_price']} "
              f"stop={p['hard_stop']} shares={p['shares']} "
              f"tech_loss={p['tech_loss_twd']} src={p['sources']} "
              f"RSy={p['rs_year']} RSq={p['rs_quarter']}", flush=True)
    for s in five_signals:
        if not s["rs_filter_pass"]:
            print(f"  RS-FAIL {s['stock_id']} {s['strategy']} "
                  f"RSy={s['rs_year']} RSq={s['rs_quarter']}", flush=True)


if __name__ == "__main__":
    main()
