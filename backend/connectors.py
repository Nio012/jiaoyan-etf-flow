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


def expected_latest_trade_date(now: datetime | None = None) -> str:
    """估算当前时刻期望的最新已收盘交易日（周一至周五 15:00 后为当日，盘中及周末回退至上一工作日）。"""
    cur = now or datetime.now()
    wd = cur.weekday()  # 0=周一 ... 4=周五, 5=周六, 6=周日
    if wd == 5:
        target = cur - timedelta(days=1)
    elif wd == 6:
        target = cur - timedelta(days=2)
    elif cur.hour >= 15:
        target = cur
    else:
        target = cur - timedelta(days=3 if wd == 0 else 1)
    return target.strftime("%Y-%m-%d")


def fetch_benchmark_indices(
    start_date: str,
    end_date: str,
    force_check: bool = False,
    now: datetime | None = None,
) -> list[str]:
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

    # 目标最新收盘交易日：工作日 15:00 后即为今天，避免周二至周五收盘后错误跳过当日拉取
    expected_dt = min(end_date, expected_latest_trade_date(now))
    for bm in universe["benchmarks"]:
        code = bm["code"]
        min_d, max_d = bm_bounds.get(code, (None, None))
        if not force_check and min_d and max_d and min_d <= start_date and max_d >= expected_dt:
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


def _resolve_szse_snapshot_date(
    sub: pd.DataFrame,
    candidate_date: str,
    existing_latest: dict[str, tuple[str, float | None, float | None]],
) -> tuple[str | None, str]:
    """根据深交所快照的份额与净值比对库中最新记录，防止将未更新的旧份额错贴到新交易日。"""
    if sub is None or sub.empty:
        return None, "empty"

    same_as_prev = 0
    changed = 0
    matched_existing_dates: list[str] = []

    for _, r in sub.iterrows():
        code = str(r["基金代码"]).strip()
        if code not in existing_latest:
            continue
        prev_dt, prev_shares, prev_nav = existing_latest[code]
        cur_shares = float(r["基金份额"]) if pd.notna(r["基金份额"]) else None
        cur_nav = float(r["净值"]) if ("净值" in r and pd.notna(r["净值"])) else None
        if cur_shares is None:
            continue

        shares_same = prev_shares is not None and abs(cur_shares - prev_shares) < 1.0
        nav_same = (
            prev_nav is not None
            and cur_nav is not None
            and abs(cur_nav - prev_nav) < 1e-4
        )
        if shares_same and (cur_nav is None or prev_nav is None or nav_same):
            same_as_prev += 1
            matched_existing_dates.append(prev_dt)
        else:
            changed += 1

    # 若有可比样本且所有可比标的份额与净值都与库里最新记录一致，说明深交所官网尚未滚动到新日期
    if same_as_prev >= 3 and changed == 0:
        latest_prev = max(matched_existing_dates) if matched_existing_dates else ""
        if latest_prev and candidate_date > latest_prev:
            return None, f"unchanged_from_{latest_prev}"
        return latest_prev or candidate_date, "already_latest"

    return candidate_date, "updated"


def sync_szse_shares(
    sz_codes: set[str],
    start_date: str,
    end_date: str,
    target_date: str | None = None,
) -> int:
    """同步深市 ETF 份额：优先 Tushare Pro 历史日频，否则拉取深交所当日官方最新份额并校验日期防串日。"""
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

    # 降级：拉取深交所官网最新一日官方份额，并基于份额/净值变化防串日落盘
    _clear_proxies_env()
    import akshare as ak

    rows_sz: list[tuple[str, str, float, str]] = []
    try:
        df_sz = ak.fund_etf_scale_szse()
        placeholders = ",".join("?" for _ in sz_codes)
        with get_conn() as conn:
            row = conn.execute("SELECT MAX(trade_date) AS max_d FROM index_daily WHERE code='sh000300'").fetchone()
            index_max = row["max_d"] if row and row["max_d"] else datetime.now().strftime("%Y-%m-%d")
            candidate_dt = max(index_max, target_date) if target_date else index_max
            latest_rows = conn.execute(
                f"""
                SELECT d.code, d.trade_date, d.shares, d.nav
                FROM etf_daily d
                INNER JOIN (
                    SELECT code, MAX(trade_date) AS max_dt
                    FROM etf_daily
                    WHERE code IN ({placeholders}) AND shares IS NOT NULL
                    GROUP BY code
                ) m ON d.code = m.code AND d.trade_date = m.max_dt
                """,
                list(sz_codes),
            ).fetchall()
        existing_latest = {
            r["code"]: (r["trade_date"], r["shares"], r["nav"])
            for r in latest_rows
        }

        sub = df_sz[df_sz["基金代码"].isin(sz_codes)]
        resolved_dt, reason = _resolve_szse_snapshot_date(sub, candidate_dt, existing_latest)
        if resolved_dt is None:
            logger.info("深交所官网份额尚未更新至 %s（原因: %s），跳过写入避免串日", candidate_dt, reason)
            return 0
        if reason == "already_latest":
            logger.info("深交所最新官方份额 (%s) 本地已一致，无需重复写入", resolved_dt)
            return 0

        for _, r in sub.iterrows():
            if pd.notna(r["基金份额"]):
                rows_sz.append((str(r["基金代码"]), resolved_dt, float(r["基金份额"]), "szse_latest"))
        if rows_sz:
            upsert_etf_shares(rows_sz)
            logger.info("同步深交所最新官方份额 (%s): %d 只", resolved_dt, len(rows_sz))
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


def _query_source_freshness(sh_codes: set[str], sz_codes: set[str]) -> dict[str, str | None]:
    """查询各数据源在本地 SQLite 中已落盘的最新日期。"""
    with get_conn() as conn:
        idx_row = conn.execute("SELECT MAX(trade_date) AS max_d FROM index_daily WHERE code='sh000300'").fetchone()
        nav_row = conn.execute("SELECT MAX(trade_date) AS max_d FROM etf_daily WHERE nav IS NOT NULL").fetchone()
        complete_row = conn.execute(
            "SELECT MAX(trade_date) AS max_d FROM etf_daily WHERE shares IS NOT NULL AND nav IS NOT NULL"
        ).fetchone()

        sse_latest = None
        if sh_codes:
            ph = ",".join("?" for _ in sh_codes)
            r = conn.execute(
                f"SELECT MAX(trade_date) AS max_d FROM etf_daily WHERE shares IS NOT NULL AND code IN ({ph})",
                list(sh_codes),
            ).fetchone()
            sse_latest = r["max_d"] if r else None

        szse_latest = None
        if sz_codes:
            ph = ",".join("?" for _ in sz_codes)
            r = conn.execute(
                f"SELECT MAX(trade_date) AS max_d FROM etf_daily WHERE shares IS NOT NULL AND code IN ({ph})",
                list(sz_codes),
            ).fetchone()
            szse_latest = r["max_d"] if r else None

    return {
        "index_latest_date": idx_row["max_d"] if idx_row else None,
        "sse_latest_date": sse_latest,
        "szse_latest_date": szse_latest,
        "nav_latest_date": nav_row["max_d"] if nav_row else None,
        "complete_latest_date": complete_row["max_d"] if complete_row else None,
    }


def run_full_sync(
    days: int = 380,
    force_sse: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    """一键执行断点增量同步（仅下载缺失/新增交易日，绝不重复下载已保存数据）。"""
    init_db()
    meta_rows = sync_universe_meta()
    end_dt = now or datetime.now()
    start_dt = end_dt - timedelta(days=days)
    start_str = start_dt.strftime("%Y-%m-%d")
    end_str = end_dt.strftime("%Y-%m-%d")
    target_date = min(end_str, expected_latest_trade_date(end_dt))

    trade_dates = fetch_benchmark_indices(start_str, end_str, force_check=True, now=end_dt)
    latest_td = trade_dates[-1] if trade_dates else target_date
    # 即使基准指数日线晚于交易所/净值片刻更新，也主动探测期望收盘日
    sse_probe_dates = list(trade_dates)
    if target_date not in sse_probe_dates and target_date >= start_str:
        sse_probe_dates.append(target_date)
    effective_target = max(latest_td, target_date)

    sh_codes = {r["code"] for r in meta_rows if r["exchange"] == "SH"}
    sz_codes = {r["code"] for r in meta_rows if r["exchange"] == "SZ"}
    all_codes = [r["code"] for r in meta_rows]

    nav_cnt = sync_etf_navs(all_codes, start_str, end_str, latest_trade_date=effective_target)
    sse_cnt = sync_sse_shares(sse_probe_dates, sh_codes, force=force_sse)
    szse_cnt = sync_szse_shares(sz_codes, start_str, end_str, target_date=effective_target)

    # 统一重算一次 aum（确保先写 nav 后写 shares 或反之都一致）
    with get_conn() as conn:
        conn.execute(
            """
            UPDATE etf_daily
            SET aum = shares * nav / 100000000.0
            WHERE shares IS NOT NULL AND nav IS NOT NULL
            """
        )

    freshness = _query_source_freshness(sh_codes, sz_codes)
    pending_sources: list[str] = []
    if (freshness["index_latest_date"] or "") < target_date:
        pending_sources.append("基准指数")
    if (freshness["sse_latest_date"] or "") < target_date:
        pending_sources.append("上交所份额")
    if (freshness["szse_latest_date"] or "") < target_date:
        pending_sources.append("深交所份额")
    if (freshness["nav_latest_date"] or "") < target_date:
        pending_sources.append("基金净值")

    complete_latest = freshness["complete_latest_date"] or ""
    is_up_to_date = bool(complete_latest and complete_latest >= target_date and not pending_sources)

    if is_up_to_date:
        user_message = (
            f"已更新至最新交易日 {complete_latest}"
            f"（本次新增：上交所份额 {sse_cnt} 条、深交所份额 {szse_cnt} 条、单位净值 {nav_cnt} 条）。"
        )
    else:
        pending_txt = "、".join(pending_sources) if pending_sources else "当日完整口径"
        user_message = (
            f"当前完整数据截至 {complete_latest or '未知'}；{target_date} 的【{pending_txt}】"
            f"上游尚未发布（交易所 ETF 份额与基金净值通常于交易日 18:00–20:30 陆续公布，届时再次点击即可增量补齐）。"
        )

    detail = (
        f"区间 {start_str}~{end_str} | 目标日 {target_date} | 完整截至 {complete_latest or '-'} | "
        f"上交所份额写入 {sse_cnt} 条 | 深交所份额写入 {szse_cnt} 条 | 净值写入 {nav_cnt} 条"
    )
    record_sync_log("success", detail)
    logger.info("同步完成: %s", detail)
    return {
        "status": "success",
        "today": end_str,
        "target_date": target_date,
        "start_date": start_str,
        "end_date": end_str,
        "trade_days": len(trade_dates),
        "sse_rows": sse_cnt,
        "szse_rows": szse_cnt,
        "nav_rows": nav_cnt,
        "is_up_to_date": is_up_to_date,
        "pending_sources": pending_sources,
        "user_message": user_message,
        **freshness,
        "detail": detail,
    }
