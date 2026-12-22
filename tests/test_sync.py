"""ETF 申赎看板数据更新逻辑与同步接口回归测试（兼容 unittest 与 pytest）。"""

from __future__ import annotations

import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import pandas as pd
from fastapi import HTTPException

from backend import connectors, main


class TestSyncLogic(unittest.TestCase):
    def test_expected_latest_trade_date_all_weekdays(self) -> None:
        # 周一盘中 14:30 -> 上周五 2026-12-18
        self.assertEqual(
            connectors.expected_latest_trade_date(datetime(2026, 12, 21, 14, 30)),
            "2026-12-18",
        )
        # 周一盘后 15:05 -> 当天 2026-12-21
        self.assertEqual(
            connectors.expected_latest_trade_date(datetime(2026, 12, 21, 15, 5)),
            "2026-12-21",
        )
        # 周二盘前 09:30 -> 周一 2026-12-21
        self.assertEqual(
            connectors.expected_latest_trade_date(datetime(2026, 12, 22, 9, 30)),
            "2026-12-21",
        )
        # 周二盘后 15:10 -> 必须为当天 2026-12-22（回归修复原周二~周五跳过当天的 BUG）
        self.assertEqual(
            connectors.expected_latest_trade_date(datetime(2026, 12, 22, 15, 10)),
            "2026-12-22",
        )
        # 周五盘后 18:30 -> 当天 2026-12-25
        self.assertEqual(
            connectors.expected_latest_trade_date(datetime(2026, 12, 25, 18, 30)),
            "2026-12-25",
        )
        # 周六/周日 -> 周五 2026-12-25
        self.assertEqual(
            connectors.expected_latest_trade_date(datetime(2026, 12, 26, 12, 0)),
            "2026-12-25",
        )
        self.assertEqual(
            connectors.expected_latest_trade_date(datetime(2026, 12, 27, 20, 0)),
            "2026-12-25",
        )

    def test_resolve_szse_snapshot_date_prevents_stale_mislabel(self) -> None:
        existing = {
            "159915": ("2026-12-18", 63274454936.0, 2.3549),
            "159919": ("2026-12-18", 21312216676.0, 4.2470),
            "159949": ("2026-12-18", 25919785113.0, 1.0369),
        }
        stale_df = pd.DataFrame(
            [
                {"基金代码": "159915", "基金份额": 63274454936.0, "净值": 2.3549},
                {"基金代码": "159919", "基金份额": 21312216676.0, "净值": 4.2470},
                {"基金代码": "159949", "基金份额": 25919785113.0, "净值": 1.0369},
            ]
        )
        # 若深交所官网份额和净值仍与 2026-12-18 完全一致，严禁误贴到 2026-12-21
        dt, reason = connectors._resolve_szse_snapshot_date(stale_df, "2026-12-21", existing)
        self.assertIsNone(dt)
        self.assertEqual(reason, "unchanged_from_2026-12-18")

        # 若候选日期就是 2026-12-18 本身，返回 already_latest 避免重复写库
        dt_same, reason_same = connectors._resolve_szse_snapshot_date(stale_df, "2026-12-18", existing)
        self.assertEqual(dt_same, "2026-12-18")
        self.assertEqual(reason_same, "already_latest")

        # 若今日深交所份额/净值已滚动更新，允许写入 2026-12-21
        fresh_df = pd.DataFrame(
            [
                {"基金代码": "159915", "基金份额": 63500000000.0, "净值": 2.3810},
                {"基金代码": "159919", "基金份额": 21400000000.0, "净值": 4.2800},
                {"基金代码": "159949", "基金份额": 26000000000.0, "净值": 1.0500},
            ]
        )
        dt_fresh, reason_fresh = connectors._resolve_szse_snapshot_date(fresh_df, "2026-12-21", existing)
        self.assertEqual(dt_fresh, "2026-12-21")
        self.assertEqual(reason_fresh, "updated")

    def test_sync_api_and_frontend_update_button(self) -> None:
        # 1. 前端页面包含醒目的“更新今日数据”按钮与不缓存头
        resp_html = main.serve_index()
        self.assertIn("no-cache", resp_html.headers.get("cache-control", ""))
        front_html = (Path(__file__).resolve().parent.parent / "frontend" / "index.html").read_text(encoding="utf-8")
        self.assertIn("更新今日数据", front_html)
        self.assertIn('id="btnSync"', front_html)
        self.assertIn('id="syncNotice"', front_html)

        # 2. 公开静态版同样包含更新按钮
        dist_html = (Path(__file__).resolve().parent.parent / "dist_public" / "index.html").read_text(encoding="utf-8")
        self.assertIn("更新最新数据", dist_html)
        self.assertIn('id="btnSync"', dist_html)

        # 3. 同步接口正常透传结构化回执
        fake_res = {
            "status": "success",
            "today": "2026-12-21",
            "target_date": "2026-12-21",
            "is_up_to_date": False,
            "pending_sources": ["上交所份额", "基金净值"],
            "index_latest_date": "2026-12-21",
            "sse_latest_date": "2026-12-18",
            "szse_latest_date": "2026-12-18",
            "nav_latest_date": "2026-12-18",
            "complete_latest_date": "2026-12-18",
            "user_message": "当前完整数据截至 2026-12-18",
            "detail": "ok",
        }
        with patch.object(main, "run_full_sync", return_value=fake_res) as mock_sync:
            body = main.api_sync(days=30, force_sse=False)
            self.assertEqual(body["complete_latest_date"], "2026-12-18")
            self.assertEqual(body["pending_sources"], ["上交所份额", "基金净值"])
            mock_sync.assert_called_once_with(days=30, force_sse=False)

        # 4. 并发防重锁返回 409 且状态接口反馈 in_progress=True
        self.assertTrue(main._SYNC_LOCK.acquire(blocking=False))
        try:
            with self.assertRaises(HTTPException) as cm:
                main.api_sync(days=30, force_sse=False)
            self.assertEqual(cm.exception.status_code, 409)
            status = main.api_sync_status()
            self.assertTrue(status["in_progress"])
        finally:
            main._SYNC_LOCK.release()


if __name__ == "__main__":
    unittest.main()
