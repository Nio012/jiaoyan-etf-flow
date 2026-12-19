#!/usr/bin/env python3
"""将本地 SQLite ETF 数据打包为纯静态公开站点（dist_public/）。

生成内容：
  dist_public/
    ├── index.html            # 纯静态版椒盐研究 ETF 申赎看板（零后端依赖）
    ├── engine.js             # 纯前端量化计算引擎（与 backend/analytics.py 同口径）
    └── data/
        └── etf_bundle.json   # 紧凑对齐的日频份额、净值与基准指数数据包
"""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from backend.analytics import get_catalog
from backend.db import get_conn

DIST_DIR = ROOT / "dist_public"
DATA_OUT = DIST_DIR / "data"
PUBLIC_SRC = ROOT / "public_src"


def build_bundle() -> dict:
    catalog = get_catalog()
    with get_conn() as conn:
        # 统一交易日历（以沪深300为准，覆盖全部有效区间）
        cal_rows = conn.execute(
            "SELECT trade_date FROM index_daily WHERE code='sh000300' ORDER BY trade_date"
        ).fetchall()
        dates = [r["trade_date"] for r in cal_rows]
        date_idx = {d: i for i, d in enumerate(dates)}
        n_dates = len(dates)

        # 基准指数收盘价序列（按 dates 对齐）
        bm_series: dict[str, list[float | None]] = {}
        for bm in catalog["benchmarks"]:
            code = bm["code"]
            arr: list[float | None] = [None] * n_dates
            rows = conn.execute(
                "SELECT trade_date, close FROM index_daily WHERE code=? ORDER BY trade_date",
                (code,),
            ).fetchall()
            for r in rows:
                idx = date_idx.get(r["trade_date"])
                if idx is not None:
                    arr[idx] = round(float(r["close"]), 3)
            bm_series[code] = arr

        # 每只 ETF 的日频份额(亿份)与单位净值(元)紧凑数组
        etf_series: dict[str, dict[str, list[float | None]]] = {}
        rows = conn.execute(
            """
            SELECT code, trade_date, shares, nav
            FROM etf_daily
            WHERE shares IS NOT NULL AND nav IS NOT NULL
            ORDER BY code, trade_date
            """
        ).fetchall()
        for r in rows:
            idx = date_idx.get(r["trade_date"])
            if idx is None:
                continue
            c = r["code"]
            if c not in etf_series:
                etf_series[c] = {"s": [None] * n_dates, "n": [None] * n_dates}
            etf_series[c]["s"][idx] = round(float(r["shares"]) / 1e8, 6)
            etf_series[c]["n"][idx] = round(float(r["nav"]), 4)

    return {
        "version": "1.0",
        "catalog": catalog,
        "dates": dates,
        "benchmarks": bm_series,
        "etfs": etf_series,
    }


def main() -> None:
    DIST_DIR.mkdir(parents=True, exist_ok=True)
    DATA_OUT.mkdir(parents=True, exist_ok=True)

    bundle = build_bundle()
    out_json = DATA_OUT / "etf_bundle.json"
    out_json.write_text(json.dumps(bundle, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")

    # 复制静态前端源码到 dist_public
    for fname in ["index.html", "engine.js"]:
        src = PUBLIC_SRC / fname
        if src.exists():
            shutil.copy2(src, DIST_DIR / fname)

    size_kb = out_json.stat().st_size / 1024.0
    print(f"静态公开站构建完成: {DIST_DIR}")
    print(f"  数据包: {out_json} ({size_kb:.1f} KB, {len(bundle['dates'])} 个交易日, {len(bundle['etfs'])} 只 ETF)")


if __name__ == "__main__":
    main()
