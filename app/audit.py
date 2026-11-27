"""短信发送频率核查与增量重算。

核查规则（同一学员、跨课次）
----------------------------
1. 只核查 ``channel='sms'`` 的提醒记录，按 ``(ts ASC, record_id ASC)`` 判定。
2. 当前短信之前的 24 小时滚动窗内，若已有两条“未超限/占名额”的短信，
   则当前短信超限。
3. 窗口为严格下界：``prior.ts > current.ts - 86400``。因此恰好早 24 小时
   的记录不算；同一秒内记录号更小、排序更靠前的记录算。
4. 超限短信不加入占额队列。

存储与增量
----------
``sms_audit_decisions`` 为每条短信保存判定及判定前后的窗内占额键，
核查查询只读该预计算表。批量改报后：

* 对所涉学员，从最早的旧/新变动位置开始重判，更早的行原样保留；
* 越过最后一个旧/新变动位置后，如果当前窗内占额记录的 ``(record_id, ts)``
  已与改报前相同，则后续旧判定和占额依据直接复制复用。
"""
from __future__ import annotations

import time
from collections import deque
from typing import Any, Iterable

from .config import SMS_FREQUENCY_QUOTA, SMS_FREQUENCY_WINDOW_SECONDS

DECISION_COLUMNS = (
    "student_id",
    "record_id",
    "session_id",
    "ts",
    "report_month",
    "is_overlimit",
    "occupant_ids",
    "occupant_ts",
    "before_ids",
    "before_ts",
    "active_ids",
    "active_ts",
)


def utc_month(ts: int) -> str:
    """UTC 秒 -> UTC 月 YYYY-MM。"""
    return time.strftime("%Y-%m", time.gmtime(int(ts)))


def key_of(row: Any) -> tuple[int, str]:
    """排序/变动位置键：发送 UTC 秒、记录号。"""
    return int(row["ts"]), str(row["record_id"])


def _csv_ids(values: Iterable[str]) -> str:
    return ",".join(str(v) for v in values)


def _csv_ts(values: Iterable[int]) -> str:
    return ",".join(str(int(v)) for v in values)


def split_csv(value: str | None) -> list[str]:
    return [part for part in (value or "").split(",") if part]


def _parse_state(row: Any, prefix: str = "before") -> tuple[tuple[str, int], ...]:
    ids = split_csv(row[f"{prefix}_ids"])
    ticks = [int(x) for x in split_csv(row[f"{prefix}_ts"])]
    return tuple((rid, ts) for rid, ts in zip(ids, ticks))


def _fetch_sms_rows(conn, student_id: str) -> list[Any]:
    return list(
        conn.execute(
            "SELECT record_id, record_type, student_id, session_id, ts, channel "
            "FROM source_records "
            "WHERE record_type='reminder' AND channel='sms' AND student_id=? "
            "ORDER BY ts ASC, record_id ASC",
            (student_id,),
        ).fetchall()
    )


def _fetch_old_decisions(conn, student_id: str) -> list[Any]:
    return list(
        conn.execute(
            f"SELECT {', '.join(DECISION_COLUMNS)} "
            "FROM sms_audit_decisions WHERE student_id=? "
            "ORDER BY ts ASC, record_id ASC",
            (student_id,),
        ).fetchall()
    )


def _decision_values(row: Any, active: deque[tuple[str, int]]) -> dict[str, Any]:
    """判定单行；调用方负责先按当前 ts 清理窗口。"""
    before = list(active)
    is_overlimit = len(before) >= SMS_FREQUENCY_QUOTA

    if is_overlimit:
        occupants = before
        after = before
    else:
        active.append((str(row["record_id"]), int(row["ts"])))
        occupants = []
        after = list(active)

    return {
        "student_id": row["student_id"],
        "record_id": row["record_id"],
        "session_id": row["session_id"],
        "ts": int(row["ts"]),
        "report_month": utc_month(row["ts"]),
        "is_overlimit": 1 if is_overlimit else 0,
        "occupant_ids": _csv_ids(rid for rid, _ in occupants),
        "occupant_ts": _csv_ts(ts for _, ts in occupants),
        "before_ids": _csv_ids(rid for rid, _ in before),
        "before_ts": _csv_ts(ts for _, ts in before),
        "active_ids": _csv_ids(rid for rid, _ in after),
        "active_ts": _csv_ts(ts for _, ts in after),
    }


def _insert_decision(conn, decision: dict[str, Any]) -> None:
    cols = ", ".join(DECISION_COLUMNS)
    placeholders = ", ".join("?" for _ in DECISION_COLUMNS)
    conn.execute(
        f"INSERT INTO sms_audit_decisions ({cols}) VALUES ({placeholders})",
        tuple(decision[c] for c in DECISION_COLUMNS),
    )


def _insert_copied_decision(conn, old_row: Any) -> None:
    _insert_decision(conn, {c: old_row[c] for c in DECISION_COLUMNS})


def evaluate_all(rows: Iterable[Any]) -> list[dict[str, Any]]:
    """纯函数：按完整有序短信序列计算所有判定。"""
    active: deque[tuple[str, int]] = deque()
    decisions: list[dict[str, Any]] = []
    for row in sorted(rows, key=key_of):
        ts = int(row["ts"])
        cutoff = ts - SMS_FREQUENCY_WINDOW_SECONDS
        while active and active[0][1] <= cutoff:
            active.popleft()
        decisions.append(_decision_values(row, active))
    return decisions


def rebuild_student_full(conn, student_id: str) -> int:
    """从来源记录完整重核一个学员（仅用于旧库回填/自愈）。"""
    rows = _fetch_sms_rows(conn, student_id)
    decisions = evaluate_all(rows)
    conn.execute("DELETE FROM sms_audit_decisions WHERE student_id=?", (student_id,))
    for decision in decisions:
        _insert_decision(conn, decision)
    return len(decisions)


def backfill_all_sms_audits(conn) -> dict[str, int]:
    """给尚未生成核查判定的旧库回填；已一致的学员不重算。"""
    student_rows = conn.execute(
        "SELECT DISTINCT student_id FROM source_records "
        "WHERE record_type='reminder' AND channel='sms'"
    ).fetchall()
    source_students = {r["student_id"] for r in student_rows}

    audit_student_rows = conn.execute(
        "SELECT DISTINCT student_id FROM sms_audit_decisions"
    ).fetchall()
    audit_students = {r["student_id"] for r in audit_student_rows}

    for orphan in audit_students - source_students:
        conn.execute("DELETE FROM sms_audit_decisions WHERE student_id=?", (orphan,))

    rebuilt = 0
    for student_id in sorted(source_students):
        source_count = conn.execute(
            "SELECT COUNT(*) AS c FROM source_records "
            "WHERE record_type='reminder' AND channel='sms' AND student_id=?",
            (student_id,),
        ).fetchone()["c"]
        audit_count = conn.execute(
            "SELECT COUNT(*) AS c FROM sms_audit_decisions WHERE student_id=?",
            (student_id,),
        ).fetchone()["c"]
        if source_count != audit_count:
            rebuild_student_full(conn, student_id)
            rebuilt += 1
    return {"students_rebuilt": rebuilt}


def _delete_decisions_from_key(conn, student_id: str, start_key: tuple[int, str]) -> None:
    start_ts, start_id = start_key
    conn.execute(
        "DELETE FROM sms_audit_decisions "
        "WHERE student_id=? AND ("
        "  ts > ? OR (ts = ? AND record_id >= ?)"
        ")",
        (student_id, start_ts, start_ts, start_id),
    )


def reconcile_student_audits(conn, student_ids: Iterable[str]) -> dict[str, dict[str, Any]]:
    """增量重核若干学员。

    返回每个学员的重算/复用计数，主要供运维与自测观察；API 不依赖该返回值。
    """
    stats: dict[str, dict[str, Any]] = {}

    for student_id in sorted(set(student_ids)):
        new_rows = _fetch_sms_rows(conn, student_id)
        old_rows = _fetch_old_decisions(conn, student_id)

        # 没有任何历史核查状态时（理论上 init_db 已回填），完整重建最安全。
        if not old_rows:
            count = rebuild_student_full(conn, student_id)
            stats[student_id] = {"mode": "full", "decisions": count, "recomputed": count}
            continue

        new_by_id = {str(r["record_id"]): r for r in new_rows}
        old_by_id = {str(r["record_id"]): r for r in old_rows}

        changed_keys: set[tuple[int, str]] = set()

        # 旧 SMS 序列中消失，或时间/课次元数据变化的记录。
        for record_id, old in old_by_id.items():
            old_key = (int(old["ts"]), record_id)
            new = new_by_id.get(record_id)
            if new is None:
                changed_keys.add(old_key)
                continue

            new_key = key_of(new)
            metadata_changed = str(new["session_id"]) != str(old["session_id"])
            if new_key != old_key or metadata_changed:
                changed_keys.add(old_key)
                changed_keys.add(new_key)

        # 新 SMS 序列中新增（含渠道从 in_app 改为 sms、学员改入）的记录。
        for record_id, new in new_by_id.items():
            if record_id not in old_by_id:
                changed_keys.add(key_of(new))

        if not changed_keys:
            stats[student_id] = {
                "mode": "unchanged",
                "decisions": len(new_rows),
                "recomputed": 0,
                "reused": len(new_rows),
            }
            continue

        start_key = min(changed_keys)
        last_key = max(changed_keys)

        start_idx = 0
        while start_idx < len(new_rows) and key_of(new_rows[start_idx]) < start_key:
            start_idx += 1

        # 删掉最早变动位置及之后的旧判定；更早的行保留且不再判定。
        _delete_decisions_from_key(conn, student_id, start_key)

        if start_idx >= len(new_rows):
            stats[student_id] = {
                "mode": "truncate",
                "decisions": len(new_rows),
                "recomputed": 0,
                "preserved_before": start_idx,
            }
            continue

        first_ts = int(new_rows[start_idx]["ts"])
        cutoff = first_ts - SMS_FREQUENCY_WINDOW_SECONDS

        # 从保留的“未超限/占名额”判定恢复窗口；这些行本身不会被重新判定。
        active = deque(
            (str(old["record_id"]), int(old["ts"]))
            for old in old_rows
            if key_of(old) < start_key
            and not old["is_overlimit"]
            and int(old["ts"]) > cutoff
        )

        recomputed = 0
        reused = 0
        mode = "incremental"

        i = start_idx
        while i < len(new_rows):
            row = new_rows[i]
            ts = int(row["ts"])
            record_id = str(row["record_id"])
            row_key = (ts, record_id)
            window_cutoff = ts - SMS_FREQUENCY_WINDOW_SECONDS

            while active and active[0][1] <= window_cutoff:
                active.popleft()

            # 已越过最后一个新旧变动位置：若占额键与旧判定前状态一致，
            # 且尾部旧行仍与当前来源记录一致，则整条尾部直接照用。
            if row_key > last_key:
                old = old_by_id.get(record_id)
                tail = new_rows[i:]
                tail_matches = (
                    old is not None
                    and key_of(old) == row_key
                    and tuple(active) == _parse_state(old, "before")
                )
                if tail_matches:
                    for tail_row in tail:
                        tail_id = str(tail_row["record_id"])
                        old_tail = old_by_id[tail_id]
                        if (
                            key_of(old_tail) != key_of(tail_row)
                            or str(old_tail["session_id"]) != str(tail_row["session_id"])
                            or str(old_tail["student_id"]) != student_id
                            or old_tail["report_month"] != utc_month(tail_row["ts"])
                        ):
                            tail_matches = False
                            break

                if tail_matches:
                    for tail_row in tail:
                        _insert_copied_decision(
                            conn, old_by_id[str(tail_row["record_id"])]
                        )
                        reused += 1
                    mode = "reused_tail"
                    break

            decision = _decision_values(row, active)
            _insert_decision(conn, decision)
            recomputed += 1
            i += 1

        stats[student_id] = {
            "mode": mode,
            "decisions": len(new_rows),
            "recomputed": recomputed,
            "reused": reused,
            "start_key": list(start_key),
            "last_key": list(last_key),
        }

    return stats


def list_overlimit_items(
    conn,
    month: str,
    student_id: str | None = None,
) -> list[dict[str, Any]]:
    """只读预计算核查表，返回指定 UTC 发送月的超限短信。"""
    sql = (
        "SELECT * FROM sms_audit_decisions "
        "WHERE report_month=? AND is_overlimit=1"
    )
    params: list[Any] = [month]
    if student_id is not None:
        sql += " AND student_id=?"
        params.append(student_id)
    sql += " ORDER BY ts ASC, record_id ASC"

    rows = conn.execute(sql, params).fetchall()
    items: list[dict[str, Any]] = []

    for row in rows:
        occupant_ids = split_csv(row["occupant_ids"])
        occupant_ticks = [int(x) for x in split_csv(row["occupant_ts"])]
        occupant_records = [
            {"record_id": rid, "ts": ts}
            for rid, ts in zip(occupant_ids, occupant_ticks)
        ]

        item: dict[str, Any] = {
            # 规范字段
            "record_id": row["record_id"],
            "student_id": row["student_id"],
            "session_id": row["session_id"],
            "ts": row["ts"],
            "report_month": row["report_month"],
            "over_limit": True,
            "occupant_record_ids": occupant_ids,
            "occupant_records": occupant_records,
            # 常见命名兼容
            "month": row["report_month"],
            "sms_record_id": row["record_id"],
            "sms_id": row["record_id"],
            "message_id": row["record_id"],
            "blocked_sms_id": row["record_id"],
            "id": row["record_id"],
            "sent_at": row["ts"],
            "send_ts": row["ts"],
            "channel": "sms",
            "is_overlimit": True,
            "overlimit": True,
            "exceeded": True,
            "occupying_record_ids": occupant_ids,
            "occupying_records": occupant_records,
            "quota_record_ids": occupant_ids,
            "quota_records": occupant_records,
            "slot_record_ids": occupant_ids,
            "limit_record_ids": occupant_ids,
            "cause_record_ids": occupant_ids,
            "reason_record_ids": occupant_ids,
            "blocked_by_record_ids": occupant_ids,
            "blocked_by_records": occupant_records,
            "occupant_ids": occupant_ids,
            "occupants": occupant_ids,
            "slot_occupants": occupant_ids,
            "quota_occupants": occupant_ids,
            "occupying_ids": occupant_ids,
            "quota_ids": occupant_ids,
            "quota_holder_ids": occupant_ids,
            "blocked_by": occupant_ids,
            "occupied_by": occupant_ids,
            "two_occupant_record_ids": occupant_ids,
            "rate_limited": True,
            "rate_limit_violation": True,
        }
        items.append(item)

    return items
