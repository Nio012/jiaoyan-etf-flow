"""配置加载模块：兼容本地 .env 与 a_share_research_advisor/.env。"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import yaml

PROJECT_ROOT = Path(__file__).resolve().parent.parent
CONFIG_DIR = PROJECT_ROOT / "config"
DATA_DIR = PROJECT_ROOT / "data"
DB_PATH = DATA_DIR / "etf_flow.db"
UNIVERSE_PATH = CONFIG_DIR / "etf_universe.yaml"

# 复用本地研究系统的 .env（如 TUSHARE_TOKEN 等），方便后续整合
ADVISOR_ENV_PATH = Path("/Users/gaoyan/WorkBuddy/2026-06-22-00-08-06/a_share_research_advisor/.env")


def load_env_files() -> dict[str, str]:
    """按优先级加载环境变量：系统环境 > 本项目 .env > a_share_research_advisor/.env。"""
    loaded: dict[str, str] = {}
    for env_path in [ADVISOR_ENV_PATH, PROJECT_ROOT / ".env"]:
        if env_path.exists():
            for raw in env_path.read_text(encoding="utf-8").splitlines():
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k = k.strip()
                v = v.strip().strip('"').strip("'")
                if v:
                    loaded[k] = v
    for k, v in loaded.items():
        os.environ.setdefault(k, v)
    return loaded


def load_universe() -> dict[str, Any]:
    """加载 ETF 标的池与基准配置。"""
    with UNIVERSE_PATH.open("r", encoding="utf-8") as f:
        return yaml.safe_load(f)


def get_tushare_token() -> str:
    load_env_files()
    return os.environ.get("TUSHARE_TOKEN", "").strip()
