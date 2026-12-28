from __future__ import annotations

from typing import Self

from pydantic import BaseModel

from app.db_portable import BusinessRow


class TaskResponse(BaseModel):
    id: str
    status: str
    attempt: int
    error_code: str | None
    error_message: str | None
    retryable: bool
    created_at: str
    updated_at: str
    started_at: str | None
    completed_at: str | None

    @classmethod
    def from_row(cls, row: BusinessRow, *, status: str, **fields: object) -> Self:
        # 对账操作的状态由锁和结果推导，错误正文只取脱敏列。
        message = row["error_message_redacted"]
        return cls(
            id=str(row["id"]),
            status=status,
            attempt=int(row["attempt"]),
            error_code=None if row["error_code"] is None else str(row["error_code"]),
            error_message=None if message is None else str(message),
            retryable=bool(row["retryable"]),
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
            started_at=None if row["started_at"] is None else str(row["started_at"]),
            completed_at=None if row["completed_at"] is None else str(row["completed_at"]),
            **fields,
        )
