"""FastAPI 入口与路由。"""
from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Query

from . import config
from .database import get_connection, init_db
from .models import (
    BatchRecord,
    BatchResponse,
    MonthlyReportResponse,
    PairingItem,
)
from .service import BatchRejected, apply_batch


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    yield


app = FastAPI(
    title="实训提醒效果月报供数接口",
    version="1.0.0",
    description="接收提醒/签到记录，按提醒 UTC 发送月与渠道提供归因月报。",
    lifespan=lifespan,
)


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/v1/records/batch", response_model=BatchResponse)
def submit_batch(records: list[BatchRecord]) -> BatchResponse:
    """批量补报 / 更正 / 撤销。

    批内重号、撞号、缺号、类型不符等任一校验失败即整批拒收，
    来源记录、配对、月报在同一事务内一起生效或一起保留原状。
    """
    if not records:
        raise HTTPException(status_code=422, detail="批次不能为空")
    try:
        applied, affected = apply_batch(records)
    except BatchRejected as exc:
        # 409 Conflict：与库内现状冲突或批内冲突，调用方可修正后重试
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return BatchResponse(
        accepted=True, applied=applied, affected_student_sessions=affected
    )


@app.get("/v1/reports/monthly", response_model=MonthlyReportResponse)
def monthly_report(
    month: str = Query(..., pattern=r"^\d{4}-(0[1-9]|1[0-2])$", description="UTC 月 YYYY-MM"),
    channel: str | None = Query(default=None, description="不传则返回该月全部渠道"),
) -> MonthlyReportResponse:
    """月报查询：只读预计算表 monthly_report，不重扫原始日志。"""
    if channel is not None and channel not in config.CHANNELS:
        raise HTTPException(status_code=422, detail=f"channel 只能是 {config.CHANNELS} 之一")

    with get_connection() as conn:
        if channel is None:
            rows = conn.execute(
                "SELECT * FROM monthly_report WHERE report_month=? ORDER BY channel",
                (month,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM monthly_report WHERE report_month=? AND channel=?",
                (month, channel),
            ).fetchall()

    items = [
        {
            "report_month": r["report_month"],
            "channel": r["channel"],
            "reminders_sent": r["reminders_sent"],
            "attributed_count": r["attributed_count"],
            "pairing_ids": [int(x) for x in r["pairing_ids"].split(",") if x],
        }
        for r in rows
    ]
    return MonthlyReportResponse(report_month=month, channel=channel, items=items)


@app.get("/v1/pairings", response_model=list[PairingItem])
def list_pairings(
    month: str | None = Query(default=None, pattern=r"^\d{4}-(0[1-9]|1[0-2])$"),
    channel: str | None = Query(default=None),
    student_id: str | None = Query(default=None),
) -> list[PairingItem]:
    """配对明细查询（核对/调试用），同样只读预计算的 pairings 表。"""
    if channel is not None and channel not in config.CHANNELS:
        raise HTTPException(status_code=422, detail=f"channel 只能是 {config.CHANNELS} 之一")

    sql = "SELECT * FROM pairings WHERE 1=1"
    params: list = []
    if month is not None:
        sql += " AND report_month=?"
        params.append(month)
    if channel is not None:
        sql += " AND channel=?"
        params.append(channel)
    if student_id is not None:
        sql += " AND student_id=?"
        params.append(student_id)
    sql += " ORDER BY id"

    with get_connection() as conn:
        rows = conn.execute(sql, params).fetchall()
    return [
        PairingItem(
            pairing_id=r["id"],
            student_id=r["student_id"],
            session_id=r["session_id"],
            reminder_record=r["reminder_record"],
            checkin_record=r["checkin_record"],
            reminder_ts=r["reminder_ts"],
            checkin_ts=r["checkin_ts"],
            channel=r["channel"],
            report_month=r["report_month"],
        )
        for r in rows
    ]
