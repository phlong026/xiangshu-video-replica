"""告警配置只复用已有管理账号和邮件通道，不推导新的外发权限。"""

import json
import logging
from typing import Any, Literal, get_args

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.db_portable import BusinessConnection

AlertKey = Literal[
    "failure_rate",
    "unconfigured_rates",
    "reconciliation",
    "sensitive_events",
    "collection_budget",
    "provider_balance_error",
    "uncertain_generation_review",
    "first_frame_quality_rejection",
    "first_frame_choice_pending",
]
logger = logging.getLogger(__name__)
_ALERT_KEYS = frozenset(get_args(AlertKey))

RecordType = Literal[
    "VIDEO",
    "ORAL_VIDEO",
    "ORAL_AVATAR",
    "ORAL_VOICE",
    "FIRST_FRAME_IMAGE",
    "CHARACTER_SHEET_IMAGE",
    "CHARACTER_VIEW_IMAGE",
    "SOURCE_FRAME_AI_SCORE",
    "SOURCE_FRAME_PROCESS",
    "ANALYSIS",
    "REPLICA_PIPELINE",
]


class NotificationPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")

    key: AlertKey
    enabled: bool = True
    threshold_count: int = Field(default=1, ge=1, le=1000000)
    window_minutes: int = Field(default=1440, ge=1, le=10080)
    recipient_user_id: str | None = Field(default=None, max_length=200)
    # 空通道显式待配置；空接收人沿用当前设置，不修改既有收件人。
    channel: Literal["email"] | None = "email"

    @model_validator(mode="after")
    def fixed_event_count(self) -> "NotificationPolicy":
        if self.key == "provider_balance_error":
            # 出现一次就该报，数量阈值固定为 1。它统计的是「窗口内出现过几次」，
            # 充值后错误不再新增——沿用 24 小时默认窗口会让告警被每小时一封的
            # 摘要持续重发一天，所以默认窗口收短到一小时（显式配置仍然尊重）。
            if self.threshold_count != 1:
                raise ValueError("余额不足告警出现一次即报，事件数必须为1")
            if "window_minutes" not in self.model_fields_set:
                self.window_minutes = 60
        elif (
            self.key
            in {
                "failure_rate",
                "collection_budget",
                "uncertain_generation_review",
                "first_frame_choice_pending",
            }
            and self.threshold_count != 1
        ):
            # 成片待核对超时、等客户选首帧超时同理：超过时限仍没动的任务一条就要人工处理。
            raise ValueError("失败率、预算与超时类告警的事件数必须为1")
        elif (
            self.key == "first_frame_quality_rejection"
            and "threshold_count" not in self.model_fields_set
        ):
            # 首帧因画面结构问题被否：偶尔一张是模型正常波动，凑够几张才值得看。
            self.threshold_count = 4
        return self


class FailureRule(BaseModel):
    model_config = ConfigDict(extra="forbid")

    record_type: RecordType
    error_code: str | None = Field(default=None, min_length=1, max_length=200)
    threshold_percent: float = Field(ge=0, le=100)
    min_sample_size: int = Field(ge=1, le=1000000)


def _stored_payload(value: object) -> list[object]:
    parsed = json.loads(value) if isinstance(value, str) else value
    if not isinstance(parsed, list):
        raise ValueError("告警配置必须是数组")
    return list(parsed)


def _unknown_policy_key(value: object) -> str | None:
    """条目是更新的版本写入、本版本不认识的策略时返回其类别，否则 None。"""
    key = value.get("key") if isinstance(value, dict) else None
    return key if isinstance(key, str) and key not in _ALERT_KEYS else None


def load_alert_rules(
    conn: BusinessConnection,
) -> tuple[list[NotificationPolicy], list[FailureRule]]:
    row = conn.execute(
        "SELECT notification_policies_json,failure_rules_json FROM alert_settings WHERE id=1"
    ).fetchone()
    if row is None:
        return [], []
    policies: list[NotificationPolicy] = []
    for value in _stored_payload(row[0]):
        unknown_key = _unknown_policy_key(value)
        if unknown_key is not None:
            # 跳过而不是整体校验失败：否则告警配置读不出来，回滚旧版本时整页告警
            # 随之失效（评审 F11）。
            logger.warning("skip alert policy unknown to this version: %s", unknown_key)
            continue
        policies.append(NotificationPolicy.model_validate(value))
    return (
        policies,
        [FailureRule.model_validate(v) for v in _stored_payload(row[1])],
    )


def preserved_policy_entries(stored_raw: object) -> list[dict[str, Any]]:
    """存储的原始策略里本版本不认识的条目：整体覆盖写入时原样带回。

    设置读取接口只返回本版本认识的策略，值守在当前版本编辑任意类别后提交的
    列表里没有它们——不带回的话，更新的版本写入的类别会在这次保存里被删掉
    （评审 R2-07）。
    """
    try:
        values = _stored_payload(stored_raw)
    except ValueError:
        return []
    return [
        dict(value) for value in values if isinstance(value, dict) and _unknown_policy_key(value)
    ]


def policy_for(key: str, policies: list[NotificationPolicy]) -> NotificationPolicy:
    return next((p for p in policies if p.key == key), NotificationPolicy(key=key))  # type: ignore[arg-type]
