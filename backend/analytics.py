"""ETF 申赎看板核心量化计算引擎。

严格遵循金融工程口径：
1. 会计恒等式：ΔAUM_t = NetFlow_t + MarketPnL_t
2. 时间加权收益率（TWR）：基于前日规模加权的日净值收益率连乘
3. 资金加权收益率（MWR）：Modified Dietz 动态时间加权投入资本法
4. 过去 N 日净申赎 vs 未来 M 日累计收益：严格对齐交易日历，尾部 M 日截断，零未来函数
"""

from __future__ import annotations

import math
from typing import Any

import numpy as np
import pandas as pd

from .config import load_universe
from .db import get_conn, get_latest_sync_info


def _safe_float(val: Any, ndigits: int = 4) -> float | None:
    if val is None:
        return None
    try:
        f = float(val)
        if math.isnan(f) or math.isinf(f):
            return None
        return round(f, ndigits)
    except (TypeError, ValueError):
        return None


def get_catalog() -> dict[str, Any]:
    """返回左侧分类树、国家队快捷池、基准列表与数据同步状态。"""
    universe = load_universe()
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT m.code, m.exchange, m.name, m.category, m.sub_category, m.nt_group, m.is_nt, m.share_freq,
                   COUNT(CASE WHEN d.shares IS NOT NULL AND d.nav IS NOT NULL THEN 1 END) AS valid_days,
                   MAX(CASE WHEN d.shares IS NOT NULL AND d.nav IS NOT NULL THEN d.trade_date END) AS latest_date,
                   (SELECT d2.aum FROM etf_daily d2 WHERE d2.code = m.code AND d2.aum IS NOT NULL ORDER BY d2.trade_date DESC LIMIT 1) AS latest_aum
            FROM etf_meta m
            LEFT JOIN etf_daily d ON m.code = d.code
            GROUP BY m.code
            ORDER BY m.is_nt DESC, latest_aum DESC, m.code ASC
            """
        ).fetchall()

    etfs = []
    for r in rows:
        etfs.append(
            {
                "code": r["code"],
                "exchange": r["exchange"],
                "name": r["name"],
                "category": r["category"],
                "sub_category": r["sub_category"],
                "nt_group": r["nt_group"] or "",
                "is_nt": bool(r["is_nt"]),
                "share_freq": r["share_freq"],
                "valid_days": int(r["valid_days"] or 0),
                "has_daily_history": int(r["valid_days"] or 0) >= 10,
                "latest_date": r["latest_date"],
                "latest_aum": _safe_float(r["latest_aum"], 2),
            }
        )

    # 构建分类树：category -> sub_category -> etfs
    tree: dict[str, dict[str, list[dict[str, Any]]]] = {}
    for e in etfs:
        cat = e["category"]
        sub = e["sub_category"]
        tree.setdefault(cat, {}).setdefault(sub, []).append(e)

    # 国家队预设快捷池
    nt_presets = [
        {
            "id": "nt_all_sh",
            "label": "国家队核心全池(日频)",
            "desc": "汇金核心宽基 + 科创 + 央企红利（沪市日频官方全覆盖）",
            "codes": [e["code"] for e in etfs if e["is_nt"] and e["has_daily_history"]],
        },
        {
            "id": "nt_hs300",
            "label": "汇金沪深300三巨头",
            "desc": "510300 华泰柏瑞 / 510310 易方达 / 510330 华夏",
            "codes": [c for c in ["510300", "510310", "510330"] if any(e["code"] == c for e in etfs)],
        },
        {
            "id": "nt_core_broad",
            "label": "汇金五大宽基主力",
            "desc": "沪深300 + 上证50 + 中证500 + 中证1000",
            "codes": [
                c
                for c in ["510300", "510310", "510330", "510050", "510500", "512100", "560010"]
                if any(e["code"] == c for e in etfs)
            ],
        },
        {
            "id": "nt_star",
            "label": "科创板主力",
            "desc": "588000 科创50 / 588080 易方达科创50 / 588100 科创100",
            "codes": [c for c in ["588000", "588080", "588100"] if any(e["code"] == c for e in etfs)],
        },
        {
            "id": "nt_double_chuang",
            "label": "双创50(创业代理)",
            "desc": "沪市官方日频：588300 / 588380 / 588310（含宁德/迈瑞/中际旭创等创业板权重）",
            "codes": [c for c in ["588300", "588380", "588310"] if any(e["code"] == c for e in etfs)],
        },
        {
            "id": "nt_dividend",
            "label": "央企与红利防御",
            "desc": "红利ETF / 红利低波 / 央企科技 / 央企股东回报",
            "codes": [
                c
                for c in ["510880", "512890", "515960", "515950", "512950"]
                if any(e["code"] == c for e in etfs)
            ],
        },
        {
            "id": "sector_tech",
            "label": "科技与半导体",
            "desc": "半导体 / 芯片 / 通信 / AI / 机器人",
            "codes": [
                e["code"]
                for e in etfs
                if e["sub_category"] in ("半导体/芯片", "科技/AI") and e["has_daily_history"]
            ],
        },
    ]

    return {
        "sync_info": get_latest_sync_info(),
        "benchmarks": universe["benchmarks"],
        "etfs": etfs,
        "tree": tree,
        "presets": nt_presets,
    }


def analyze_etf_flow(
    codes: list[str],
    start_date: str | None = None,
    end_date: str | None = None,
    benchmark: str = "sh000300",
    flow_window: int = 20,
    fwd_window: int = 20,
) -> dict[str, Any]:
    """计算所选 ETF 篮子的完整面板数据（7 张 KPI 卡 + 8 张图 + 明细表）。"""
    clean_codes = sorted({c.strip() for c in codes if c.strip()})
    if not clean_codes:
        raise ValueError("请至少选择 1 只 ETF")

    placeholders = ",".join("?" for _ in clean_codes)
    with get_conn() as conn:
        meta_rows = conn.execute(
            f"SELECT code, exchange, name, category, sub_category, nt_group, is_nt, share_freq FROM etf_meta WHERE code IN ({placeholders})",
            clean_codes,
        ).fetchall()
        meta_map = {r["code"]: dict(r) for r in meta_rows}

        # 确定可用日期范围
        date_bounds = conn.execute(
            f"""
            SELECT MIN(trade_date) AS min_d, MAX(trade_date) AS max_d
            FROM etf_daily
            WHERE code IN ({placeholders}) AND shares IS NOT NULL AND nav IS NOT NULL
            """,
            clean_codes,
        ).fetchone()
        if not date_bounds or not date_bounds["min_d"]:
            raise ValueError("所选 ETF 暂无已同步的日频份额与净值数据，请先执行数据同步")

        eff_start = start_date or date_bounds["min_d"]
        eff_end = end_date or date_bounds["max_d"]

        # 往前多取 1 个交易日，以便区间首日也能计算精准的日净申赎和日净值涨跌
        prev_row = conn.execute(
            """
            SELECT MAX(trade_date) AS prev_d
            FROM index_daily
            WHERE code = 'sh000300' AND trade_date < ?
            """,
            (eff_start,),
        ).fetchone()
        query_start = prev_row["prev_d"] if prev_row and prev_row["prev_d"] else eff_start

        daily_rows = conn.execute(
            f"""
            SELECT code, trade_date, shares, nav, acc_nav, nav_pct, aum, share_source
            FROM etf_daily
            WHERE code IN ({placeholders})
              AND trade_date >= ? AND trade_date <= ?
              AND shares IS NOT NULL AND nav IS NOT NULL
            ORDER BY code, trade_date
            """,
            [*clean_codes, query_start, eff_end],
        ).fetchall()

        bm_rows = conn.execute(
            """
            SELECT trade_date, close, pct_chg
            FROM index_daily
            WHERE code = ? AND trade_date >= ? AND trade_date <= ?
            ORDER BY trade_date
            """,
            (benchmark, query_start, eff_end),
        ).fetchall()

    if not daily_rows:
        raise ValueError(f"在区间 {eff_start} ~ {eff_end} 内未查询到有效 ETF 数据")

    df = pd.DataFrame([dict(r) for r in daily_rows])
    df["shares_yi"] = df["shares"] / 1e8
    df["aum"] = df["shares_yi"] * df["nav"]

    # 识别缺少日频历史的标的（如未配 Tushare 的深市 ETF），给出透明提示而不污染日频序列
    warnings: list[str] = []
    valid_codes: list[str] = []
    for code in clean_codes:
        cnt = int((df["code"] == code).sum())
        if cnt < 2:
            nm = meta_map.get(code, {}).get("name", code)
            ex = meta_map.get(code, {}).get("exchange", "")
            warnings.append(
                f"{code} {nm}（{ex}）在所选区间仅有 {cnt} 条份额记录，已从日频申赎汇总中剔除（深市历史日频需配置 TUSHARE_TOKEN 或每日增量累积）。"
            )
        else:
            valid_codes.append(code)

    if not valid_codes:
        raise ValueError("所选 ETF 均缺少连续日频份额数据：" + "；".join(warnings))

    df = df[df["code"].isin(valid_codes)].copy()

    # 构建完整交易日历透视表并前向填充单只 ETF 偶发缺失日（如停牌/节假日错位），保证跨日差分不产生虚假跳变
    all_dates = sorted(df["trade_date"].unique().tolist())
    shares_piv = df.pivot(index="trade_date", columns="code", values="shares_yi").reindex(all_dates)
    nav_piv = df.pivot(index="trade_date", columns="code", values="nav").reindex(all_dates)

    # 仅在各自上市/首条记录之后前向填充，不向前外推
    shares_piv = shares_piv.ffill()
    nav_piv = nav_piv.ffill()
    aum_piv = shares_piv * nav_piv

    # 计算单只 ETF 日净申赎与净值涨跌盈亏（亿元）
    d_shares_piv = shares_piv.diff()
    net_flow_piv = d_shares_piv * nav_piv
    prev_aum_piv = aum_piv.shift(1)
    market_pnl_piv = aum_piv - prev_aum_piv - net_flow_piv

    # 截取用户请求区间 [eff_start, eff_end]
    mask = (shares_piv.index >= eff_start) & (shares_piv.index <= eff_end)
    dates = shares_piv.index[mask].tolist()
    if len(dates) < 2:
        raise ValueError("有效交易日不足 2 天，请扩大时间区间")

    s_aum = aum_piv.loc[dates].sum(axis=1)
    s_prev_aum = prev_aum_piv.loc[dates].sum(axis=1)
    s_shares = shares_piv.loc[dates].sum(axis=1)
    s_flow = net_flow_piv.loc[dates].fillna(0.0).sum(axis=1)
    s_pnl = market_pnl_piv.loc[dates].fillna(0.0).sum(axis=1)

    # 如果区间首日没有前一日基准（query_start == eff_start），首日申赎和盈亏置 0
    if query_start == eff_start:
        s_flow.iloc[0] = 0.0
        s_pnl.iloc[0] = 0.0
        s_prev_aum.iloc[0] = s_aum.iloc[0]

    s_cum_flow = s_flow.cumsum()
    s_cum_pnl = s_pnl.cumsum()

    # ── 时间加权收益率（TWR）与模拟净值规模 ─────────────────────────────────
    daily_twr = (s_pnl / s_prev_aum.replace(0, np.nan)).fillna(0.0)
    if query_start == eff_start:
        daily_twr.iloc[0] = 0.0
    twr_curve = (1.0 + daily_twr).cumprod() - 1.0  # 小数，如 0.1234 表示 +12.34%
    start_aum = float(s_prev_aum.iloc[0]) if s_prev_aum.iloc[0] > 0 else float(s_aum.iloc[0])
    sim_aum = start_aum * (1.0 + twr_curve)

    # ── 资金加权收益率（MWR，Modified Dietz 逐日演进）────────────────────────
    flows_arr = s_flow.to_numpy(dtype=float)
    cum_pnl_arr = s_cum_pnl.to_numpy(dtype=float)
    aum_arr = s_aum.to_numpy(dtype=float)
    n_days = len(dates)
    mwr_arr = np.zeros(n_days, dtype=float)
    for t in range(n_days):
        if t == 0:
            denom = start_aum if start_aum > 0 else aum_arr[0]
            mwr_arr[t] = cum_pnl_arr[0] / denom if denom > 0 else 0.0
        else:
            # 第 k 笔现金流（k=0..t）在区间 [0..t] 内停留的时间权重
            ks = np.arange(t + 1, dtype=float)
            weights = (t - ks + 0.5) / (t + 1.0)
            avg_cap = start_aum + float(np.dot(weights, flows_arr[: t + 1]))
            # 极端大额净赎回时保护分母不失真
            min_floor = max(start_aum * 0.25, float(np.mean(aum_arr[: t + 1])) * 0.5, 1e-6)
            denom = max(avg_cap, min_floor)
            mwr_arr[t] = cum_pnl_arr[t] / denom
    mwr_curve = pd.Series(mwr_arr, index=dates)
    behavior_gap = mwr_curve - twr_curve

    # ── 基准收益与超额收益 ──────────────────────────────────────────────────
    bm_df = pd.DataFrame([dict(r) for r in bm_rows]) if bm_rows else pd.DataFrame(columns=["trade_date", "close"])
    if not bm_df.empty:
        bm_ser = bm_df.set_index("trade_date")["close"].reindex(dates).ffill().bfill()
        bm_base = float(bm_ser.iloc[0]) if float(bm_ser.iloc[0]) > 0 else 1.0
        bm_curve = bm_ser / bm_base - 1.0
    else:
        bm_ser = pd.Series(1.0, index=dates)
        bm_curve = pd.Series(0.0, index=dates)
    excess_curve = twr_curve - bm_curve

    # ── 过去 N 日净申赎 vs 未来 M 日收益（滚动相关性 & 散点回归，零未来函数）─
    flow_w = max(2, min(120, int(flow_window)))
    fwd_w = max(2, min(120, int(fwd_window)))

    past_n_flow = s_flow.rolling(window=flow_w, min_periods=1).sum()
    past_n_flow_strict = s_flow.rolling(window=flow_w, min_periods=flow_w).sum()
    # 对应指数的过去 N 日滚动收益率（%）与组合过去 N 日滚动收益率（%）
    bm_rolling_n_ret = (bm_ser / bm_ser.shift(flow_w) - 1.0) * 100.0
    twr_factor = 1.0 + twr_curve
    twr_rolling_n_ret = (twr_factor / twr_factor.shift(flow_w) - 1.0) * 100.0
    fwd_m_ret = (twr_factor.shift(-fwd_w) / twr_factor - 1.0) * 100.0  # 百分比

    pair_df = pd.DataFrame({"past_flow": past_n_flow_strict, "fwd_ret": fwd_m_ret}, index=dates)
    valid_pairs = pair_df.dropna()

    # 滚动窗口相关性（默认 60 日，不足时自适应缩减）
    roll_corr_win = min(60, max(15, len(valid_pairs) // 3)) if len(valid_pairs) >= 15 else 15
    rolling_corr = pair_df["past_flow"].rolling(roll_corr_win, min_periods=max(10, roll_corr_win // 2)).corr(
        pair_df["fwd_ret"]
    )

    overall_corr: float | None = None
    reg_line: list[list[float]] = []
    pos_flow_win_rate: float | None = None
    pos_flow_avg_ret: float | None = None
    if len(valid_pairs) >= 5:
        x = valid_pairs["past_flow"].to_numpy(dtype=float)
        y = valid_pairs["fwd_ret"].to_numpy(dtype=float)
        if np.std(x) > 1e-9 and np.std(y) > 1e-9:
            overall_corr = float(np.corrcoef(x, y)[0, 1])
            slope, intercept = np.polyfit(x, y, 1)
            x_min, x_max = float(np.min(x)), float(np.max(x))
            reg_line = [
                [round(x_min, 2), round(slope * x_min + intercept, 2)],
                [round(x_max, 2), round(slope * x_max + intercept, 2)],
            ]
        pos_sub = valid_pairs[valid_pairs["past_flow"] > 0]
        if len(pos_sub) > 0:
            pos_flow_win_rate = float((pos_sub["fwd_ret"] > 0).mean() * 100.0)
            pos_flow_avg_ret = float(pos_sub["fwd_ret"].mean())

    # ── 顶部 7 张 KPI 卡片 ──────────────────────────────────────────────────
    end_aum = float(s_aum.iloc[-1])
    aum_change = end_aum - start_aum
    aum_change_pct = (aum_change / start_aum * 100.0) if start_aum > 0 else 0.0

    total_net_flow = float(s_cum_flow.iloc[-1])
    total_net_flow_pct = (total_net_flow / start_aum * 100.0) if start_aum > 0 else 0.0
    total_market_pnl = float(s_cum_pnl.iloc[-1])

    inflow_days = s_flow[s_flow > 0]
    outflow_days = s_flow[s_flow < 0]
    cum_inflow = float(inflow_days.sum()) if len(inflow_days) else 0.0
    max_inflow = float(inflow_days.max()) if len(inflow_days) else 0.0
    inflow_ratio = len(inflow_days) / n_days * 100.0

    cum_outflow = float(outflow_days.sum()) if len(outflow_days) else 0.0
    max_outflow = float(outflow_days.min()) if len(outflow_days) else 0.0
    outflow_ratio = len(outflow_days) / n_days * 100.0

    kpis = {
        "etf_count": len(valid_codes),
        "trade_days": n_days,
        "start_date": dates[0],
        "end_date": dates[-1],
        # 卡 1: 规模概览
        "start_aum": _safe_float(start_aum, 2),
        "end_aum": _safe_float(end_aum, 2),
        "aum_change": _safe_float(aum_change, 2),
        "aum_change_pct": _safe_float(aum_change_pct, 2),
        # 卡 2: 区间净申赎
        "total_net_flow": _safe_float(total_net_flow, 2),
        "total_net_flow_pct": _safe_float(total_net_flow_pct, 2),
        "share_change": _safe_float(float(s_shares.iloc[-1] - s_shares.iloc[0]), 2),
        # 卡 3: 规模变动拆解（净值涨跌贡献）
        "total_market_pnl": _safe_float(total_market_pnl, 2),
        "latest_day_flow": _safe_float(float(s_flow.iloc[-1]), 2),
        "latest_day_aum": _safe_float(end_aum, 2),
        # 卡 4: 净流入统计
        "cum_inflow": _safe_float(cum_inflow, 2),
        "max_inflow": _safe_float(max_inflow, 2),
        "inflow_day_ratio": _safe_float(inflow_ratio, 1),
        # 卡 5: 净流出统计
        "cum_outflow": _safe_float(cum_outflow, 2),
        "max_outflow": _safe_float(max_outflow, 2),
        "outflow_day_ratio": _safe_float(outflow_ratio, 1),
        # 卡 6: 投资者收益对比
        "twr_pct": _safe_float(float(twr_curve.iloc[-1] * 100.0), 2),
        "mwr_pct": _safe_float(float(mwr_curve.iloc[-1] * 100.0), 2),
        "behavior_gap_pp": _safe_float(float(behavior_gap.iloc[-1] * 100.0), 2),
        "bm_pct": _safe_float(float(bm_curve.iloc[-1] * 100.0), 2),
        "excess_pct": _safe_float(float(excess_curve.iloc[-1] * 100.0), 2),
        # 卡 7: 相关性信号
        "overall_corr": _safe_float(overall_corr, 3),
        "pos_flow_win_rate": _safe_float(pos_flow_win_rate, 1),
        "pos_flow_avg_ret": _safe_float(pos_flow_avg_ret, 2),
    }

    # ── 8 张图表时间序列 ────────────────────────────────────────────────────
    shares_ma20 = s_shares.rolling(20, min_periods=1).mean()
    scatter_points = [
        {
            "date": dt,
            "x": _safe_float(row["past_flow"], 2),
            "y": _safe_float(row["fwd_ret"], 2),
        }
        for dt, row in valid_pairs.iterrows()
    ]

    charts = {
        "dates": dates,
        "cum_net_flow": [_safe_float(v, 2) for v in s_cum_flow],
        "daily_net_flow": [_safe_float(v, 2) for v in s_flow],
        "shares": [_safe_float(v, 2) for v in s_shares],
        "shares_ma20": [_safe_float(v, 2) for v in shares_ma20],
        "aum": [_safe_float(v, 2) for v in s_aum],
        "sim_aum": [_safe_float(v, 2) for v in sim_aum],
        "twr_pct": [_safe_float(v * 100.0, 2) for v in twr_curve],
        "mwr_pct": [_safe_float(v * 100.0, 2) for v in mwr_curve],
        "behavior_gap_pct": [_safe_float(v * 100.0, 2) for v in behavior_gap],
        "bm_pct": [_safe_float(v * 100.0, 2) for v in bm_curve],
        "bm_close": [_safe_float(v, 2) for v in bm_ser],
        "excess_pct": [_safe_float(v * 100.0, 2) for v in excess_curve],
        "rolling_n_flow": [_safe_float(v, 2) for v in past_n_flow],
        "bm_rolling_n_ret": [_safe_float(v, 2) for v in bm_rolling_n_ret],
        "twr_rolling_n_ret": [_safe_float(v, 2) for v in twr_rolling_n_ret],
        "rolling_corr": [_safe_float(v, 3) for v in rolling_corr],
        "rolling_corr_window": roll_corr_win,
        "scatter_points": scatter_points,
        "scatter_reg_line": reg_line,
    }

    # ── 成分 ETF 明细表 ─────────────────────────────────────────────────────
    details = []
    for code in valid_codes:
        m = meta_map.get(code, {})
        c_aum = aum_piv[code].loc[dates]
        c_sh = shares_piv[code].loc[dates]
        c_nav = nav_piv[code].loc[dates]
        c_flow = net_flow_piv[code].loc[dates].fillna(0.0)
        if query_start == eff_start:
            c_flow.iloc[0] = 0.0
        sh_start = float(c_sh.dropna().iloc[0]) if not c_sh.dropna().empty else 0.0
        sh_end = float(c_sh.dropna().iloc[-1]) if not c_sh.dropna().empty else 0.0
        nav_start = float(c_nav.dropna().iloc[0]) if not c_nav.dropna().empty else 0.0
        nav_end = float(c_nav.dropna().iloc[-1]) if not c_nav.dropna().empty else 0.0
        aum_end = float(c_aum.dropna().iloc[-1]) if not c_aum.dropna().empty else 0.0
        details.append(
            {
                "code": code,
                "name": m.get("name", code),
                "category": m.get("category", ""),
                "sub_category": m.get("sub_category", ""),
                "nt_group": m.get("nt_group", ""),
                "is_nt": bool(m.get("is_nt")),
                "latest_nav": _safe_float(nav_end, 4),
                "latest_shares_yi": _safe_float(sh_end, 2),
                "latest_aum": _safe_float(aum_end, 2),
                "cum_net_flow": _safe_float(float(c_flow.sum()), 2),
                "latest_day_flow": _safe_float(float(c_flow.iloc[-1]), 2),
                "share_chg_pct": _safe_float(((sh_end - sh_start) / sh_start * 100.0) if sh_start > 0 else 0.0, 2),
                "nav_ret_pct": _safe_float(((nav_end - nav_start) / nav_start * 100.0) if nav_start > 0 else 0.0, 2),
            }
        )
    details.sort(key=lambda x: abs(x["cum_net_flow"] or 0.0), reverse=True)

    return {
        "params": {
            "codes": valid_codes,
            "start_date": dates[0],
            "end_date": dates[-1],
            "benchmark": benchmark,
            "flow_window": flow_w,
            "fwd_window": fwd_w,
        },
        "warnings": warnings,
        "kpis": kpis,
        "charts": charts,
        "details": details,
    }
