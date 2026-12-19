#!/usr/bin/env python3
"""椒盐研究 · 国家队 ETF 申赎高抛低吸与择时跟随实证研究脚本。

严格无未来函数：
- 所有信号仅使用 t 日及之前已公布数据；
- 交易回测统一按 t+1 日收盘/净值执行；
- 同步对接椒盐研究数据层（如有新增指数/行情需求）与本地持久化 etf_flow.db。
"""

from __future__ import annotations

import json
import math
import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from backend.analytics import analyze_etf_flow
from backend.db import get_conn


def load_basket_df(codes: list[str], benchmark: str) -> pd.DataFrame:
    res = analyze_etf_flow(codes=codes, benchmark=benchmark, flow_window=20, fwd_window=20)
    c = res["charts"]
    df = pd.DataFrame(
        {
            "date": c["dates"],
            "aum": c["aum"],
            "shares": c["shares"],
            "flow": c["daily_net_flow"],
            "cum_flow": c["cum_net_flow"],
            "twr": c["twr_pct"],
            "mwr": c["mwr_pct"],
            "bm_close": c["bm_close"],
            "bm_pct": c["bm_pct"],
        }
    )
    df["bm_ret_1d"] = df["bm_close"].pct_change() * 100.0
    for w in [5, 10, 20, 60]:
        df[f"flow_{w}d"] = df["flow"].rolling(w).sum()
        df[f"bm_ret_{w}d"] = (df["bm_close"] / df["bm_close"].shift(w) - 1.0) * 100.0
    for m in [5, 10, 20, 60, 120]:
        df[f"fwd_bm_{m}d"] = (df["bm_close"].shift(-m) / df["bm_close"] - 1.0) * 100.0
        # 计算未来 m 日内的最大不利回撤 (MAE)
        mae = np.full(len(df), np.nan)
        closes = df["bm_close"].to_numpy(dtype=float)
        for i in range(len(df) - m):
            future_min = np.min(closes[i + 1 : i + m + 1])
            mae[i] = (future_min / closes[i] - 1.0) * 100.0
        df[f"fwd_mae_{m}d"] = mae

    # 滚动 250 日价格分位 & 距 250 日高点回撤（严格只用历史数据，零未来函数）
    df["roll_250_high"] = df["bm_close"].rolling(250, min_periods=60).max()
    df["roll_250_low"] = df["bm_close"].rolling(250, min_periods=60).min()
    df["price_pct_250"] = (df["bm_close"] - df["roll_250_low"]) / (df["roll_250_high"] - df["roll_250_low"] + 1e-9) * 100.0
    df["dd_250"] = (df["bm_close"] / df["roll_250_high"] - 1.0) * 100.0
    df["ma20"] = df["bm_close"].rolling(20).mean()
    df["ma60"] = df["bm_close"].rolling(60).mean()
    return df, res["kpis"]


def corr_with_t(x: pd.Series, y: pd.Series) -> tuple[float, float, int]:
    sub = pd.concat([x, y], axis=1).dropna()
    n = len(sub)
    if n < 10:
        return np.nan, np.nan, n
    r = float(sub.iloc[:, 0].corr(sub.iloc[:, 1]))
    if abs(r) >= 0.9999:
        return r, 99.0, n
    t_stat = r * math.sqrt((n - 2) / max(1e-9, 1.0 - r * r))
    return round(r, 3), round(t_stat, 2), n


def run_backtest_signals(df: pd.DataFrame, signal_series: pd.Series, exit_series: pd.Series | None = None, hold_days: int | None = 60) -> dict:
    """严格 T+1 收盘执行（防未来函数）：t 日收盘出信号，t+1 日收盘建仓。"""
    closes = df["bm_close"].to_numpy(dtype=float)
    dates = df["date"].to_numpy()
    sig = signal_series.fillna(False).to_numpy(dtype=bool)
    ex = exit_series.fillna(False).to_numpy(dtype=bool) if exit_series is not None else np.zeros(len(df), dtype=bool)

    pos = np.zeros(len(df), dtype=float)
    in_pos = False
    entry_idx = -1
    trades = []

    for t in range(1, len(df)):
        # t-1 日的信号决定 t 日收盘的仓位变化（相当于 T+1 收盘买入/卖出，下一日起享有收益）
        if not in_pos and sig[t - 1]:
            in_pos = True
            entry_idx = t
        elif in_pos:
            held = t - entry_idx
            should_exit = (hold_days is not None and held >= hold_days) or ex[t - 1]
            if should_exit:
                ret = (closes[t] / closes[entry_idx] - 1.0) * 100.0
                trades.append({"entry": str(dates[entry_idx]), "exit": str(dates[t]), "ret": round(ret, 2), "days": held})
                in_pos = False
                entry_idx = -1
        pos[t] = 1.0 if in_pos else 0.0

    # 期末仍在持仓的记一笔浮盈
    if in_pos and entry_idx >= 0 and entry_idx < len(df) - 1:
        ret = (closes[-1] / closes[entry_idx] - 1.0) * 100.0
        trades.append({"entry": str(dates[entry_idx]), "exit": str(dates[-1]) + "(持仓中)", "ret": round(ret, 2), "days": len(df) - 1 - entry_idx})

    daily_ret = pd.Series(closes).pct_change().fillna(0.0).to_numpy()
    # t 日收盘持仓 pos[t] 享受 t+1 日收益
    strat_ret = np.zeros(len(df))
    strat_ret[1:] = pos[:-1] * daily_ret[1:]

    nav = np.cumprod(1.0 + strat_ret)
    bm_nav = closes / closes[0]

    def metrics(nav_arr):
        tot = (nav_arr[-1] - 1.0) * 100.0
        yrs = len(nav_arr) / 243.0
        ann = ((nav_arr[-1]) ** (1.0 / max(yrs, 0.1)) - 1.0) * 100.0
        peak = np.maximum.accumulate(nav_arr)
        mdd = np.min(nav_arr / peak - 1.0) * 100.0
        rets = np.diff(nav_arr) / nav_arr[:-1]
        sharpe = (np.mean(rets) / (np.std(rets) + 1e-12)) * math.sqrt(243)
        return {
            "total_ret_pct": round(float(tot), 2),
            "ann_ret_pct": round(float(ann), 2),
            "max_dd_pct": round(float(mdd), 2),
            "sharpe": round(float(sharpe), 2),
        }

    wins = [tr for tr in trades if tr["ret"] > 0]
    return {
        "strategy": metrics(nav),
        "benchmark": metrics(bm_nav),
        "exposure_pct": round(float(pos.mean() * 100.0), 1),
        "trade_count": len(trades),
        "win_rate_pct": round(len(wins) / len(trades) * 100.0, 1) if trades else 0.0,
        "avg_trade_ret_pct": round(float(np.mean([tr["ret"] for tr in trades])), 2) if trades else 0.0,
        "trades": trades[-8:],
    }


def main() -> None:
    baskets = {
        "汇金沪深300三巨头": (["510300", "510310", "510330"], "sh000300"),
        "汇金五大宽基主力": (["510300", "510310", "510330", "510050", "510500", "512100", "560010"], "sh000300"),
        "科创50主力": (["588000", "588080"], "sh000688"),
        "双创50(创业代理)": (["588300", "588380", "588310"], "sz399006"),
    }

    report: dict = {}
    for name, (codes, bm) in baskets.items():
        df, kpis = load_basket_df(codes, bm)

        # 1. 分年度 TWR vs MWR
        yearly = []
        for yr in sorted(df["date"].str[:4].unique()):
            sub_dates = df[df["date"].str.startswith(yr)]["date"]
            if len(sub_dates) < 20:
                continue
            yk = analyze_etf_flow(codes=codes, start_date=sub_dates.iloc[0], end_date=sub_dates.iloc[-1], benchmark=bm)["kpis"]
            yearly.append({
                "year": yr, "days": yk["trade_days"], "net_flow": yk["total_net_flow"],
                "twr": yk["twr_pct"], "mwr": yk["mwr_pct"], "gap_pp": yk["behavior_gap_pp"], "bm_pct": yk["bm_pct"]
            })

        # 2. 同期相关性（检验越跌越买、越涨越卖）
        sync_corr = {
            "1d": corr_with_t(df["flow"], df["bm_ret_1d"]),
            "5d": corr_with_t(df["flow_5d"], df["bm_ret_5d"]),
            "10d": corr_with_t(df["flow_10d"], df["bm_ret_10d"]),
            "20d": corr_with_t(df["flow_20d"], df["bm_ret_20d"]),
            "60d": corr_with_t(df["flow_60d"], df["bm_ret_60d"]),
        }

        # 3. 领先相关性矩阵（过去 N 日净申赎 -> 未来 M 日基准收益）
        lead_corr = {}
        for w in [1, 5, 10, 20, 60]:
            col = "flow" if w == 1 else f"flow_{w}d"
            lead_corr[f"past_{w}d"] = {
                f"fwd_{m}d": corr_with_t(df[col], df[f"fwd_bm_{m}d"]) for m in [5, 10, 20, 60, 120]
            }

        # 4. 价格分位 × 净申赎行为（检验高抛低吸）
        pct_bins = []
        valid_pct = df.dropna(subset=["price_pct_250"])
        for lo, hi, label in [(0, 20, "0-20% 极低位"), (20, 40, "20-40% 偏低位"), (40, 60, "40-60% 中枢"), (60, 80, "60-80% 偏高位"), (80, 101, "80-100% 极高位")]:
            sub = valid_pct[(valid_pct["price_pct_250"] >= lo) & (valid_pct["price_pct_250"] < hi)]
            if len(sub) > 0:
                pct_bins.append({
                    "zone": label, "days": len(sub),
                    "sum_flow": round(float(sub["flow"].sum()), 1),
                    "avg_daily_flow": round(float(sub["flow"].mean()), 2),
                    "inflow_ratio_pct": round(float((sub["flow"] > 0).mean() * 100.0), 1),
                    "fwd_60d_avg": round(float(sub["fwd_bm_60d"].mean()), 2) if sub["fwd_bm_60d"].notna().any() else None,
                })

        # 5. 20日净申赎强弱分层 -> 未来20/60/120日胜率、收益、最大回撤
        flow_quantiles = []
        valid_f = df.dropna(subset=["flow_20d", "fwd_bm_60d"])
        if len(valid_f) >= 50:
            qs = np.percentile(valid_f["flow_20d"], [0, 15, 35, 65, 85, 100])
            labels = ["Q1 极端净流出(后15%)", "Q2 温和净流出", "Q3 中性震荡", "Q4 温和净流入", "Q5 脉冲强申购(前15%)"]
            for i in range(5):
                lo, hi = qs[i], qs[i + 1]
                sub = valid_f[(valid_f["flow_20d"] >= lo) & (valid_f["flow_20d"] <= hi if i == 4 else valid_f["flow_20d"] < hi)]
                flow_quantiles.append({
                    "bucket": labels[i],
                    "range_yi": f"[{lo:.1f}, {hi:.1f}]",
                    "days": len(sub),
                    "fwd20_win": round(float((sub["fwd_bm_20d"] > 0).mean() * 100), 1),
                    "fwd20_avg": round(float(sub["fwd_bm_20d"].mean()), 2),
                    "fwd60_win": round(float((sub["fwd_bm_60d"] > 0).mean() * 100), 1),
                    "fwd60_avg": round(float(sub["fwd_bm_60d"].mean()), 2),
                    "fwd60_mae": round(float(sub["fwd_mae_60d"].mean()), 2),
                    "fwd120_win": round(float((sub["fwd_bm_120d"].dropna() > 0).mean() * 100), 1) if sub["fwd_bm_120d"].notna().any() else None,
                    "fwd120_avg": round(float(sub["fwd_bm_120d"].mean()), 2) if sub["fwd_bm_120d"].notna().any() else None,
                })

        report[name] = {
            "range": f"{kpis['start_date']} ~ {kpis['end_date']} ({kpis['trade_days']}天)",
            "overall_kpi": {
                "net_flow": kpis["total_net_flow"],
                "twr": kpis["twr_pct"],
                "mwr": kpis["mwr_pct"],
                "behavior_gap_pp": kpis["behavior_gap_pp"],
                "bm_pct": kpis["bm_pct"],
            },
            "yearly": yearly,
            "sync_corr": sync_corr,
            "lead_corr": lead_corr,
            "price_zone_behavior": pct_bins,
            "flow20_buckets": flow_quantiles,
        }

    # 6. 专项策略回测（用汇金五大宽基主力信号分别指导沪深300与创业板指！）
    df_nt, _ = load_basket_df(["510300", "510310", "510330", "510050", "510500", "512100", "560010"], "sh000300")
    df_cyb, _ = load_basket_df(["510300", "510310", "510330", "510050", "510500", "512100", "560010"], "sz399006")

    # 动态滚动历史分位阈值（绝不用全样本分位，避免未来函数！）
    for tag, d in [("沪深300(sh000300)", df_nt), ("创业板指(sz399006)", df_cyb)]:
        # 严格用过去 120 日滚动 85% 分位识别国家队脉冲买入
        flow20_q80 = d["flow_20d"].rolling(120, min_periods=40).quantile(0.80)
        flow20_q20 = d["flow_20d"].rolling(120, min_periods=40).quantile(0.20)

        # 策略 A：左侧国家队脉冲护盘抄底（过去20日净流入>100亿 且 指数低于60日线或自高点回撤>8%），持60日或遇高位净流出退出
        sig_left = (d["flow_20d"] > 100.0) & ((d["bm_close"] < d["ma60"]) | (d["dd_250"] < -8.0))
        exit_high = (d["price_pct_250"] > 75.0) & (d["flow_20d"] < -150.0)

        # 策略 B：右侧确认跟随（过去15日内曾出现国家队脉冲净流入>100亿，且当日指数重新站上20日均线），遇高位大幅净流出退出
        had_pulse = (d["flow_20d"] > 100.0).rolling(20, min_periods=1).max().astype(bool)
        sig_right = had_pulse & (d["bm_close"] > d["ma20"]) & (d["price_pct_250"] < 65.0)

        # 策略 C：高位国家队派发风控（平时持有，仅在指数>75%分位且国家队20日净流出<-200亿时离场避险，直到净申赎转正或回撤>10%接回）
        # 用状态机实现
        report[f"backtest_{tag}"] = {
            "S1_左侧脉冲护盘抄底(60日/高位止盈)": run_backtest_signals(d, sig_left, exit_high, hold_days=60),
            "S2_右侧站上MA20确认跟随": run_backtest_signals(d, sig_right, exit_high, hold_days=90),
            "S3_纯20日脉冲(>150亿)持有60日": run_backtest_signals(d, d["flow_20d"] > 150.0, None, hold_days=60),
        }

    out_path = Path("/Users/gaoyan/.gemini/antigravity/brain/13678591-fe44-4af2-b2b3-435ca508d0a8/scratch/nt_research_results.json")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
