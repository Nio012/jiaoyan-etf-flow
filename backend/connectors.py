"""ETF 申赎数据连接器：复用 a_share_research_advisor 直连规范。

数据源矩阵：
1. 上交所官方 ETF 每日份额 API（query.sse.com.cn）：支持任意历史交易日，精准无误差。
2. 深交所官方 ETF 最新份额 API（fund.szse.cn）：每日增量落盘；若配置 TUSHARE_TOKEN 则自动回补深市历史日频份额。
3. 东方财富/天天基金历史单位净值 API（api.fund.eastmoney.com/f10/lsjz）：全市场沪深 ETF 每日单位净值与累计净值。
4. 新浪财经基准指数日线（via akshare.stock_zh_index_daily）：沪深300、上证指数、中证500、中证1000、科创50、创业板指。
"""

from __future__ import annotations

import logging
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta
from typing import Any

import pandas as pd
import requests

from .config import get_tushare_token, load_universe
from .db import (
    get_conn,
    init_db,
    record_sync_log,
    upsert_etf_meta,
    upsert_etf_navs,
    upsert_etf_shares,
    upsert_index_daily,
)

logger = logging.getLogger("etf_flow.connectors")

UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
)


def _clear_proxies_env() -> None:
    for k in ["http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "all_proxy", "ALL_PROXY"]:
        os.environ.pop(k, None)


def _new_session(referer: str = "") -> requests.Session:
    s = requests.Session()
    s.trust_env = False
    headers = {"User-Agent": UA}
    if referer:
        headers["Referer"] = referer
    s.headers.update(headers)
    return s


def sync_universe_meta() -> list[dict[str, Any]]:
    """将 etf_universe.yaml 同步到 etf_meta 表。"""
    universe = load_universe()
    has_ts = bool(get_tushare_token())
    rows = []
    for item in universe["etfs"]:
        exch = item["exchange"].upper()
        rows.append(
            {
                "code": str(item["code"]),
                "exchange": exch,
                "name": item["name"],
                "category": item["category"],
                "sub_category": item["sub_category"],
                "nt_group": item.get("nt_group", ""),
                "is_nt": 1 if item.get("is_nt") else 0,
                "share_freq": "daily" if (exch == "SH" or has_ts) else "sz_incremental",
            }
        )
    upsert_etf_meta(rows)
    return rows


def fetch_benchmark_indices(start_date: str, end_date: str) -> list[str]:
    """增量拉取基准指数历史日线（已入库数据不重复写入），返回以沪深300为准的交易日历。"""
    _clear_proxies_env()
    import akshare as ak

    universe = load_universe()
    # 先查库里各基准已有的最大/最小日期
    with get_conn() as conn:
        bm_bounds = {
            r["code"]: (r["min_d"], r["max_d"])
            for r in conn.execute(
                "SELECT code, MIN(trade_date) AS min_d, MAX(trade_date) AS max_d FROM index_daily GROUP BY code"
            ).fetchall()
        }

    # 如果最近一个工作日已经在库里且覆盖 start_date，跳过网络请求
    today_str = datetime.now().strftime("%Y-%m-%d")
    for bm in universe["benchmarks"]:
        code = bm["code"]
        min_d, max_d = bm_bounds.get(code, (None, None))
        # 计算本地是否已足够新（最近 1~3 天内有数据且满足起始覆盖；周末自动宽容到周五）
        weekday = datetime.now().weekday()  # 5=周六, 6=周日
        fresh_cutoff = (datetime.now() - timedelta(days=1 if weekday < 5 else (weekday - 3))).strftime("%Y-%m-%d")
        if min_d and max_d and min_d <= start_date and max_d >= min(end_date, fresh_cutoff):
            logger.info("基准指数 %s (%s) 本地已最新 (%s ~ %s)，跳过下载", bm["name"], code, min_d, max_d)
            continue
        try:
            df = ak.stock_zh_index_daily(symbol=code)
            if df is None or df.empty:
                continue
            df["date_str"] = pd.to_datetime(df["date"]).dt.strftime("%Y-%m-%d")
            df = df.sort_values("date_str")
            df["pct_chg"] = df["close"].pct_change() * 100.0
            sub = df[(df["date_str"] >= start_date) & (df["date_str"] <= end_date)]
            if max_d and min_d and min_d <= start_date:
                # 仅写入新增交易日
                sub = sub[sub["date_str"] > max_d]
            rows = [
                (code, r["date_str"], float(r["close"]), None if pd.isna(r["pct_chg"]) else float(r["pct_chg"]))
                for _, r in sub.iterrows()
            ]
            if rows:
                upsert_index_daily(rows)
            logger.info("基准指数 %s (%s) 增量写入: %d 条", bm["name"], code, len(rows))
        except Exception as e:
            logger.warning("基准指数 %s 拉取失败: %s", code, e)

    # 从本地持久化数据库读取完整交易日历
    with get_conn() as conn:
        cal_rows = conn.execute(
            "SELECT trade_date FROM index_daily WHERE code='sh000300' AND trade_date >= ? AND trade_date <= ? ORDER BY trade_date",
            (start_date, end_date),
        ).fetchall()
    return [r["trade_date"] for r in cal_rows]


def _fetch_sse_single_day(trade_date: str, target_codes: set[str]) -> list[tuple[str, str, float, str]]:
    """拉取上交所单日全市场 ETF 份额，筛选目标标的池。"""
    s = _new_session("https://www.sse.com.cn/")
    url = "https://query.sse.com.cn/commonQuery.do"
    params = {
        "isPagination": "true",
        "pageHelp.pageSize": "10000",
        "pageHelp.pageNo": "1",
        "pageHelp.beginPage": "1",
        "pageHelp.cacheSize": "1",
        "pageHelp.endPage": "1",
        "sqlId": "COMMON_SSE_ZQPZ_ETFZL_XXPL_ETFGM_SEARCH_L",
        "STAT_DATE": trade_date,
    }
    for attempt in range(3):
        try:
            r = s.get(url, params=params, timeout=12)
            if r.status_code != 200:
                time.sleep(0.4 * (attempt + 1))
                continue
            data = r.json().get("result", [])
            out: list[tuple[str, str, float, str]] = []
            for item in data:
                code = str(item.get("SEC_CODE", "")).strip()
                if code not in target_codes:
                    continue
                vol_str = item.get("TOT_VOL")
                if vol_str is None or vol_str == "":
                    continue
                # 上交所 TOT_VOL 单位为“万份”，转换为“份”
                shares = float(str(vol_str).replace(",", "")) * 10000.0
                stat_dt = str(item.get("STAT_DATE", trade_date)).strip()
                out.append((code, stat_dt, shares, "sse_official"))
            return out
        except Exception:
            time.sleep(0.5 * (attempt + 1))
    return []


def sync_sse_shares(trade_dates: list[str], sh_codes: set[str], force: bool = False) -> int:
    """并发增量拉取上交所 ETF 每日份额（仅补拉缺失日期，已完整落盘日期零请求）。"""
    if not trade_dates or not sh_codes:
        return 0

    existing_dates: set[str] = set()
    if not force:
        placeholders = ",".join("?" for _ in sh_codes)
        with get_conn() as conn:
            rows = conn.execute(
                f"""
                SELECT trade_date, COUNT(*) AS cnt
                FROM etf_daily
                WHERE share_source = 'sse_official' AND shares IS NOT NULL
                  AND code IN ({placeholders})
                GROUP BY trade_date
                HAVING cnt >= ?
                """,
                [*sh_codes, max(10, int(len(sh_codes) * 0.92))],
            ).fetchall()
            existing_dates = {r["trade_date"] for r in rows}

    todo_dates = [d for d in trade_dates if d not in existing_dates]
    if not todo_dates:
        logger.info("上交所 ETF 份额已是最新，无需补拉")
        return 0

    logger.info("开始并发拉取上交所 ETF 份额: %d 个交易日 (跳过已缓存 %d 天)", len(todo_dates), len(existing_dates))
    all_rows: list[tuple[str, str, float, str]] = []
    with ThreadPoolExecutor(max_workers=8) as pool:
        futs = {pool.submit(_fetch_sse_single_day, d, sh_codes): d for d in todo_dates}
        for idx, fut in enumerate(as_completed(futs), 1):
            res = fut.result()
            if res:
                all_rows.extend(res)
            if idx % 40 == 0 or idx == len(todo_dates):
                logger.info("上交所份额进度: %d / %d (已收集 %d 条)", idx, len(todo_dates), len(all_rows))

    if all_rows:
        upsert_etf_shares(all_rows)
    return len(all_rows)


def sync_szse_shares(sz_codes: set[str], start_date: str, end_date: str) -> int:
    """同步深市 ETF 份额：优先 Tushare Pro 历史日频，否则拉取深交所当日官方最新份额 + 东财季报基准。"""
    if not sz_codes:
        return 0

    token = get_tushare_token()
    if token:
        try:
            import tushare as ts

            pro = ts.pro_api(token)
            sd = start_date.replace("-", "")
            ed = end_date.replace("-", "")
            rows: list[tuple[str, str, float, str]] = []
            for code in sz_codes:
                df = pro.fund_share(ts_code=f"{code}.SZ", start_date=sd, end_date=ed)
                if df is not None and not df.empty:
                    for _, r in df.iterrows():
                        dt = f"{r['trade_date'][:4]}-{r['trade_date'][4:6]}-{r['trade_date'][6:8]}"
                        # Tushare fund_share fd_share 单位为万份
                        rows.append((code, dt, float(r["fd_share"]) * 10000.0, "tushare_sz"))
            if rows:
                upsert_etf_shares(rows)
                logger.info("通过 Tushare Pro 同步深市 ETF 历史份额: %d 条", len(rows))
                return len(rows)
        except Exception as e:
            logger.warning("Tushare 深市份额拉取失败，降级为深交所官方最新份额: %s", e)

    # 降级：拉取深交所官网最新一日官方份额（每日定时同步即可累积日频序列）
    _clear_proxies_env()
    import akshare as ak

    rows_sz: list[tuple[str, str, float, str]] = []
    try:
        df_sz = ak.fund_etf_scale_szse()
        # 获取最近交易日
        with get_conn() as conn:
            row = conn.execute("SELECT MAX(trade_date) AS max_d FROM index_daily WHERE code='sh000300'").fetchone()
            latest_dt = row["max_d"] if row and row["max_d"] else datetime.now().strftime("%Y-%m-%d")
        sub = df_sz[df_sz["基金代码"].isin(sz_codes)]
        for _, r in sub.iterrows():
            if pd.notna(r["基金份额"]):
                rows_sz.append((str(r["基金代码"]), latest_dt, float(r["基金份额"]), "szse_latest"))
        if rows_sz:
            upsert_etf_shares(rows_sz)
            logger.info("同步深交所最新官方份额 (%s): %d 只", latest_dt, len(rows_sz))
    except Exception as e:
        logger.warning("深交所最新份额拉取失败: %s", e)

    return len(rows_sz)


def _fetch_em_nav_single(code: str, start_date: str, end_date: str) -> list[tuple[str, str, float, float | None, float | None]]:
    """拉取单只 ETF 的东方财富/天天基金历史单位净值（东财接口单页上限 20 条，自动翻页）。"""
    s = _new_session("https://fundf10.eastmoney.com/")
    url = "https://api.fund.eastmoney.com/f10/lsjz"
    out: list[tuple[str, str, float, float | None, float | None]] = []
    page = 1
    page_size = 20
    while True:
        params = {
            "fundCode": code,
            "pageIndex": page,
            "pageSize": page_size,
            "startDate": start_date,
            "endDate": end_date,
        }
        ok = False
        for attempt in range(3):
            try:
                r = s.get(url, params=params, timeout=12)
                if r.status_code != 200:
                    time.sleep(0.3 * (attempt + 1))
                    continue
                payload = r.json()
                data = (payload.get("Data") or {}).get("LSJZList") or []
                total_count = int(payload.get("TotalCount") or 0)
                for item in data:
                    dt = str(item.get("FSRQ") or "").strip()
                    dwjz = item.get("DWJZ")
                    ljjz = item.get("LJJZ")
                    jzzzl = item.get("JZZZL")
                    if not dt or not dwjz:
                        continue
                    try:
                        nav = float(dwjz)
                    except ValueError:
                        continue
                    acc_nav = float(ljjz) if ljjz not in (None, "") else None
                    pct = float(jzzzl) if jzzzl not in (None, "") else None
                    out.append((code, dt, nav, acc_nav, pct))
                ok = True
                if not data or len(out) >= total_count or page >= 30:
                    return out
                page += 1
                break
            except Exception:
                time.sleep(0.4 * (attempt + 1))
        if not ok:
            break
    return out


def sync_etf_navs(codes: list[str], start_date: str, end_date: str, latest_trade_date: str | None = None) -> int:
    """并发断点增量拉取目标 ETF 每日单位净值（已落盘历史净值绝不重复下载）。"""
    with get_conn() as conn:
        bounds = {
            r["code"]: (r["min_d"], r["max_d"])
            for r in conn.execute(
                "SELECT code, MIN(trade_date) AS min_d, MAX(trade_date) AS max_d FROM etf_daily WHERE nav IS NOT NULL GROUP BY code"
            ).fetchall()
        }

    target_end = latest_trade_date or end_date
    tasks: list[tuple[str, str, str]] = []
    skipped = 0
    for code in codes:
        min_d, max_d = bounds.get(code, (None, None))
        if min_d and max_d:
            # 历史已覆盖且最新交易日已入库 -> 完全跳过
            if max_d >= target_end and min_d <= start_date:
                skipped += 1
                continue
            # 仅补尾部增量（从已有最大日期的次日开始）
            if min_d <= start_date and max_d < target_end:
                next_dt = (datetime.strptime(max_d, "%Y-%m-%d") + timedelta(days=1)).strftime("%Y-%m-%d")
                tasks.append((code, next_dt, end_date))
                continue
            # 历史更早部分未覆盖但尾部已最新 -> 仅补头部缺失
            if max_d >= target_end and min_d > start_date:
                prev_dt = (datetime.strptime(min_d, "%Y-%m-%d") - timedelta(days=1)).strftime("%Y-%m-%d")
                if prev_dt >= start_date:
                    tasks.append((code, start_date, prev_dt))
                else:
                    skipped += 1
                continue
        tasks.append((code, start_date, end_date))

    if not tasks:
        logger.info("全部 %d 只 ETF 净值本地均已是最新，跳过下载（0 请求）", skipped)
        return 0

    logger.info("开始断点增量拉取净值: 需更新 %d 只，跳过已最新 %d 只", len(tasks), skipped)
    all_rows: list[tuple[str, str, float, float | None, float | None]] = []
    with ThreadPoolExecutor(max_workers=6) as pool:
        futs = {pool.submit(_fetch_em_nav_single, c, sd, ed): c for c, sd, ed in tasks}
        for idx, fut in enumerate(as_completed(futs), 1):
            res = fut.result()
            if res:
                all_rows.extend(res)
            if idx % 20 == 0 or idx == len(tasks):
                logger.info("净值增量进度: %d / %d (新增 %d 条)", idx, len(tasks), len(all_rows))
    if all_rows:
        upsert_etf_navs(all_rows)
    return len(all_rows)


def run_full_sync(days: int = 380, force_sse: bool = False) -> dict[str, Any]:
    """一键执行断点增量同步（仅下载缺失/新增交易日，绝不重复下载已保存数据）。"""
    init_db()
    meta_rows = sync_universe_meta()
    end_dt = datetime.now()
    start_dt = end_dt - timedelta(days=days)
    start_str = start_dt.strftime("%Y-%m-%d")
    end_str = end_dt.strftime("%Y-%m-%d")

    trade_dates = fetch_benchmark_indices(start_str, end_str)
    latest_td = trade_dates[-1] if trade_dates else end_str
    sh_codes = {r["code"] for r in meta_rows if r["exchange"] == "SH"}
    sz_codes = {r["code"] for r in meta_rows if r["exchange"] == "SZ"}
    all_codes = [r["code"] for r in meta_rows]

    sse_cnt = sync_sse_shares(trade_dates, sh_codes, force=force_sse)
    szse_cnt = sync_szse_shares(sz_codes, start_str, end_str)
    nav_cnt = sync_etf_navs(all_codes, start_str, end_str, latest_trade_date=latest_td)

    # 统一重算一次 aum（确保先写 nav 后写 shares 或反之都一致）
    with get_conn() as conn:
        conn.execute(
            """
            UPDATE etf_daily
            SET aum = shares * nav / 100000000.0
            WHERE shares IS NOT NULL AND nav IS NOT NULL
            """
        )

    detail = (
        f"区间 {start_str}~{end_str} | 交易日 {len(trade_dates)} 天 | "
        f"上交所份额写入 {sse_cnt} 条 | 深交所份额写入 {szse_cnt} 条 | 净值写入 {nav_cnt} 条"
    )
    record_sync_log("success", detail)
    logger.info("同步完成: %s", detail)
    return {
        "status": "success",
        "start_date": start_str,
        "end_date": end_str,
        "trade_days": len(trade_dates),
        "sse_rows": sse_cnt,
        "szse_rows": szse_cnt,
        "nav_rows": nav_cnt,
        "detail": detail,
    }
