"""失败率告警（方案 P1-5）：按任务类型与错误码统计窗口内失败率。

方案原文要求「同一原因短时间大量出现」时，管理端能替技术负责人把
「个别客户的问题」和「整体故障」分开：本模块给「通知与告警」页提供
单一数据源——类型级失败率 + 类型内 Top 错误码（带 runbook 的分类 /
处理人 / 建议，与生成记录同一份词典）。

统计口径与「生成记录」列表一致：只数终局行（SUCCEEDED / FAILED /
SUBMISSION_UNCERTAIN / ARCHIVE_FAILED / UNKNOWN），窗口按 ``updated_at``
（最后一次状态变化）落在窗口内（默认近 1 小时）。客户取消不进分母——把「客户改
主意」算成故障会污染告警；进行中更不算——长任务会持续稀释失败率。

窗口 / 阈值 / 最小样本与接收人现读 ``alert_settings`` 单行表（P2-4 落地，
P1-5 写的「先做模块常量、配置落地后改读」已兑现）：报告与设置页读同一
行配置，模块常量退为设置行缺失时的兜底默认。
"""

from __future__ import annotations

import json
import logging
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, get_args

import psycopg
from fastapi import APIRouter, Request, Response
from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.admin_auth_routes import AdminReader, SettingsWriter
from app.admin_dates import utc_timestamp_sql
from app.admin_write_contract import AdminService, write_admin_audit
from app.admin_write_contract import AdminWriteContract as AdminWriteRequest
from app.admin_write_contract import http_error as _http
from app.alert_policy import (
    AlertKey,
    FailureRule,
    NotificationPolicy,
    load_alert_rules,
    policy_for,
    preserved_policy_entries,
)
from app.db_pg import pg_transaction
from app.db_portable import BusinessConnection
from app.failure_runbook import failure_explanation
from app.hifly import VENDOR_CODE_INSUFFICIENT_CREDITS
from app.replica_pipeline import FIRST_FRAME_REVIEW_REASON_UNCERTAIN_TIMEOUT

router = APIRouter(prefix="/api/control", tags=["admin-alerts"])
logger = logging.getLogger(__name__)

FAILURE_RATE_WINDOW_MINUTES = 60
FAILURE_RATE_THRESHOLD_PERCENT = 30.0
# 小样本保护：近 1 小时只有个位数任务时，1/2 失败 = 50% 也不能算「突增」，
# 否则夜间低峰期会被单条失败刷屏。
FAILURE_RATE_MIN_SAMPLE = 5
# 复刻任务的成片提交结果待核对超过该时长仍未完成自动对账：通常在几分钟内
# 对账完成，超过时限说明自动对账反复失败，任务一直占着客户的在途名额。
UNCERTAIN_GENERATION_REVIEW_MINUTES = 120
# 一键复刻等客户选首帧超过该时长仍未处理：卡片与消息中心都提醒过了还是没动，
# 多半是客户放弃了或没看到；任务自发起起按有效运行时长累计 24 小时仍未推进到
# 确认费用会自动过期（执行期限从发起算，不是从开始等选图算），已扣费用不退。
FIRST_FRAME_CHOICE_PENDING_MINUTES = 120
# 首帧自动质检里「重试也大概率不过」的问题码：画面结构没按人物/服装重建。
# 与流水线结构性早停用的是同一组，这里只用于告警归类。
FIRST_FRAME_STRUCTURAL_ISSUES = (
    "HEAD_ONLY_REPLACEMENT",
    "OUTFIT_MISMATCH",
    "FULL_PERSON_RECONSTRUCTION_INCOMPLETE",
    "ORIGINAL_BODY_RETAINED",
)

# 接收人候选 = 管理端两种角色；设置页接收人下拉与更新校验共用这份定义。
_RECIPIENT_ROLES = ("admin", "auditor")
# 设置端点 fail-closed 的兜底文案（写侧由 write_with_idempotency 使用）。
_UNAVAILABLE_CODE = "ALERT_SETTINGS_SERVICE_UNAVAILABLE"
_UNAVAILABLE_MESSAGE = "告警设置需要 PostgreSQL 运行时。"

# 展示上限：每类任务最多列出几个错误码——告警页是「一眼看出」，不是账本。

_SUCCEEDED_STATUSES = ("SUCCEEDED",)
_FAILED_STATUSES = ("FAILED", "SUBMISSION_UNCERTAIN", "ARCHIVE_FAILED", "UNKNOWN")
_COUNTED_STATUSES = _SUCCEEDED_STATUSES + _FAILED_STATUSES

# 口播表没有 error_code 列（只有原始 error_message）：展示码按状态映射，
# 与记录组装处（control_routes.oral_error_codes）同一口径。
_ORAL_ERROR_CODE_CASE = """(CASE task.status
                WHEN 'SUBMISSION_UNCERTAIN' THEN 'ORAL_SUBMISSION_UNCERTAIN'
                WHEN 'ARCHIVE_FAILED' THEN 'ORAL_ARCHIVE_FAILED'
                WHEN 'FAILED' THEN 'ORAL_TASK_FAILED'
                ELSE NULL
            END)"""

# 取帧与语义质量打分共表：沿用记录列表的审计判定分开统计——两类失败的
# 处理方向不同（重新取帧 vs 重新打分），合并计数会掩盖单边故障。
_SOURCE_FRAME_TYPE_CASE = """(CASE WHEN EXISTS (
                    SELECT 1 FROM audit_logs AS quality_audit
                    WHERE quality_audit.action = 'source_frame.semantic_quality_started'
                      AND quality_audit.entity_id = task.id
                ) THEN 'SOURCE_FRAME_AI_SCORE' ELSE 'SOURCE_FRAME_PROCESS' END)"""

# (record_type 表达式, 源表, error_code 表达式)；顺序即 UNION 顺序。
_BRANCHES: tuple[tuple[str, str, str], ...] = (
    ("'VIDEO'", "generation_tasks", "task.error_code"),
    ("'ORAL_VIDEO'", "oral_tasks", _ORAL_ERROR_CODE_CASE),
    ("'FIRST_FRAME_IMAGE'", "first_frame_tasks", "task.error_code"),
    ("'CHARACTER_SHEET_IMAGE'", "character_sheet_tasks", "task.error_code"),
    ("'CHARACTER_VIEW_IMAGE'", "character_generation_tasks", "task.error_code"),
    (_SOURCE_FRAME_TYPE_CASE, "source_frame_tasks", "task.error_code"),
    ("'ANALYSIS'", "analysis_tasks", "task.error_code"),
    (
        "'ORAL_AVATAR'",
        "oral_avatars",
        "CASE WHEN task.status='FAILED' THEN 'ORAL_AVATAR_FAILED' ELSE NULL END",
    ),
    (
        "'ORAL_VOICE'",
        "oral_voices",
        "CASE WHEN task.status='FAILED' THEN 'ORAL_VOICE_FAILED' ELSE NULL END",
    ),
    # 全自动复刻编排：失败码写在 stage_detail.failureCode；终态口径由 state_sql 映射
    # （DELIVERED / DELIVERED_PARTIAL → SUCCEEDED，FAILED → FAILED，取消与过期不计）。
    (
        "'REPLICA_PIPELINE'",
        "replica_pipeline_tasks",
        "task.stage_detail->>'failureCode'",
    ),
)


class FailureRateError(BaseModel):
    """类型内单个错误码的失败计数；分类/处理人是稳定代码（标签由前端翻译），建议来自 runbook。"""

    model_config = ConfigDict(extra="forbid")

    error_code: str | None
    count: int
    total: int = 0
    failure_rate_percent: float = 0
    threshold_percent: float = FAILURE_RATE_THRESHOLD_PERCENT
    min_sample_size: int = FAILURE_RATE_MIN_SAMPLE
    exceeded: bool = False
    category: str | None
    owner: str | None
    advice: str | None


class FailureRateGroup(BaseModel):
    """单类任务的窗口内失败率与主要错误码。"""

    model_config = ConfigDict(extra="forbid")

    record_type: str
    threshold_percent: float = FAILURE_RATE_THRESHOLD_PERCENT
    min_sample_size: int = FAILURE_RATE_MIN_SAMPLE
    total: int
    failed: int
    failure_rate_percent: float
    exceeded: bool
    top_errors: list[FailureRateError]


class FailureRateReport(BaseModel):
    """「通知与告警」页的失败率报告；``alerting`` 为真时提醒技术负责人。"""

    model_config = ConfigDict(extra="forbid")

    generated_at: str
    window_minutes: int
    threshold_percent: float
    min_sample_size: int
    recipient_user_id: str | None
    recipient_display_name: str | None
    total: int
    failed: int
    failure_rate_percent: float
    exceeded: bool
    alerting: bool
    groups: list[FailureRateGroup]


@dataclass(frozen=True)
class FailureRateSettings:
    """失败率告警口径 + 接收人（``alert_settings`` 单行表的读取结果）。"""

    window_minutes: int
    threshold_percent: float
    min_sample_size: int
    recipient_user_id: str | None
    recipient_display_name: str | None


def _failure_rate_percent(failed: int, total: int) -> float:
    return round(failed * 100 / total, 1) if total > 0 else 0.0


def _exceeds_threshold(
    failed: int, total: int, *, threshold_percent: float, min_sample_size: int
) -> bool:
    if failed <= 0 or total < min_sample_size:
        return False
    return failed * 100 / total >= threshold_percent


def load_failure_rate_settings(conn: BusinessConnection) -> FailureRateSettings:
    """读取单行设置；行缺失时兜底模块常量（只可能出现在手工清库的瞬间）。

    报告宁可继续按默认口径服务，也不因配置行缺失整体不可用——与未知
    错误码 fail-open 的展示口径一致。
    """
    row = conn.execute(
        "SELECT s.failure_rate_window_minutes, s.failure_rate_threshold_percent, "
        "       s.failure_rate_min_sample, s.recipient_user_id, u.display_name "
        "FROM alert_settings AS s "
        "LEFT JOIN users AS u ON u.id = s.recipient_user_id "
        "WHERE s.id = 1"
    ).fetchone()
    if row is None:
        return FailureRateSettings(
            window_minutes=FAILURE_RATE_WINDOW_MINUTES,
            threshold_percent=FAILURE_RATE_THRESHOLD_PERCENT,
            min_sample_size=FAILURE_RATE_MIN_SAMPLE,
            recipient_user_id=None,
            recipient_display_name=None,
        )
    return FailureRateSettings(
        window_minutes=int(row[0]),
        threshold_percent=float(row[1]),
        min_sample_size=int(row[2]),
        recipient_user_id=None if row[3] is None else str(row[3]),
        recipient_display_name=None if row[4] is None else str(row[4]),
    )


def build_failure_rate_report(
    conn: BusinessConnection,
    *,
    now: datetime | None = None,
    settings: FailureRateSettings | None = None,
    alert_rules: tuple[list[NotificationPolicy], list[FailureRule]] | None = None,
) -> FailureRateReport:
    """窗口内各类型任务的终局失败率，聚合时复用同一份告警设置和规则。"""
    moment = now.astimezone(UTC) if now else datetime.now(UTC)
    effective = settings or load_failure_rate_settings(conn)
    policies, rules = alert_rules or load_alert_rules(conn)
    cutoff = (moment - timedelta(minutes=effective.window_minutes)).isoformat()
    timestamp_sql = utc_timestamp_sql("task.updated_at", postgres=conn.is_postgres)
    window_parameter = "%s::timestamptz" if conn.is_postgres else "datetime(%s)"
    status_placeholders = ", ".join(["%s"] * len(_COUNTED_STATUSES))

    def state_sql(table: str) -> str:
        if table in {"oral_avatars", "oral_voices"}:
            return "CASE WHEN task.status='READY' THEN 'SUCCEEDED' ELSE task.status END"
        if table == "replica_pipeline_tasks":
            # 编排任务的状态口径与子任务不同：交付与部分交付算成功，失败算失败；
            # 取消（CANCELLED）与确认过期（EXPIRED）不进分母。
            return (
                "CASE task.status "
                "WHEN 'DELIVERED' THEN 'SUCCEEDED' "
                "WHEN 'DELIVERED_PARTIAL' THEN 'SUCCEEDED' "
                "ELSE task.status END"
            )
        return "task.status"

    union_sql = "\n            UNION ALL\n".join(
        f"""SELECT {record_type} AS record_type, {state_sql(table)} AS status,
                   {error_code} AS error_code
            FROM {table} AS task
            WHERE {timestamp_sql} >= {window_parameter}
              AND {state_sql(table)} IN ({status_placeholders})"""
        for record_type, table, error_code in _BRANCHES
    )
    params: list[Any] = []
    for _ in _BRANCHES:
        params.append(cutoff)
        params.extend(_COUNTED_STATUSES)
    rows = conn.execute(
        f"""
        SELECT record_type, status, error_code, COUNT(*) AS total
        FROM (
            {union_sql}
        ) AS terminal_rows
        GROUP BY record_type, status, error_code
        """,  # noqa: S608
        tuple(params),
    ).fetchall()

    totals: dict[str, int] = defaultdict(int)
    failed_by_type: dict[str, int] = defaultdict(int)
    error_counts: dict[str, dict[str | None, int]] = defaultdict(lambda: defaultdict(int))
    for row in rows:
        record_type = str(row["record_type"])
        count = int(row["total"])
        totals[record_type] += count
        if str(row["status"]) in _FAILED_STATUSES:
            failed_by_type[record_type] += count
            raw_code = row["error_code"]
            error_counts[record_type][str(raw_code) if raw_code is not None else None] += count

    groups: list[FailureRateGroup] = []
    for record_type, total in totals.items():
        rule = next(
            (r for r in rules if r.record_type == record_type and r.error_code is None), None
        )
        threshold = rule.threshold_percent if rule else effective.threshold_percent
        minimum = rule.min_sample_size if rule else effective.min_sample_size
        failed = failed_by_type.get(record_type, 0)
        top_errors: list[FailureRateError] = []
        for error_code, count in sorted(
            error_counts.get(record_type, {}).items(),
            key=lambda item: (-item[1], item[0] or ""),
        ):
            # 内容审核升级依赖服务商原话；告警页没有原话样本，按错误码
            # 静态分类展示（原话级判定在生成记录详情里做）。
            code_rule = next(
                (
                    r
                    for r in rules
                    if r.record_type == record_type
                    and r.error_code == error_code
                    and r.error_code is not None
                ),
                None,
            )
            code_threshold = code_rule.threshold_percent if code_rule else threshold
            code_minimum = code_rule.min_sample_size if code_rule else minimum
            explanation = failure_explanation(error_code)
            top_errors.append(
                FailureRateError(
                    error_code=error_code,
                    count=count,
                    total=total,
                    failure_rate_percent=_failure_rate_percent(count, total),
                    threshold_percent=code_threshold,
                    min_sample_size=code_minimum,
                    exceeded=_exceeds_threshold(
                        count, total, threshold_percent=code_threshold, min_sample_size=code_minimum
                    ),
                    category=explanation.category if explanation else None,
                    owner=explanation.owner if explanation else None,
                    advice=explanation.advice if explanation else None,
                )
            )
        groups.append(
            FailureRateGroup(
                record_type=record_type,
                threshold_percent=threshold,
                min_sample_size=minimum,
                total=total,
                failed=failed,
                failure_rate_percent=_failure_rate_percent(failed, total),
                exceeded=_exceeds_threshold(
                    failed,
                    total,
                    threshold_percent=threshold,
                    min_sample_size=minimum,
                ),
                top_errors=top_errors,
            )
        )
    # 超阈值的排最前（技术负责人先看到真问题），其余失败多的在前。
    groups.sort(
        key=lambda group: (not group.exceeded, -group.failed, -group.total, group.record_type)
    )

    total_all = sum(totals.values())
    failed_all = sum(failed_by_type.values())
    return FailureRateReport(
        generated_at=moment.isoformat(),
        window_minutes=effective.window_minutes,
        threshold_percent=effective.threshold_percent,
        min_sample_size=effective.min_sample_size,
        recipient_user_id=effective.recipient_user_id,
        recipient_display_name=effective.recipient_display_name,
        total=total_all,
        failed=failed_all,
        failure_rate_percent=_failure_rate_percent(failed_all, total_all),
        exceeded=_exceeds_threshold(
            failed_all,
            total_all,
            threshold_percent=effective.threshold_percent,
            min_sample_size=effective.min_sample_size,
        ),
        alerting=policy_for("failure_rate", policies).enabled
        and any(group.exceeded or any(e.exceeded for e in group.top_errors) for group in groups),
        groups=groups,
    )


@router.get("/alerts/failure-rate", response_model=FailureRateReport)
def read_failure_rate_report(_actor: AdminReader) -> FailureRateReport:
    """失败率报告（方案 P1-5「通知与告警」页数据源）；口径读设置单行表。

    只读端点走 ``AdminReader``；管理会话本身要求 PG 运行时
    （admin_runtime_routes 同约定），因此这里直接用 pg_transaction。
    """
    with pg_transaction() as raw:
        return build_failure_rate_report(BusinessConnection.postgres(raw))


# ---------------------------------------------------------------------------
# 告警总览（方案 P2「通知与告警」补齐）：四类告警一个数据源。
# 成本未配置 / 对账异常 / 高敏审计此前只有各自的散落视图，没有告警口径；
# 这里按「severity + 一句话结论 + 明细数字」聚合，供告警页首屏红黄条渲染。
# 推送通道（邮件/IM 投递）依赖部署侧出口配置，落地前先以页面醒目提醒承载。
# ---------------------------------------------------------------------------


class AlertOverviewItem(BaseModel):
    """一条告警：严重度 + 结论 + 跳转线索。"""

    model_config = ConfigDict(extra="forbid")

    key: str
    severity: Literal["danger", "warn"]
    headline: str
    detail: str
    count: int
    dedup_period: str | None = None


class AlertsOverview(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[AlertOverviewItem]
    recipient_display_name: str | None
    generated_at: str


def reconciliation_bucket_counts(conn: BusinessConnection) -> dict[str, int]:
    """三类对账异常的分桶计数（与 /billing-reconciliation 汇总逐字同口径）。"""
    row = conn.execute(
        """
        SELECT
          (SELECT count(*) FROM wallets w
             LEFT JOIN (
                 SELECT user_id,
                        SUM(available_delta) AS available_total,
                        SUM(reserved_delta) AS reserved_total
                 FROM wallet_transactions GROUP BY user_id
             ) AS ledger ON ledger.user_id = w.user_id
             WHERE w.available_credits <> COALESCE(ledger.available_total, 0)
                OR w.reserved_credits <> COALESCE(ledger.reserved_total, 0)),
          (SELECT count(*) FROM recharge_orders o
             WHERE o.status = 'PAID' AND NOT EXISTS (
                 SELECT 1 FROM wallet_transactions wt
                 WHERE wt.recharge_order_id = o.id AND wt.type = 'CHARGE')),
          (SELECT count(*) FROM wallet_transactions wt
             WHERE wt.type = 'CHARGE' AND NOT EXISTS (
                 SELECT 1 FROM recharge_orders o
                 WHERE o.id = wt.recharge_order_id AND o.status = 'PAID'))
        """
    ).fetchone()
    assert row is not None
    return {
        "wallet_mismatch": int(row[0] or 0),
        "paid_without_charge": int(row[1] or 0),
        "charge_without_paid_order": int(row[2] or 0),
    }


def _sensitive_audit_digest(
    conn: BusinessConnection, *, window_minutes: int = 1440
) -> list[dict[str, object]]:
    """近 24h 高敏审计事件的按动作摘要（口径同 admin_audit_routes.SENSITIVE_EVENTS）。"""
    from app.admin_audit_routes import SENSITIVE_EVENTS

    rows = conn.execute(
        f"""
        SELECT al.action, count(*) AS total, max({utc_timestamp_sql("al.created_at")}) AS last_at
        FROM audit_logs al
        WHERE al.action = ANY(%s)
          AND {utc_timestamp_sql("al.created_at")} >= clock_timestamp() - (%s * interval '1 minute')
        GROUP BY al.action
        ORDER BY total DESC, al.action
        """,
        (sorted(SENSITIVE_EVENTS), window_minutes),
    ).fetchall()
    return [
        {
            "action": str(row["action"]),
            "total": int(row["total"]),
            "last_at": _iso_timestamp(row["last_at"]),
        }
        for row in rows
    ]


# 各家用业务码表示「余额/积分不足」的 (服务商, 错误码)。键值都是代码里的常量，
# 不来自输入，直接拼进 SQL；服务商名只用于匹配，不出现在任何文案里。
_BALANCE_ERROR_VENDOR_CODES: dict[str, tuple[str, ...]] = {
    "hifly": (str(VENDOR_CODE_INSUFFICIENT_CREDITS),),
}
# 业务码按落库的原始字符串比对：调用日志允许按响应原文记录，可能是「" 1002 "」这样
# 带空白的，而业务层解析字符串业务码时是去首尾空白、去前导正号、按十进制整数比
# （「"001002"」「"+1002"」都认成 1002；正负号与数字之间有空格、下划线一律不认）。这里
# 同样归一：先去首尾空白，再去一个前导正号与前导 0（btrim 默认只去空格，所以都用
# 正则），否则响应里没有余额文案的这类会漏报（评审 R5-06 / R6-06）。
_BALANCE_ERROR_VENDOR_CODE_SQL = " OR ".join(
    f"(provider = '{provider}' "
    f"AND regexp_replace(regexp_replace(provider_error_code, '^\\s+|\\s+$', '', 'g'), "
    f"'^\\+?0*(?=[0-9])', '') = '{code}')"
    for provider, codes in _BALANCE_ERROR_VENDOR_CODES.items()
    for code in codes
)

# 任务类型 → 对值守说的中性服务名（不出现数据源供应商名称）。只收录代码里
# 确定会写 external_call_logs 的类型；这张表允许调用方自带标识（如内部存储、
# 充值渠道的调用），认不出的一律归入固定名称。
_BALANCE_SERVICE_LABELS = {
    "VIDEO": "视频生成服务",
    "FIRST_FRAME_IMAGE": "首帧图像服务",
    "CHARACTER_SHEET_IMAGE": "人物形象图服务",
    "CHARACTER_SHEET_QUALITY": "人物形象图质检服务",
    "CHARACTER_VIEW_IMAGE": "人物视图服务",
    "ANALYSIS": "视频拆解服务",
    "SOURCE_FRAME": "抽帧服务",
    "ORAL_VIDEO": "数字人口播服务",
    "ORAL_AVATAR": "数字人形象服务",
    "ORAL_VOICE": "声音克隆服务",
    "SCRIPT_REWRITE": "文案改写服务",
    "SCRIPT_FROM_AUDIO": "音频转写服务",
    "VIRAL_REFRESH": "爆款信息刷新服务",
    "PAN123": "素材存储服务",
    "RECHARGE_ORDER": "充值订单服务",
}
_UNKNOWN_SERVICE_LABEL = "外部服务"


def _balance_service_label(task_type: str) -> str:
    # 认不出的类型用固定名称、绝不回显原标识：任务类型来自调用方，直接拼进文案
    # 会把数据源供应商名称带进告警标题与邮件（评审 F05）。
    return _BALANCE_SERVICE_LABELS.get(task_type, _UNKNOWN_SERVICE_LABEL)


def _balance_errors_by_service(balance_errors: dict[str, int]) -> dict[str, int]:
    """按中性服务名归并后的失败次数：多个认不出的类型合成一项，避免标题里
    「2 项服务（外部服务、外部服务）」把同一名称报成多项。"""
    merged: dict[str, int] = {}
    for task_type, count in balance_errors.items():
        label = _balance_service_label(task_type)
        merged[label] = merged.get(label, 0) + count
    return merged


# 余额/积分不足的各家写法。英文只认资金语义：`insufficient` 单独出现太宽，
# 「insufficient permissions」「insufficient audio duration」这类无关失败
# 不能触发高危的余额告警（评审 F10）。HTTP 402 是「需要付款」的标准语义，
# 所有接入服务一致，保留。
_BALANCE_ERROR_MESSAGE_PATTERN = (
    r"余额不足|积分不足|insufficient[_ -]?(balance|credit|fund)|out of (credits?|balance|funds?)"
)


def _provider_balance_errors(conn: BusinessConnection, *, window_minutes: int) -> dict[str, int]:
    """近窗口「上游余额不足」失败的调用数，按任务类型分组。

    12-01 的余额不足持续 7 小时只留下一堆失败：失败率告警要凑窗口样本，
    这类错误一条就该报，不等比例阈值。判定不能只认 ``insufficient_balance``：
    12-30 口播线 5 条全败，服务商回的是业务码「积分不足」，响应里没有这个字样，
    告警一条都没报。各家写法不同——HTTP 402、错误码、中文原话——都算。
    """
    rows = conn.execute(
        f"""
        SELECT task_type, count(*) AS total FROM external_call_logs
        WHERE outcome = 'PROVIDER_ERROR'
          AND (response_body LIKE %s
               OR http_status = 402
               OR provider_message ~* %s
               OR {_BALANCE_ERROR_VENDOR_CODE_SQL})
          AND {utc_timestamp_sql("created_at")} >= clock_timestamp()
                - (%s * interval '1 minute')
        GROUP BY task_type
        """,
        ("%insufficient_balance%", _BALANCE_ERROR_MESSAGE_PATTERN, window_minutes),
    ).fetchall()
    return {str(row["task_type"] or ""): int(row["total"]) for row in rows}


def _first_frame_quality_rejections(
    conn: BusinessConnection, *, window_minutes: int
) -> tuple[int, int, int, dict[str, int]]:
    """近窗口一键复刻出图成功的首帧里，因结构性问题被自动质检否决的张数。

    返回 (出图成功总数, 未通过质检数, 其中结构性否决数, 各问题码否决数)。只看流水线
    自己的首帧（幂等键 ``pipeline:`` 开头）——手动项目的候选由客户自己判断，不算故障信号。
    """
    rows = conn.execute(
        f"""
        SELECT CASE WHEN pg_input_is_valid(v.payload_json, 'jsonb')
                    THEN v.payload_json::jsonb #> '{{candidates,-1,quality}}' END AS quality
        FROM first_frame_tasks t
        JOIN versions v ON v.id = t.result_version_id
        WHERE t.idempotency_key LIKE %s
          AND t.status = 'SUCCEEDED'
          AND {utc_timestamp_sql("t.updated_at")} >= clock_timestamp()
                - (%s * interval '1 minute')
        """,
        ("pipeline:%", window_minutes),
    ).fetchall()
    total = 0
    rejected = 0
    structural = 0
    by_issue: dict[str, int] = {}
    for row in rows:
        # 只取末张候选的质检字段：窗口最长七天，整份候选 payload 里带着
        # 每张图的归档信息，全量读回 Python 既占传输也没有用处（评审 F14）。
        try:
            quality = (
                json.loads(row["quality"]) if isinstance(row["quality"], str) else row["quality"]
            )
        except ValueError:
            continue
        if not isinstance(quality, dict):
            continue
        total += 1
        if quality.get("passed") is not False:
            continue
        rejected += 1
        codes = quality.get("issue_codes")
        hits = [
            code
            for code in FIRST_FRAME_STRUCTURAL_ISSUES
            if isinstance(codes, list) and code in codes
        ]
        if hits:
            structural += 1
            for code in hits:
                by_issue[code] = by_issue.get(code, 0) + 1
    return total, rejected, structural, by_issue


def _first_frame_choice_pending(conn: BusinessConnection) -> tuple[int, int]:
    """等客户选首帧超过 FIRST_FRAME_CHOICE_PENDING_MINUTES 的一键复刻任务数。

    返回 (总数, 其中卡片上有可选候选的数)；两者之差是此前的候选已随输入变化
    失效、需要客户去原项目重新生成的任务——值守提醒的话术不一样（评审 F13）。
    首帧任务还在「结果待核对」的不算：那是平台要核对回执，客户此刻无从选图，
    和客户摘要、消息中心是同一口径。观察超时留下的临时等待（reviewReason）整个
    存续期间都不算：管理员恢复核对只改子任务，流水线下一轮才重新裁决，旧的等待
    起点若继续计入，客户刚能操作就会被报成已等待数小时（评审 R3-02 / R2-04）。
    """
    row = conn.execute(
        """
        WITH waiting AS (
            SELECT t.stage_detail -> 'firstFrame' -> 'review' -> 'assetIds' AS asset_ids
            FROM replica_pipeline_tasks t
            LEFT JOIN first_frame_tasks ft ON ft.id = t.first_frame_task_id
            WHERE t.status = 'FIRST_FRAMING'
              AND ft.status IS DISTINCT FROM 'SUBMISSION_UNCERTAIN'
              AND COALESCE(t.stage_detail -> 'firstFrame' ->> 'reviewReason', '') <> %s
              AND jsonb_typeof(t.stage_detail -> 'firstFrame' -> 'review') = 'object'
              AND CASE
                    WHEN pg_input_is_valid(
                        t.stage_detail #>> '{firstFrame,reviewSince}', 'timestamptz'
                    )
                    THEN (t.stage_detail #>> '{firstFrame,reviewSince}')::timestamptz
                  END <= clock_timestamp() - (%s * interval '1 minute')
        )
        SELECT count(*) AS total,
               count(*) FILTER (
                   WHERE jsonb_typeof(asset_ids) = 'array' AND jsonb_array_length(asset_ids) > 0
               ) AS with_candidates
        FROM waiting
        """,
        (FIRST_FRAME_REVIEW_REASON_UNCERTAIN_TIMEOUT, FIRST_FRAME_CHOICE_PENDING_MINUTES),
    ).fetchone()
    if row is None:
        return 0, 0
    return int(row["total"] or 0), int(row["with_candidates"] or 0)


def _stale_uncertain_generation_reviews(conn: BusinessConnection) -> int:
    """成片提交结果待核对超时（超过 UNCERTAIN_GENERATION_REVIEW_MINUTES）的复刻任务数。

    未知提交不能判失败（重发会重复扣费），但一直待核对说明自动对账反复失败，
    任务占着客户的在途名额。超时后在告警总览标红，由管理员到生成记录核对原批次
    任务，确认无结果时走放弃入口收口并释放预占。
    """
    row = conn.execute(
        """
        SELECT count(*) FROM replica_pipeline_tasks
        WHERE status = 'NEEDS_REVIEW'
          AND stage_detail ->> 'generationReviewCode' = 'SUBMISSION_UNCERTAIN'
          AND stage_detail ->> 'generationReviewSince' ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}T'
          AND (stage_detail ->> 'generationReviewSince')::timestamptz
              <= clock_timestamp() - (%s * interval '1 minute')
        """,
        (UNCERTAIN_GENERATION_REVIEW_MINUTES,),
    ).fetchone()
    return int(row[0] or 0) if row is not None else 0


def build_alerts_overview(
    conn: BusinessConnection,
    *,
    buckets: dict[str, int] | None = None,
    unconfigured: int | None = None,
) -> AlertsOverview:
    """八类告警聚合：失败率 / 余额不足 / 成本未配置 / 对账异常 / 高敏审计 / 待核对超时 /
    首帧结构性否决 / 等客户选首帧超时。"""
    from app.billing_catalog import unconfigured_cost_services

    settings = load_failure_rate_settings(conn)
    policies, rules = load_alert_rules(conn)
    failure = build_failure_rate_report(conn, settings=settings, alert_rules=(policies, rules))
    items: list[AlertOverviewItem] = []
    breach = [
        group
        for group in failure.groups
        if group.exceeded or any(error.exceeded for error in group.top_errors)
    ]
    if breach:
        worst = max(breach, key=lambda group: group.failure_rate_percent)
        items.append(
            AlertOverviewItem(
                key="failure_rate",
                severity="danger",
                headline=f"{worst.record_type} 失败率 {worst.failure_rate_percent}% 超过阈值",
                detail=(
                    f"近 {failure.window_minutes} 分钟 "
                    f"{worst.failed}/{worst.total} 条失败；"
                    "按类型及错误码独立阈值展开见下方报告。"
                    + " ".join(
                        f"{g.record_type}/{e.error_code or '未记录码'}:"
                        f"{e.count}/{e.total}({e.failure_rate_percent}%)"
                        for g in breach
                        for e in g.top_errors
                        if e.exceeded
                    )
                ),
                count=sum(group.failed for group in breach),
            )
        )
    stale_uncertain = _stale_uncertain_generation_reviews(conn)
    if stale_uncertain:
        items.append(
            AlertOverviewItem(
                key="uncertain_generation_review",
                severity="danger",
                headline=(
                    f"{stale_uncertain} 条复刻任务成片结果待核对超过 "
                    f"{UNCERTAIN_GENERATION_REVIEW_MINUTES // 60} 小时"
                ),
                detail=(
                    "成片提交结果迟迟未完成自动对账，任务一直占用客户的在途名额。"
                    "请到生成记录核对原批次任务：查清结果后等待自动对账继续，"
                    "确认无结果时走放弃入口收口并释放预占。"
                ),
                count=stale_uncertain,
            )
        )
    balance_policy = policy_for("provider_balance_error", policies)
    balance_errors = _provider_balance_errors(conn, window_minutes=balance_policy.window_minutes)
    balance_total = sum(balance_errors.values())
    if balance_total:
        # 一处余额不足就直说是哪项服务；多项同时报说明是同一账户池，别让值守逐个排查。
        by_service = _balance_errors_by_service(balance_errors)
        affected = sorted(by_service, key=lambda label: -by_service[label])
        subject = (
            affected[0]
            if len(affected) == 1
            else f"{len(affected)} 项服务（{'、'.join(affected)}）"
        )
        breakdown = (
            ""
            if len(affected) == 1
            else "（" + "、".join(f"{label} {by_service[label]} 次" for label in affected) + "）"
        )
        items.append(
            AlertOverviewItem(
                key="provider_balance_error",
                severity="danger",
                headline=f"{subject}余额不足，已出现付费调用被拒",
                detail=(
                    f"近 {balance_policy.window_minutes} 分钟 {balance_total} 次调用"
                    f"返回余额不足错误{breakdown}；"
                    "受影响的任务会按失败结算并释放预占。请尽快为对应服务账户充值。"
                ),
                count=balance_total,
            )
        )
    quality_policy = policy_for("first_frame_quality_rejection", policies)
    generated, rejected, structural, by_issue = _first_frame_quality_rejections(
        conn, window_minutes=quality_policy.window_minutes
    )
    if structural:
        from app.replica_pipeline_routes import _FIRST_FRAME_ISSUE_MESSAGES  # noqa: PLC0415

        top = max(by_issue, key=lambda code: by_issue[code])
        top_label = _FIRST_FRAME_ISSUE_MESSAGES.get(top, top)
        items.append(
            AlertOverviewItem(
                key="first_frame_quality_rejection",
                severity="warn",
                headline=(
                    f"近 {quality_policy.window_minutes} 分钟 {structural} 张复刻首帧"
                    "因画面结构问题被质检否决"
                ),
                detail=(
                    f"一键复刻出图成功的首帧共 {generated} 张，{rejected} 张未通过自动质检，"
                    f"其中 {structural} 张没按目标人物与服装重建画面（最常见：{top_label}）。"
                    "这类候选重试大概率仍不过，流水线会叫停自动重试并转客户选图；"
                    "集中出现请核对人物参考图与首帧提示词。"
                ),
                count=structural,
            )
        )
    choice_pending, with_candidates = _first_frame_choice_pending(conn)
    if choice_pending:
        needs_regeneration = choice_pending - with_candidates
        guidance: list[str] = []
        if with_candidates:
            guidance.append(
                f"{with_candidates} 条卡片上已有候选，提醒客户在任务卡片或原项目选定一张即可继续"
            )
        if needs_regeneration:
            # 候选随输入变化（重选源画面或人物）整体失效：没有可选的图，只能重新生成。
            guidance.append(
                f"{needs_regeneration} 条此前的候选已失效，需要客户到原项目重新生成首帧"
            )
        items.append(
            AlertOverviewItem(
                key="first_frame_choice_pending",
                severity="danger",
                headline=(
                    f"{choice_pending} 条一键复刻等待客户选择首帧超过 "
                    f"{FIRST_FRAME_CHOICE_PENDING_MINUTES // 60} 小时"
                ),
                detail=(
                    "任务停在首帧阶段等客户处理，期间不生成也不扣费；"
                    + "；".join(guidance)
                    + "。任务自发起起按有效运行时长累计 24 小时仍未推进到确认费用会自动过期，"
                    "已扣的拆解与首帧费用不退。"
                ),
                count=choice_pending,
            )
        )
    if unconfigured is None:
        unconfigured = len(unconfigured_cost_services(conn))
    if unconfigured:
        items.append(
            AlertOverviewItem(
                key="unconfigured_rates",
                severity="warn",
                headline=f"{unconfigured} 项服务未配置成本单价",
                detail=(
                    # 实测指路纠偏（ADM-07）：系统设置没有"服务配置"页签，
                    # 实际入口是"价格与套餐 → 逐项成本与售价"。
                    "包括对客业务和过去 24 小时有实际用量的内部服务。请到"
                    "「系统设置 → 价格与套餐 → 逐项成本与售价」配置后续单价。"
                    "历史账目仍按当时的凭证核对。"
                ),
                count=unconfigured,
            )
        )
    if buckets is None:
        buckets = reconciliation_bucket_counts(conn)
    recon_total = sum(buckets.values())
    if recon_total:
        items.append(
            AlertOverviewItem(
                key="reconciliation",
                severity="danger" if buckets["paid_without_charge"] else "warn",
                headline=f"资金对账异常 {recon_total} 条",
                detail=(
                    f"已支付未入账 {buckets['paid_without_charge']} · "
                    f"入账但订单未支付 {buckets['charge_without_paid_order']} · "
                    f"钱包与流水不符 {buckets['wallet_mismatch']}；"
                    "明细在「资金中心 → 对账异常」。"
                ),
                count=recon_total,
            )
        )
    sensitive_policy = policy_for("sensitive_events", policies)
    sensitive = _sensitive_audit_digest(conn, window_minutes=sensitive_policy.window_minutes)
    if sensitive:
        sensitive_total = sum(int(str(item["total"])) for item in sensitive)
        top_action = str(sensitive[0]["action"])
        items.append(
            AlertOverviewItem(
                key="sensitive_events",
                severity="warn",
                headline=f"近 {sensitive_policy.window_minutes} 分钟高敏操作 {sensitive_total} 次",
                detail=(
                    f"最集中在 {top_action}（{int(str(sensitive[0]['total']))} 次）；"
                    "明细在「审计中心」，按分组「密钥与导出」筛选。"
                ),
                count=sensitive_total,
            )
        )
    from app.viral_collection_budget import collection_budget

    budget = collection_budget(conn)
    if budget["budget_usage_percent"] is not None and budget["budget_usage_percent"] >= 80:
        items.append(
            AlertOverviewItem(
                key="collection_budget",
                severity="warn",
                headline="本月已知采集成本已达预算80%",
                detail=f"已知使用率{budget['budget_usage_percent']:.1f}%；未知{budget['month_unknown_cost_count']}条、进行中{budget['month_pending_cost_count']}条单列，不按0成本处理。已知满额停定时采集，手动路径保持。",
                count=1,
                dedup_period=budget["budget_period_start"],
            )
        )
    items = [
        item
        for item in items
        if policy_for(item.key, policies).enabled
        and item.count >= policy_for(item.key, policies).threshold_count
    ]
    return AlertsOverview(
        items=items,
        recipient_display_name=settings.recipient_display_name,
        generated_at=datetime.now(UTC).isoformat(),
    )


@router.get("/alerts/overview", response_model=AlertsOverview)
def read_alerts_overview(
    _actor: AdminReader,
    response: Response,
    notify: bool = False,
) -> AlertsOverview:
    """告警总览（方案 P2）：四类告警的首屏红黄条数据源。

    notify=1时按类别配置投递；成功、失败、重试和去重写入alert_deliveries。
    预算按月、其他类别按小时去重。
    """
    response.headers["Cache-Control"] = "no-store"
    with pg_transaction() as raw:
        overview = build_alerts_overview(BusinessConnection.postgres(raw))
    if notify:
        notify_if_dangerous(overview)
    return overview


def notify_if_dangerous(overview: AlertsOverview) -> None:
    """保留旧入口名；达到独立阈值的warn与danger均可投递。"""
    if overview.items:
        _deliver_alert_email_quietly(overview)


def dispatch_alert_digest() -> None:
    """不依赖任何人打开控制台的告警推送入口（后台 Worker 定时调用）。

    ``notify=1`` 只在有人请求总览时才触发——夜里没人开后台，「推送通道」就永远不推。
    这里自己算一遍总览再投递；防打扰仍以 ``alert_notify_dedup`` 为准，所以调用得
    再勤，同一小时也最多一封。
    """
    with pg_transaction() as raw:
        overview = build_alerts_overview(BusinessConnection.postgres(raw))
    notify_if_dangerous(overview)


def _deliver_alert_email_quietly(overview: AlertsOverview) -> None:
    """各类通知独立认领、配置检查、失败可见；不让邮件故障影响业务。"""
    from app.alert_delivery import deliver_alerts

    deliver_alerts(overview)


# ---------------------------------------------------------------------------
# 通知与告警设置（P2-4）：接收人与失败率口径的读写
# ---------------------------------------------------------------------------

_SETTINGS_SELECT = (
    "SELECT s.recipient_user_id, u.display_name, s.failure_rate_window_minutes, "
    "       s.failure_rate_threshold_percent, s.failure_rate_min_sample, "
    "       s.updated_by_user_id, s.updated_at, u.email "
    "FROM alert_settings AS s "
    "LEFT JOIN users AS u ON u.id = s.recipient_user_id "
    "WHERE s.id = 1"
)


class AlertSettingsSnapshot(BaseModel):
    """「通知与告警」当前设置：接收人（可空）+ 失败率口径 + 最近修改。"""

    model_config = ConfigDict(extra="forbid")

    recipient_user_id: str | None
    recipient_display_name: str | None
    failure_rate_window_minutes: int
    failure_rate_threshold_percent: float
    failure_rate_min_sample: int
    updated_by_user_id: str | None
    updated_at: str | None
    notification_policies: list[NotificationPolicy] = Field(default_factory=list)
    failure_rules: list[FailureRule] = Field(default_factory=list)


class AlertSettingsUpdate(AdminWriteRequest):
    """全量更新告警设置：三个数值必填（范围与迁移 CHECK 一致）。

    ``recipient_user_id`` 空串 / 缺省 = 显式不指定接收人（「没人接收」是
    合法状态，不编造默认收件人）。
    """

    model_config = ConfigDict(extra="forbid")

    recipient_user_id: str | None = None
    failure_rate_window_minutes: int = Field(ge=1, le=10080)
    failure_rate_threshold_percent: float = Field(ge=0, le=100)
    failure_rate_min_sample: int = Field(ge=1)
    notification_policies: list[NotificationPolicy] | None = Field(
        default=None, max_length=len(get_args(AlertKey))
    )
    failure_rules: list[FailureRule] | None = Field(default=None, max_length=200)

    @model_validator(mode="after")
    def unique_rules(self) -> AlertSettingsUpdate:
        policies = self.notification_policies or []
        rules = self.failure_rules or []
        if len({p.key for p in policies}) != len(policies) or len(
            {(r.record_type, r.error_code) for r in rules}
        ) != len(rules):
            raise ValueError("告警类别或类型/错误码配置不可重复。")
        return self


def _iso_timestamp(value: object) -> str | None:
    """timestamptz 列 → ISO 文本；None 透传。"""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.astimezone(UTC).isoformat()
    return str(value)


def _load_alert_settings_snapshot(conn: BusinessConnection) -> AlertSettingsSnapshot:
    """设置页快照；行缺失 fail-closed——配置页不展示假状态（报告才兜底）。"""
    row = conn.execute(_SETTINGS_SELECT).fetchone()
    if row is None:
        raise _http(503, _UNAVAILABLE_CODE, _UNAVAILABLE_MESSAGE)
    policies, rules = load_alert_rules(conn)
    return AlertSettingsSnapshot(
        recipient_user_id=None if row[0] is None else str(row[0]),
        recipient_display_name=None if row[1] is None else str(row[1]),
        failure_rate_window_minutes=int(row[2]),
        failure_rate_threshold_percent=float(row[3]),
        failure_rate_min_sample=int(row[4]),
        updated_by_user_id=None if row[5] is None else str(row[5]),
        updated_at=_iso_timestamp(row[6]),
        notification_policies=policies,
        failure_rules=rules,
    )


@router.get("/settings/alerts", response_model=AlertSettingsSnapshot)
def read_alert_settings(response: Response, _actor: AdminReader) -> AlertSettingsSnapshot:
    """告警设置快照（P2-4「通知与告警」页设置区块）。"""
    response.headers["Cache-Control"] = "no-store"
    with pg_transaction() as raw:
        return _load_alert_settings_snapshot(BusinessConnection.postgres(raw))


_service = AdminService(_UNAVAILABLE_CODE, _UNAVAILABLE_MESSAGE)


@router.put("/settings/alerts", response_model=AlertSettingsSnapshot)
def update_alert_settings(
    body: AlertSettingsUpdate, request: Request, response: Response, actor: SettingsWriter
) -> dict[str, object]:
    """全量更新告警设置；接收人必须是启用中的管理员（admin / auditor）。"""

    def business(conn: psycopg.Connection, request_id: str) -> dict[str, object]:
        bridge = BusinessConnection.postgres(conn)
        recipient = (body.recipient_user_id or "").strip() or None
        if recipient is not None:
            target = conn.execute(
                "SELECT 1 FROM users WHERE id = %s AND role = ANY(%s) AND is_active = 1",
                (recipient, list(_RECIPIENT_ROLES)),
            ).fetchone()
            if target is None:
                raise _http(
                    400,
                    "ALERT_SETTINGS_VALIDATION_FAILED",
                    "接收人必须是启用中的管理员账号。",
                )
        for policy in body.notification_policies or []:
            if policy.recipient_user_id is not None:
                valid = conn.execute(
                    "SELECT 1 FROM users WHERE id=%s AND role=ANY(%s) AND is_active=1",
                    (policy.recipient_user_id, list(_RECIPIENT_ROLES)),
                ).fetchone()
                if valid is None:
                    raise _http(
                        400,
                        "ALERT_SETTINGS_VALIDATION_FAILED",
                        "通知路由接收人必须是启用中的管理员账号。",
                    )
        before = _load_alert_settings_snapshot(bridge)
        conn.execute(
            "UPDATE alert_settings SET recipient_user_id = %s, "
            " failure_rate_threshold_percent = %s, failure_rate_window_minutes = %s, "
            " failure_rate_min_sample = %s, updated_by_user_id = %s, "
            " updated_at = clock_timestamp() WHERE id = 1",
            (
                recipient,
                body.failure_rate_threshold_percent,
                body.failure_rate_window_minutes,
                body.failure_rate_min_sample,
                actor.user_id,
            ),
        )
        if body.notification_policies is not None:
            # 策略数组整体覆盖：库里更新的版本写入、本版本不认识的条目原样带回，
            # 否则这次保存会把它们删掉（评审 R2-07）。反方向的版本组合在这里补救不了：
            # 旧管理页不认识新服务端的类别、提交时整个漏掉，服务端分不清「漏掉」是
            # 页面太旧还是调用方有意重置成默认，不能一律合并——只能靠发布后刷新
            # 管理端，写进了部署要求（评审 R3-04）。
            stored_raw = conn.execute(
                "SELECT notification_policies_json FROM alert_settings WHERE id=1"
            ).fetchone()
            preserved = preserved_policy_entries(stored_raw[0]) if stored_raw else []
            conn.execute(
                "UPDATE alert_settings SET notification_policies_json=%s::jsonb WHERE id=1",
                (json.dumps([v.model_dump() for v in body.notification_policies] + preserved),),
            )
        if body.failure_rules is not None:
            conn.execute(
                "UPDATE alert_settings SET failure_rules_json=%s::jsonb WHERE id=1",
                (json.dumps([v.model_dump() for v in body.failure_rules]),),
            )
        after = _load_alert_settings_snapshot(bridge)
        write_admin_audit(
            conn,
            actor_user_id=actor.user_id,
            action="alerts.settings.update",
            entity_type="alert_settings",
            entity_id="1",
            metadata={
                "old": before.model_dump(),
                "new": after.model_dump(),
                "reason": body.reason.strip(),
                "request_id": request_id,
            },
            compact=True,
        )
        logger.info(
            "alert settings updated: window=%s threshold=%s min_sample=%s recipient=%s "
            "actor=%s request=%s",
            after.failure_rate_window_minutes,
            after.failure_rate_threshold_percent,
            after.failure_rate_min_sample,
            after.recipient_user_id,
            actor.user_id,
            request_id,
        )
        # 响应契约是 AlertSettingsSnapshot（extra=forbid）：payload 不带
        # request_id（它只走 X-Request-Id 头），审计里仍记请求 id。
        return after.model_dump()

    return _service.write(request, response, actor, body, business)


@router.get("/settings/alerts/recipient-candidates")
def list_alert_recipient_candidates(actor: AdminReader) -> dict[str, object]:
    """可作接收人的账号：启用中的 admin / auditor（读侧，普通管理员可见）。"""
    del actor
    with pg_transaction() as conn:
        rows = conn.execute(
            "SELECT id, username, display_name, role FROM users "
            "WHERE role = ANY(%s) AND is_active = 1 ORDER BY username, id",
            (list(_RECIPIENT_ROLES),),
        ).fetchall()
    return {
        "items": [
            {
                "user_id": str(row[0]),
                "username": str(row[1]),
                "display_name": str(row[2]),
                "role": str(row[3]),
            }
            for row in rows
        ]
    }


@router.get("/alerts/deliveries")
def read_alert_deliveries(response: Response, _actor: AdminReader) -> dict[str, object]:
    """通知元数据查询不发送邮件，也不返回邮箱/凭据。"""
    response.headers["Cache-Control"] = "no-store"
    from app.email_delivery import email_sender_from_settings

    with pg_transaction() as raw:
        rows = raw.execute(
            "SELECT d.alert_key,d.state,d.attempts,d.last_error,d.updated_at,"
            "d.sent_at,u.display_name,md5(d.event_key||':'||d.recipient_key) "
            "FROM alert_deliveries d LEFT JOIN users u ON u.id=d.recipient_ke"
            "y ORDER BY d.updated_at DESC LIMIT 100"
        ).fetchall()
        bridge = BusinessConnection.postgres(raw)
        policies, _rules = load_alert_rules(bridge)
        default = raw.execute("SELECT recipient_user_id FROM alert_settings WHERE id=1").fetchone()
        try:
            sender = email_sender_from_settings(bridge)
            channel_ready = sender is not None and bool(
                getattr(sender, "alert_digest_configured", True)
            )
        except Exception:  # noqa: BLE001 — 无效配置只展示待配置。
            channel_ready = False
        configuration = []
        # 类别清单以 AlertKey 为唯一来源：新增类别时这里与策略条数上限自动跟随，
        # 不再有「漏抄一类、值守看不到也暂停不了」的缺口。
        for key in get_args(AlertKey):
            policy = policy_for(key, policies)
            recipient = policy.recipient_user_id or (
                str(default[0]) if default and default[0] else None
            )
            target = (
                raw.execute(
                    "SELECT display_name,email FROM users WHERE id=%s AND role IN ('a"
                    "dmin','auditor') AND is_active=1",
                    (recipient,),
                ).fetchone()
                if recipient
                else None
            )
            configuration.append(
                {
                    "key": key,
                    "enabled": policy.enabled,
                    "channel_configured": channel_ready and policy.channel is not None,
                    "recipient_configured": bool(target and target[1]),
                    "recipient_display_name": target[0] if target else None,
                }
            )
    return {
        "configuration": configuration,
        "items": [
            {
                "id": row[7],
                "alert_key": row[0],
                "state": row[1],
                "attempts": row[2],
                "last_error": row[3],
                "updated_at": _iso_timestamp(row[4]),
                "sent_at": _iso_timestamp(row[5]),
                "recipient_display_name": row[6],
            }
            for row in rows
        ],
    }
