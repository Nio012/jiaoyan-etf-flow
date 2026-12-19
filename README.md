# 国家队 ETF 申赎与资金流研究面板

1:1 复刻专业级 ETF 资金流分析看板，聚焦「国家队核心重仓宽基 + 主流行业主题 ETF」，提供**份额申赎追踪、规模变动拆解、投资者行为损益（TWR vs MWR）与资金流择时有效性检验（过去 N 日净申赎 vs 未来 M 日收益滚动相关性与散点回归）**。

## 目录结构

- `config/etf_universe.yaml`：国家队核心池、宽基与行业主题分类配置（可随时增删 ETF 代码）
- `backend/connectors.py`：复用 `a_share_research_advisor` 无代理直连规范的数据同步引擎
- `backend/analytics.py`：核心量化计算引擎（严格无未来函数、满足会计恒等式）
- `backend/main.py`：FastAPI 后端（API + CSV 导出 + 在线增量同步 + 前端托管）
- `frontend/index.html`：高信息密度 ECharts 交互看板（左侧分类树 + 顶部 7 KPI 卡 + 2×4 图表 + 底部固定控制条）
- `scripts/sync_data.py`：历史回补与每日盘后增量同步 CLI

## 快速启动

```bash
cd /Users/gaoyan/.gemini/antigravity/scratch/etf_flow_dashboard

# 1. 首次历史回补或每日盘后增量更新（已缓存日期自动跳过）
python3 scripts/sync_data.py --days 380

# 2. 启动本地 Web 看板
python3 -m uvicorn backend.main:app --host 127.0.0.1 --port 8765
```

浏览器访问：`http://127.0.0.1:8765`

## 数据源与与研究系统整合说明

- 自动读取本地 `.env` 或复用 `/Users/gaoyan/WorkBuddy/2026-06-22-00-08-06/a_share_research_advisor/.env`。
- **沪市 ETF**：直连上交所官方每日 ETF 规模接口，支持任意历史交易日回补。
- **深市 ETF**：若 `.env` 中填入 `TUSHARE_TOKEN`，自动调用 Tushare Pro 补全深市历史日频份额；未配置时通过深交所官网每日增量累积，界面会透明标注口径。
- 后续可将 `backend/` 直接作为路由模块挂载到 `a_share_research_advisor` 中共用数据库与调度任务。
