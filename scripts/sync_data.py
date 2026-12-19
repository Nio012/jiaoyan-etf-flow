#!/usr/bin/env python3
"""ETF 申赎看板数据同步 CLI（支持首次历史回补与每日盘后增量更新）。"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from backend.connectors import run_full_sync


def main() -> None:
    parser = argparse.ArgumentParser(description="同步国家队及主流 ETF 份额、净值与基准指数数据")
    parser.add_argument("--days", type=int, default=380, help="回补自然日天数（默认 380 天，约 1 年+交易日）")
    parser.add_argument("--force", action="store_true", help="强制重拉上交所已缓存的交易日份额")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    res = run_full_sync(days=args.days, force_sse=args.force)
    print("\n=== 同步汇总 ===")
    for k, v in res.items():
        print(f"  {k}: {v}")


if __name__ == "__main__":
    main()
