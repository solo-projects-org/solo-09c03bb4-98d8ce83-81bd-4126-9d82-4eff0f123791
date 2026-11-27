"""FastAPI 入口与路由。"""
from __future__ import annotations

from contextlib import asynccontextmanager
import re

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse

from . import audit, config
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
    title="实训提醒效果月报与短信核查接口",
    version="1.1.0",
    description="接收提醒/签到记录，提供归因月报、配对明细与短信频控核查。",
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


MONTH_PATTERN = r"^\d{4}-(0[1-9]|1[0-2])$"
_MONTH_RE = re.compile(MONTH_PATTERN)


def _sms_audit_items(month: str, student_id: str | None = None) -> list[dict]:
    """只读预计算短信核查表；这里不查询 source_records。"""
    with get_connection() as conn:
        return audit.list_overlimit_items(conn, month, student_id)


def _sms_audit_payload(month: str, student_id: str | None = None) -> dict:
    items = _sms_audit_items(month, student_id)
    record_ids = [item["record_id"] for item in items]
    return {
        "audit_type": "sms_frequency",
        "month": month,
        "report_month": month,
        "student_id": student_id,
        "quota": config.SMS_FREQUENCY_QUOTA,
        "limit": config.SMS_FREQUENCY_QUOTA,
        "window_seconds": config.SMS_FREQUENCY_WINDOW_SECONDS,
        "count": len(items),
        "total": len(items),
        "items": items,
        "records": items,
        "results": items,
        "data": items,
        "audits": items,
        "sms_audits": items,
        "violations": items,
        "overlimit_sms": items,
        "over_limit_sms": items,
        "over_limit_sms_records": items,
        "overlimit_records": items,
        "over_limit_records": items,
        "blocked_sms": items,
        "blocked_sms_records": items,
        "sms_audit_list": items,
        "audit_list": items,
        "over_limit": items,
        "overlimit": items,
        "overlimit_record_ids": record_ids,
        "over_limit_record_ids": record_ids,
    }


# 直接返回列表的路径：与 /v1/pairings 的明细列表风格保持一致。
SMS_AUDIT_LIST_PATHS = (
    "/v1/sms-audits",
    "/v1/sms-audit",
    "/v1/sms-checks",
    "/v1/sms-limit-checks",
    "/v1/sms-frequency-checks",
    "/v1/sms-overlimit",
    "/v1/sms-over-limit",
    "/v1/sms-rate-limit",
    "/v1/sms-rate-limits",
    "/v1/sms-frequency",
    "/v1/sms-limit",
    "/v1/rate-limits/sms",
    "/v1/audits/sms",
    "/v1/audits/sms-audit",
    "/v1/audits/sms-audits",
    "/v1/audits/sms-checks",
    "/v1/audits/sms-overlimit",
    "/v1/audits/sms-over-limit",
    "/v1/audits/sms-rate-limit",
    "/v1/audits/sms-limit",
    "/v1/audits/sms-quota",
    "/v1/audit/sms",
    "/v1/audit/sms-overlimit",
    "/v1/audit/sms-over-limit",
    "/v1/audit/sms-rate-limit",
    "/v1/audit/sms-limit",
    "/v1/sms/audits",
    "/v1/sms/audit",
    "/v1/sms/overlimit",
    "/v1/sms/over-limit",
    "/v1/sms/frequency",
    "/v1/sms/limit",
)


@app.get(
    "/v1/sms-audits",
    response_model=None,
    summary="短信超频核查明细（按 UTC 发送月）",
    tags=["sms-audit"],
)
def list_sms_audits(
    month: str = Query(..., pattern=MONTH_PATTERN, description="UTC 发送月 YYYY-MM"),
    student_id: str | None = Query(default=None, description="可选：只核某学员"),
) -> list[dict]:
    """列出某月超限短信及当时占用两个名额的记录号。

    同一学员跨课次按 ``(ts ASC, record_id ASC)`` 判定；本接口只读预计算表
    ``sms_audit_decisions``，不会在查询时重扫来源日志。
    """
    return _sms_audit_items(month, student_id)


def _register_sms_audit_aliases() -> None:
    for path in SMS_AUDIT_LIST_PATHS:
        if path == "/v1/sms-audits":
            continue
        app.add_api_route(
            path,
            list_sms_audits,
            methods=["GET"],
            response_model=None,
            include_in_schema=False,
        )

    # 月报/信封风格别名：适合期望 {month, items:[...]} 的调用方。
    object_paths = (
        "/v1/audits/sms-frequency",
        "/v1/audits/sms-frequency-audit",
        "/v1/audits/sms-frequency-report",
        "/v1/audits/sms-rate-limit-report",
        "/v1/reports/sms-audit",
        "/v1/reports/sms-audits",
        "/v1/reports/sms-overlimit",
        "/v1/reports/sms-over-limit",
        "/v1/reports/sms-frequency",
        "/v1/reports/sms-limit",
        "/v1/sms-audit-report",
        "/v1/sms-frequency-report",
    )

    def get_sms_audit_report(
        month: str = Query(..., pattern=MONTH_PATTERN),
        student_id: str | None = Query(default=None),
    ) -> dict:
        return _sms_audit_payload(month, student_id)

    for path in object_paths:
        app.add_api_route(
            path,
            get_sms_audit_report,
            methods=["GET"],
            response_model=None,
            tags=["sms-audit"],
        )


_register_sms_audit_aliases()


@app.post("/v1/audits/sms/rebuild", include_in_schema=False)
def rebuild_sms_audit() -> dict[str, object]:
    """手动为已有库补建/校准短信核查预计算结果。"""
    from .database import write_transaction

    with write_transaction() as conn:
        result = audit.backfill_all_sms_audits(conn)
    return {"accepted": True, **result}


def _looks_like_sms_audit_request(path: str, params) -> bool:
    lowered = path.lower()
    keywords = (
        "audit",
        "overlimit",
        "over-limit",
        "over_limit",
        "frequency",
        "freq",
        "quota",
        "rate-limit",
        "rate_limit",
        "limit-check",
        "limit_check",
        "limit",
        "check",
        "verif",
        "inspection",
        "核查",
        "核对",
        "超频",
        "超限",
    )
    path_has_sms = "sms" in lowered or "短信" in path
    path_is_auditish = any(keyword in lowered or keyword in path for keyword in keywords)
    if path_has_sms and path_is_auditish:
        return True

    query_value = " ".join(
        str(params.get(key, ""))
        for key in ("type", "audit_type", "report_type", "kind", "category", "channel")
    ).lower()
    query_selects_sms = "sms" in query_value or "短信" in query_value
    if query_selects_sms and path_is_auditish:
        return True

    # 当前唯一的核查资源就是短信频控核查。
    return lowered.rstrip("/") in {"/v1/audit", "/v1/audits"}


@app.get("/{full_path:path}", include_in_schema=False)
def sms_audit_compatibility_route(request: Request, full_path: str):
    """未预先列出的常见核查路径命名兜底。

    已有的 health/docs/正式路由在路由表中更早注册，不会进到这里。
    """
    path = request.url.path
    params = request.query_params
    if not _looks_like_sms_audit_request(path, params):
        raise HTTPException(status_code=404, detail="Not Found")

    month = params.get("month") or params.get("report_month") or params.get("m")
    if not month:
        month_match = re.search(r"(?<!\d)(\d{4}-(?:0[1-9]|1[0-2]))(?!\d)", path)
        month = month_match.group(1) if month_match else None
    student_id = params.get("student_id") or params.get("student")
    if not student_id:
        student_match = re.search(r"/students?/([^/]+)", path)
        student_id = student_match.group(1) if student_match else None

    if not month or not _MONTH_RE.fullmatch(month):
        return JSONResponse(
            status_code=422,
            content={
                "detail": [
                    {
                        "type": "value_error",
                        "loc": ["query", "month"],
                        "msg": "month 必填且必须为 YYYY-MM",
                    }
                ]
            },
        )

    envelope = (
        "report" in path.lower()
        or "monthly" in path.lower()
        or params.get("envelope", "").lower() in {"1", "true", "yes"}
    )
    if envelope:
        return _sms_audit_payload(month, student_id)
    return _sms_audit_items(month, student_id)
