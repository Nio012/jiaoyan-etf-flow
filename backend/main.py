"""FastAPI 后端服务：提供 ETF 申赎分析 API、CSV 导出、一键增量同步与前端页面托管。"""

from __future__ import annotations

import csv
import io
import threading
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel

from .analytics import analyze_etf_flow, compute_timing_signals, get_catalog
from .connectors import run_full_sync
from .db import get_latest_sync_info, init_db

FRONTEND_DIR = Path(__file__).resolve().parent.parent / "frontend"
_SYNC_LOCK = threading.Lock()
_LAST_SYNC_RESULT: dict[str, Any] | None = None

app = FastAPI(title="国家队 ETF 申赎与资金流研究面板", version="1.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


class AnalyzeRequest(BaseModel):
    codes: list[str]
    start_date: str | None = None
    end_date: str | None = None
    benchmark: str = "sh000300"
    flow_window: int = 20
    fwd_window: int = 20


@app.on_event("startup")
def on_startup() -> None:
    init_db()


@app.get("/")
def serve_index() -> FileResponse:
    return FileResponse(
        FRONTEND_DIR / "index.html",
        headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
    )


@app.get("/api/health")
def api_health() -> dict[str, Any]:
    return {"ok": True, "service": "etf-flow-dashboard"}


@app.get("/api/catalog")
def api_catalog() -> dict[str, Any]:
    return get_catalog()


@app.get("/api/signals")
def api_signals(
    start_date: str | None = Query(None),
    end_date: str | None = Query(None),
) -> dict[str, Any]:
    try:
        return compute_timing_signals(start_date=start_date, end_date=end_date)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"信号计算异常: {e}")


@app.post("/api/analyze")
def api_analyze(req: AnalyzeRequest) -> dict[str, Any]:
    try:
        return analyze_etf_flow(
            codes=req.codes,
            start_date=req.start_date,
            end_date=req.end_date,
            benchmark=req.benchmark,
            flow_window=req.flow_window,
            fwd_window=req.fwd_window,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"计算引擎异常: {e}")


@app.get("/api/export_csv")
def api_export_csv(
    codes: str = Query(..., description="逗号分隔的 ETF 代码"),
    start_date: str | None = Query(None),
    end_date: str | None = Query(None),
    benchmark: str = Query("sh000300"),
    flow_window: int = Query(20),
    fwd_window: int = Query(20),
) -> StreamingResponse:
    code_list = [c.strip() for c in codes.split(",") if c.strip()]
    try:
        res = analyze_etf_flow(
            codes=code_list,
            start_date=start_date,
            end_date=end_date,
            benchmark=benchmark,
            flow_window=flow_window,
            fwd_window=fwd_window,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    buf = io.StringIO()
    buf.write("\ufeff")  # UTF-8 BOM，方便 Excel 直接打开不乱码
    writer = csv.writer(buf)
    writer.writerow(
        [
            "交易日期",
            "总规模(亿元)",
            "模拟净值规模(亿元)",
            "总份额(亿份)",
            "当日净申赎(亿元)",
            "累计净申赎(亿元)",
            "时间加权收益TWR(%)",
            "资金加权收益MWR(%)",
            "行为损耗MWR-TWR(pp)",
            "基准收益(%)",
            "超额收益(%)",
            f"滚动相关系数(N={flow_window},M={fwd_window})",
        ]
    )
    c = res["charts"]
    for i, dt in enumerate(c["dates"]):
        writer.writerow(
            [
                dt,
                c["aum"][i],
                c["sim_aum"][i],
                c["shares"][i],
                c["daily_net_flow"][i],
                c["cum_net_flow"][i],
                c["twr_pct"][i],
                c["mwr_pct"][i],
                c["behavior_gap_pct"][i],
                c["bm_pct"][i],
                c["excess_pct"][i],
                c["rolling_corr"][i],
            ]
        )

    filename = f"etf_flow_{res['params']['start_date']}_{res['params']['end_date']}.csv"
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.get("/api/sync/status")
def api_sync_status() -> dict[str, Any]:
    """查询当前是否正在同步及最近一次同步状态。"""
    return {
        "in_progress": _SYNC_LOCK.locked(),
        "sync_info": get_latest_sync_info(),
        "last_result": _LAST_SYNC_RESULT,
    }


@app.post("/api/sync")
def api_sync(
    days: int = Query(30, ge=5, le=400),
    force_sse: bool = Query(False, description="是否强制重拉上交所区间内已缓存份额"),
) -> dict[str, Any]:
    """在线触发增量同步（默认回补近 30 天增量，防并发重复触发）。"""
    global _LAST_SYNC_RESULT
    if not _SYNC_LOCK.acquire(blocking=False):
        raise HTTPException(status_code=409, detail="数据同步正在进行中，请稍候完成后再试")
    try:
        res = run_full_sync(days=days, force_sse=force_sse)
        _LAST_SYNC_RESULT = res
        return res
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"同步失败: {e}")
    finally:
        _SYNC_LOCK.release()
