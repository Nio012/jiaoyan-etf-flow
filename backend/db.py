"""SQLite 本地存储层：持久化 ETF 基础信息、每日份额/净值与基准指数。"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import datetime
from typing import Any, Iterable

from .config import DATA_DIR, DB_PATH


def init_db() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with get_conn() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS etf_meta (
                code TEXT PRIMARY KEY,
                exchange TEXT NOT NULL,
                name TEXT NOT NULL,
                category TEXT NOT NULL,
                sub_category TEXT NOT NULL,
                nt_group TEXT DEFAULT '',
                is_nt INTEGER DEFAULT 0,
                share_freq TEXT DEFAULT 'daily'
            );

            CREATE TABLE IF NOT EXISTS etf_daily (
                code TEXT NOT NULL,
                trade_date TEXT NOT NULL,
                shares REAL,              -- 基金份额（份）
                nav REAL,                 -- 单位净值（元）
                acc_nav REAL,             -- 累计净值（元）
                nav_pct REAL,             -- 日净值涨跌幅（%，如 1.25 表示 +1.25%）
                aum REAL,                 -- 资产规模（亿元）= shares * nav / 1e8
                share_source TEXT DEFAULT '',
                PRIMARY KEY (code, trade_date)
            );
            CREATE INDEX IF NOT EXISTS idx_etf_daily_date ON etf_daily(trade_date);
            CREATE INDEX IF NOT EXISTS idx_etf_daily_code_date ON etf_daily(code, trade_date);

            CREATE TABLE IF NOT EXISTS index_daily (
                code TEXT NOT NULL,
                trade_date TEXT NOT NULL,
                close REAL NOT NULL,
                pct_chg REAL,
                PRIMARY KEY (code, trade_date)
            );
            CREATE INDEX IF NOT EXISTS idx_index_daily_code_date ON index_daily(code, trade_date);

            CREATE TABLE IF NOT EXISTS sync_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                sync_time TEXT NOT NULL,
                status TEXT NOT NULL,
                detail TEXT NOT NULL
            );
            """
        )


@contextmanager
def get_conn():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH), timeout=30.0)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def upsert_etf_meta(rows: Iterable[dict[str, Any]]) -> None:
    with get_conn() as conn:
        conn.executemany(
            """
            INSERT INTO etf_meta (code, exchange, name, category, sub_category, nt_group, is_nt, share_freq)
            VALUES (:code, :exchange, :name, :category, :sub_category, :nt_group, :is_nt, :share_freq)
            ON CONFLICT(code) DO UPDATE SET
                exchange=excluded.exchange,
                name=excluded.name,
                category=excluded.category,
                sub_category=excluded.sub_category,
                nt_group=excluded.nt_group,
                is_nt=excluded.is_nt,
                share_freq=excluded.share_freq
            """,
            list(rows),
        )


def upsert_etf_shares(rows: Iterable[tuple[str, str, float, str]]) -> None:
    """批量写入份额：(code, trade_date, shares, share_source)。"""
    with get_conn() as conn:
        conn.executemany(
            """
            INSERT INTO etf_daily (code, trade_date, shares, share_source)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(code, trade_date) DO UPDATE SET
                shares=excluded.shares,
                share_source=excluded.share_source,
                aum=CASE WHEN etf_daily.nav IS NOT NULL THEN excluded.shares * etf_daily.nav / 1e8 ELSE etf_daily.aum END
            """,
            list(rows),
        )


def upsert_etf_navs(rows: Iterable[tuple[str, str, float, float | None, float | None]]) -> None:
    """批量写入净值：(code, trade_date, nav, acc_nav, nav_pct)。"""
    with get_conn() as conn:
        conn.executemany(
            """
            INSERT INTO etf_daily (code, trade_date, nav, acc_nav, nav_pct)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(code, trade_date) DO UPDATE SET
                nav=excluded.nav,
                acc_nav=excluded.acc_nav,
                nav_pct=excluded.nav_pct,
                aum=CASE WHEN etf_daily.shares IS NOT NULL THEN etf_daily.shares * excluded.nav / 1e8 ELSE etf_daily.aum END
            """,
            list(rows),
        )


def upsert_index_daily(rows: Iterable[tuple[str, str, float, float | None]]) -> None:
    with get_conn() as conn:
        conn.executemany(
            """
            INSERT INTO index_daily (code, trade_date, close, pct_chg)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(code, trade_date) DO UPDATE SET
                close=excluded.close,
                pct_chg=excluded.pct_chg
            """,
            list(rows),
        )


def record_sync_log(status: str, detail: str) -> None:
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO sync_log (sync_time, status, detail) VALUES (?, ?, ?)",
            (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), status, detail),
        )


def get_latest_sync_info() -> dict[str, Any]:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT sync_time, status, detail FROM sync_log ORDER BY id DESC LIMIT 1"
        ).fetchone()
        date_row = conn.execute(
            "SELECT MIN(trade_date) AS min_date, MAX(trade_date) AS max_date, COUNT(DISTINCT code) AS etf_count FROM etf_daily WHERE shares IS NOT NULL AND nav IS NOT NULL"
        ).fetchone()
    return {
        "last_sync_time": row["sync_time"] if row else None,
        "last_sync_status": row["status"] if row else "never",
        "last_sync_detail": row["detail"] if row else "",
        "min_date": date_row["min_date"] if date_row else None,
        "max_date": date_row["max_date"] if date_row else None,
        "synced_etf_count": date_row["etf_count"] if date_row else 0,
    }
