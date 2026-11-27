"""归因、增量重算与月报维护。

业务规则
--------
1. 同一学员同一课次只取**首次签到**（ts 最小；同秒按 record_id 升序）。
2. 首次签到归给签到前 7 天内（含恰好 7 天前）的**最后一条提醒**
   （ts 最大；同秒按 record_id 升序），提醒与签到须属同一学员、同一课次。
3. 所有"同秒按记录号升序"均按 record_id 的文本字典序实现。
4. 月报按提醒的 UTC 发送月（YYYY-MM）+ 渠道汇总：
   - reminders_sent：该月该渠道发送的提醒条数
   - attributed_count：归因到该月该渠道提醒的不同学员课次数（= 配对数）
   - pairing_ids：对应的配对编号
5. 写操作只重算受影响的学员课次与受影响的月-渠道格；
   归因从旧格移走时旧格通过整格重建自然扣回。
"""
from __future__ import annotations

import calendar
import time
from typing import Iterable

from . import audit
from .config import ATTRIBUTION_WINDOW_SECONDS
from .database import write_transaction
from .models import BatchRecord


class BatchRejected(Exception):
    """整批拒收（任何已做改动随事务回滚，库保持原状）。"""


def utc_month(ts: int) -> str:
    """UTC 秒 -> UTC 月字符串 YYYY-MM。"""
    return time.strftime("%Y-%m", time.gmtime(ts))


# ---------------------------------------------------------------------------
# 只读辅助
# ---------------------------------------------------------------------------

def _existing_record(conn, record_id: str) -> dict | None:
    row = conn.execute(
        "SELECT record_id, record_type, student_id, session_id, ts, channel "
        "FROM source_records WHERE record_id = ?",
        (record_id,),
    ).fetchone()
    return dict(row) if row else None


def _pairing_cells_for_sessions(conn, keys: Iterable[tuple[str, str]]) -> set[tuple[str, str]]:
    """受影响学员课次当前/曾涉及的 (月, 渠道) 格（取旧配对）。"""
    cells: set[tuple[str, str]] = set()
    for student_id, session_id in keys:
        rows = conn.execute(
            "SELECT report_month, channel FROM pairings "
            "WHERE student_id = ? AND session_id = ?",
            (student_id, session_id),
        ).fetchall()
        cells.update((r["report_month"], r["channel"]) for r in rows)
    return cells


def _reminder_cells_for_sessions(conn, keys: Iterable[tuple[str, str]]) -> set[tuple[str, str]]:
    """受影响学员课次的提醒落入哪些 (月, 渠道) 格（提醒数会变的格）。"""
    cells: set[tuple[str, str]] = set()
    for student_id, session_id in keys:
        rows = conn.execute(
            "SELECT ts, channel FROM source_records "
            "WHERE record_type = 'reminder' AND student_id = ? AND session_id = ?",
            (student_id, session_id),
        ).fetchall()
        cells.update((utc_month(r["ts"]), r["channel"]) for r in rows)
    return cells


# ---------------------------------------------------------------------------
# 单课次归因
# ---------------------------------------------------------------------------

def _rebuild_pairing_for_session(conn, student_id: str, session_id: str) -> tuple[str, str] | None:
    """重算一个学员课次的配对，返回新配对的 (月, 渠道)，无配对返回 None。"""
    conn.execute(
        "DELETE FROM pairings WHERE student_id = ? AND session_id = ?",
        (student_id, session_id),
    )

    first_checkin = conn.execute(
        "SELECT record_id, ts FROM source_records "
        "WHERE record_type = 'checkin' AND student_id = ? AND session_id = ? "
        "ORDER BY ts ASC, record_id ASC LIMIT 1",
        (student_id, session_id),
    ).fetchone()
    if first_checkin is None:
        return None

    checkin_record, checkin_ts = first_checkin["record_id"], first_checkin["ts"]
    reminder = conn.execute(
        "SELECT record_id, ts, channel FROM source_records "
        "WHERE record_type = 'reminder' AND student_id = ? AND session_id = ? "
        "AND ts <= ? AND ts >= ? "
        "ORDER BY ts DESC, record_id DESC LIMIT 1",
        (
            student_id,
            session_id,
            checkin_ts,
            checkin_ts - ATTRIBUTION_WINDOW_SECONDS,
        ),
    ).fetchone()
    if reminder is None:
        return None

    report_month = utc_month(reminder["ts"])
    conn.execute(
        "INSERT INTO pairings (student_id, session_id, reminder_record, checkin_record, "
        "reminder_ts, checkin_ts, channel, report_month) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            student_id,
            session_id,
            reminder["record_id"],
            checkin_record,
            reminder["ts"],
            checkin_ts,
            reminder["channel"],
            report_month,
        ),
    )
    return report_month, reminder["channel"]


# ---------------------------------------------------------------------------
# 月-渠道格重建（只查预计算/来源索引，不做全表扫描）
# ---------------------------------------------------------------------------

def _rebuild_report_cell(conn, report_month: str, channel: str) -> None:
    start = _month_start_ts(report_month)
    end = _month_start_ts(_next_month(report_month))

    reminders_sent = conn.execute(
        "SELECT COUNT(*) AS c FROM source_records "
        "WHERE record_type = 'reminder' AND channel = ? AND ts >= ? AND ts < ?",
        (channel, start, end),
    ).fetchone()["c"]

    pairing_rows = conn.execute(
        "SELECT id FROM pairings WHERE report_month = ? AND channel = ? ORDER BY id",
        (report_month, channel),
    ).fetchall()
    pairing_ids = [r["id"] for r in pairing_rows]

    conn.execute(
        "INSERT INTO monthly_report (report_month, channel, reminders_sent, attributed_count, pairing_ids) "
        "VALUES (?, ?, ?, ?, ?) "
        "ON CONFLICT(report_month, channel) DO UPDATE SET "
        "reminders_sent=excluded.reminders_sent, "
        "attributed_count=excluded.attributed_count, "
        "pairing_ids=excluded.pairing_ids",
        (
            report_month,
            channel,
            reminders_sent,
            len(pairing_ids),
            ",".join(str(pid) for pid in pairing_ids),
        ),
    )


def _month_start_ts(month: str) -> int:
    year, mon = (int(x) for x in month.split("-"))
    return calendar.timegm((year, mon, 1, 0, 0, 0, 0, 0, 0))


def _next_month(month: str) -> str:
    year, mon = (int(x) for x in month.split("-"))
    if mon == 12:
        return f"{year + 1}-01"
    return f"{year:04d}-{mon + 1:02d}"


# ---------------------------------------------------------------------------
# 批量写入主流程
# ---------------------------------------------------------------------------

def apply_batch(records: list[BatchRecord]) -> tuple[int, list[str]]:
    """整批提交。成功返回 (写入条数, 受影响学员课次列表)；失败抛 BatchRejected。"""
    # 1) 批内重号 -> 整批拒收（事务外先挡，避免无谓开事务）
    seen: set[str] = set()
    duplicates: list[str] = []
    for rec in records:
        if rec.record_id in seen:
            duplicates.append(rec.record_id)
        seen.add(rec.record_id)
    if duplicates:
        raise BatchRejected(f"批内记录号重复，整批拒收: {sorted(set(duplicates))}")

    now = int(time.time())

    with write_transaction() as conn:
        # 2) 预校验：insert 不得撞号；update/delete 必须存在且类型一致
        errors: list[str] = []
        for rec in records:
            existing = _existing_record(conn, rec.record_id)
            if rec.op == "insert":
                if existing is not None:
                    errors.append(f"record_id={rec.record_id} 已存在，不能 insert")
            else:
                if existing is None:
                    errors.append(f"record_id={rec.record_id} 不存在，不能 {rec.op}")
                elif existing["record_type"] != rec.record_type:
                    errors.append(
                        f"record_id={rec.record_id} 实际类型为 {existing['record_type']}，"
                        f"与提交的 {rec.record_type} 不一致"
                    )
        if errors:
            raise BatchRejected("; ".join(errors))

        # 3) 收集受影响学员课次（改动前的归属 + 提交载荷里的归属）
        affected_keys: set[tuple[str, str]] = set()
        for rec in records:
            existing = _existing_record(conn, rec.record_id)
            if existing is not None:
                affected_keys.add((existing["student_id"], existing["session_id"]))
            if rec.student_id is not None and rec.session_id is not None:
                affected_keys.add((rec.student_id, rec.session_id))

        # 4) 先记录改动前的旧格：
        #    - 旧配对格：归因移走时旧格需要重算扣回
        #    - 旧提醒格：删除/更正提醒后，原月-渠道的发送数需要重算扣回
        affected_cells = _pairing_cells_for_sessions(conn, affected_keys)
        affected_cells |= _reminder_cells_for_sessions(conn, affected_keys)

        # 5) 落来源记录。删除前先解除配对引用（外键约束），
        #    第 6 步会按受影响课次重新归因
        for rec in records:
            if rec.op == "delete":
                conn.execute(
                    "DELETE FROM pairings WHERE reminder_record=? OR checkin_record=?",
                    (rec.record_id, rec.record_id),
                )

        for rec in records:
            if rec.op == "insert":
                conn.execute(
                    "INSERT INTO source_records (record_id, record_type, student_id, session_id, "
                    "ts, channel, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        rec.record_id,
                        rec.record_type,
                        rec.student_id,
                        rec.session_id,
                        rec.ts,
                        rec.channel,
                        now,
                    ),
                )
            elif rec.op == "update":
                conn.execute(
                    "UPDATE source_records SET student_id=?, session_id=?, ts=?, channel=? "
                    "WHERE record_id=?",
                    (
                        rec.student_id,
                        rec.session_id,
                        rec.ts,
                        rec.channel if rec.record_type == "reminder" else None,
                        rec.record_id,
                    ),
                )
            else:  # delete
                conn.execute(
                    "DELETE FROM source_records WHERE record_id=?", (rec.record_id,)
                )

        # 6) 只重算受影响学员课次的配对
        for student_id, session_id in sorted(affected_keys):
            cell = _rebuild_pairing_for_session(conn, student_id, session_id)
            if cell is not None:
                affected_cells.add(cell)

        # 写入后再收集提醒格（新增提醒所在的月-渠道此时才能查到），
        # 连同新配对格，与第 4 步记下的旧配对格一起整格重建
        affected_cells |= _reminder_cells_for_sessions(conn, affected_keys)

        # 7) 整格重建月报（旧格重算即完成跨月/跨渠道扣回）
        for report_month, channel in sorted(affected_cells):
            _rebuild_report_cell(conn, report_month, channel)

        # 8) 同一事务内增量重核所涉学员的短信频控。
        #    任一步失败都会随上面的来源记录/配对/月报一起回滚。
        affected_students = {student_id for student_id, _ in affected_keys}
        audit.reconcile_student_audits(conn, affected_students)

    return len(records), sorted(f"{s}/{c}" for s, c in affected_keys)
