"""口播交付凭证只在原任务和主动领取接口内使用。"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

if TYPE_CHECKING:
    from app.hifly import HiflyVideoTaskSnapshot

ORAL_RESULT_HOST = "hfcdn.lingverse.co"


def valid_result_url(value: object) -> bool:
    if not isinstance(value, str) or not value.isascii() or not value.isprintable():
        return False
    if any(char in value for char in (" ", "\\", "#")):
        return False
    try:
        parts = urlsplit(value)
    except ValueError:
        return False
    return (
        parts.scheme == "https"
        and parts.netloc.lower() == ORAL_RESULT_HOST
        and parts.path.startswith("/")
        and len(parts.path) > 1
    )


def confirmed_result(row: dict[str, Any], snapshot: HiflyVideoTaskSnapshot) -> bool:
    """只接受原任务的成功回执。历史重试和再次领取都不能改写计费时长。"""
    return (
        snapshot.status == "DONE"
        and bool(row.get("vendor_task_id"))
        and str(snapshot.raw.get("task_id", row["vendor_task_id"])) == str(row["vendor_task_id"])
        and valid_result_url(snapshot.video_url)
        and isinstance(snapshot.duration, int)
        and not isinstance(snapshot.duration, bool)
        and 0 < snapshot.duration < 10**12  # duration_sec 为 numeric(18,6)
        and row.get("duration_sec") in (None, snapshot.duration)
    )


def submitted_without_asset(row: dict[str, Any]) -> bool:
    return (
        row.get("result_asset_id") is None
        and row.get("submission_state") == "SUBMITTED"
        and row.get("provider_charge_state") == "CHARGED"
        and bool(str(row.get("vendor_task_id") or "").strip())
    )


def has_direct_result(row: dict[str, Any]) -> bool:
    return (
        row["status"] == "SUCCEEDED"
        and submitted_without_asset(row)
        and (row.get("duration_sec") or 0) > 0
        and valid_result_url(row.get("provider_result_url"))
    )
