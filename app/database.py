"""SQLite 连接管理与建表。

设计要点：
- 所有写操作走同一个全局写锁 + ``BEGIN IMMEDIATE``，保证多线程下事务串行化，
  避免 SQLite 的 "database is locked" 与写写冲突。
- 开启 WAL，读写互不阻塞。
- 月报/配对表为预计算结果，查询接口只读取这些表，不重扫 source_records。
"""
from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from . import config

# 写操作串行化锁；SQLite 同库多写连接需要应用层排队
_write_lock = threading.RLock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS source_records (
    record_id   TEXT PRIMARY KEY,
    record_type TEXT NOT NULL CHECK (record_type IN ('reminder', 'checkin')),
    student_id  TEXT NOT NULL,
    session_id  TEXT NOT NULL,
    ts          INTEGER NOT NULL,          -- UTC 秒
    channel     TEXT,                      -- 仅 reminder 有值
    created_at  INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_source_student_session
    ON source_records (student_id, session_id, ts, record_id);
CREATE INDEX IF NOT EXISTS idx_source_reminder_cell
    ON source_records (record_type, ts, channel);

CREATE TABLE IF NOT EXISTS pairings (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    student_id       TEXT NOT NULL,
    session_id       TEXT NOT NULL,
    reminder_record  TEXT NOT NULL REFERENCES source_records(record_id),
    checkin_record   TEXT NOT NULL REFERENCES source_records(record_id),
    reminder_ts      INTEGER NOT NULL,
    checkin_ts       INTEGER NOT NULL,
    channel          TEXT NOT NULL,
    report_month     TEXT NOT NULL,        -- 提醒发送 UTC 月 YYYY-MM
    UNIQUE (checkin_record)                -- 一个学员课次只有一次有效签到
);

CREATE INDEX IF NOT EXISTS idx_pairings_cell
    ON pairings (report_month, channel);

CREATE TABLE IF NOT EXISTS monthly_report (
    report_month      TEXT NOT NULL,
    channel           TEXT NOT NULL,
    reminders_sent    INTEGER NOT NULL DEFAULT 0,
    attributed_count  INTEGER NOT NULL DEFAULT 0,
    pairing_ids       TEXT NOT NULL DEFAULT '',   -- 逗号分隔的 pairings.id
    PRIMARY KEY (report_month, channel)
);

-- 短信频控核查的预计算判定。每条短信一行，查询核查 API 时只读此表，
-- 不重扫 source_records。*_ids/*_ts 均为逗号分隔且顺序一致。
CREATE TABLE IF NOT EXISTS sms_audit_decisions (
    student_id     TEXT NOT NULL,
    record_id      TEXT PRIMARY KEY,
    session_id     TEXT NOT NULL,
    ts             INTEGER NOT NULL,             -- UTC 发送秒
    report_month   TEXT NOT NULL,                -- UTC 发送月 YYYY-MM
    is_overlimit   INTEGER NOT NULL CHECK (is_overlimit IN (0, 1)),
    occupant_ids   TEXT NOT NULL DEFAULT '',     -- 超限时占用两个名额的记录号
    occupant_ts    TEXT NOT NULL DEFAULT '',
    before_ids     TEXT NOT NULL DEFAULT '',     -- 判定前窗内占额记录
    before_ts      TEXT NOT NULL DEFAULT '',
    active_ids     TEXT NOT NULL DEFAULT '',     -- 判定后窗内占额记录
    active_ts      TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_sms_audit_student_order
    ON sms_audit_decisions (student_id, ts, record_id);
CREATE INDEX IF NOT EXISTS idx_sms_audit_month_overlimit
    ON sms_audit_decisions (report_month, is_overlimit, ts, record_id);
"""


def _connect(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(
        str(db_path),
        timeout=30,
        isolation_level=None,  # 手工管理事务
        check_same_thread=False,
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    conn.execute("PRAGMA busy_timeout=30000;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    return conn


def init_db(db_path: Path | None = None) -> None:
    """建表（幂等），并给旧库补齐短信核查结果。"""
    path = db_path or config.DB_PATH
    conn = _connect(path)
    try:
        conn.executescript(SCHEMA)
        # 旧版本库已有 source_records 但没有核查行时，在这里一次性回填。
        # 回填与建表对调用方表现为初始化；后续改报由批量事务增量维护。
        conn.execute("BEGIN IMMEDIATE;")
        from .audit import backfill_all_sms_audits

        backfill_all_sms_audits(conn)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def get_connection() -> sqlite3.Connection:
    """只读/短连接，供查询接口使用（WAL 下不阻塞写）。"""
    return _connect(config.DB_PATH)


@contextmanager
def write_transaction() -> Iterator[sqlite3.Connection]:
    """串行化的立即写事务；异常回滚，成功提交。

    来源记录、配对、月报在同一事务内一起生效，失败整体保留原状。
    """
    with _write_lock:
        conn = _connect(config.DB_PATH)
        try:
            conn.execute("BEGIN IMMEDIATE;")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
