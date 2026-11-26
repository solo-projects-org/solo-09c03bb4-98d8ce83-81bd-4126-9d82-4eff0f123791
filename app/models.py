"""Pydantic 请求/响应模型与字段校验。"""
from __future__ import annotations

import re
from typing import Literal, Optional

from pydantic import BaseModel, Field, field_validator, model_validator

RecordType = Literal["reminder", "checkin"]
Operation = Literal["insert", "update", "delete"]

_MONTH_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,64}$")


def _check_id(value: str) -> str:
    if not _ID_RE.match(value):
        raise ValueError("只允许 1-64 位字母、数字及 . _ : - 字符")
    return value


class BatchRecord(BaseModel):
    """批量补报/更正/撤销的单条指令。"""

    op: Operation
    record_type: RecordType
    record_id: str
    student_id: Optional[str] = Field(default=None, max_length=64)
    session_id: Optional[str] = Field(default=None, max_length=64)
    ts: Optional[int] = Field(default=None)
    channel: Optional[Literal["in_app", "sms"]] = None

    @field_validator("record_id", "student_id", "session_id")
    @classmethod
    def _validate_id(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return v
        return _check_id(v)

    @field_validator("ts")
    @classmethod
    def _validate_ts(cls, v: Optional[int]) -> Optional[int]:
        if v is not None and v < 0:
            raise ValueError("UTC 秒必须为非负整数")
        return v

    @model_validator(mode="after")
    def _validate_shape(self) -> "BatchRecord":
        if self.op == "delete":
            # 撤销只需定位记录号；record_type 仍要求提供以便校验类型一致性
            return self
        # insert / update 必须给全业务字段
        missing = [
            name
            for name in ("student_id", "session_id", "ts")
            if getattr(self, name) is None
        ]
        if missing:
            raise ValueError(f"{self.op} 操作缺少必填字段: {', '.join(missing)}")
        if self.record_type == "reminder":
            if self.channel is None:
                raise ValueError("reminder 记录必须带 channel")
        elif self.channel is not None:
            raise ValueError("checkin 记录不允许带 channel")
        return self


class BatchResponse(BaseModel):
    accepted: bool
    applied: int
    affected_student_sessions: list[str] = Field(default_factory=list)
    errors: list[str] = Field(default_factory=list)


class PairingItem(BaseModel):
    pairing_id: int
    student_id: str
    session_id: str
    reminder_record: str
    checkin_record: str
    reminder_ts: int
    checkin_ts: int
    channel: str
    report_month: str


class MonthlyReportItem(BaseModel):
    report_month: str
    channel: str
    reminders_sent: int
    attributed_count: int
    pairing_ids: list[int]


class MonthlyReportResponse(BaseModel):
    report_month: str
    channel: Optional[str]
    items: list[MonthlyReportItem]
