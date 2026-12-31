"""Business fee subjects. An absent retail tariff never authorizes a charge."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal, InvalidOperation
from typing import TYPE_CHECKING, Literal, cast

from pydantic import BaseModel, ConfigDict, Field

from app.db_portable import BusinessConnection

if TYPE_CHECKING:
    from app.customer_pricing import PricingConfig
    from app.discount_service import DiscountRecord

Unit = Literal["second", "image", "call"]
MAX_BILLABLE_UNITS = 2_147_483_647


class CreditOverflow(ValueError):
    """按冻结的价格计算出的积分超出账本范围。"""


@dataclass(frozen=True)
class Service:
    name: str
    unit: Unit
    provider: str
    module: str
    customer_charge_allowed: bool = True
    # Pure platform plumbing: the supplier bills nothing per call, so only zero cost passes.
    zero_cost_platform: bool = False


SERVICES: dict[str, Service] = {
    "video_768p": Service("视频生成 · 768P", "second", "metaso", "video"),
    # 16-30 秒长档：上游按基础费用 2 倍计费，客户售价与成本因此按档独立配置；
    # 档位开关即 tariff.enabled（默认停用，后台开启后才对客户可见）。
    "video_768p_long": Service("视频生成 · 768P · 16-30秒", "second", "metaso", "video"),
    "video_2k": Service("视频生成 · 2K", "second", "metaso", "video"),
    "analysis": Service("视频分析", "call", "apilio", "replica"),
    "first_frame": Service("首帧图片", "image", "apilio", "replacement"),
    "character": Service("人物形象及任务图片", "image", "apilio", "people"),
    "rewrite": Service("文案改写", "call", "deepseek", "copy"),
    "rewrite_gemini": Service("文案改写模型调用", "call", "apilio", "internal", False),
    "oral": Service("数字人口播", "second", "hifly", "oral"),
    "asr": Service("语音转写", "second", "dashscope", "copy"),
    "viral_data": Service("爆款视频数据请求", "call", "tikhub", "viral"),
    "viral_search": Service("爆款视频搜索", "call", "tikhub", "viral"),
    "viral_search_refresh": Service("爆款视频刷新", "call", "tikhub", "viral"),
    "viral_statistics": Service("爆款视频互动统计", "call", "tikhub", "viral"),
    # 详情查看是零售科目：读的是已归档内容，没有按次供应商成本，所以 provider
    # 记 platform（不会出现在供应商成本报表里），也不产生 billing_attempts。
    "viral_detail": Service("爆款视频详情", "call", "platform", "viral"),
    # 文案获取同样是零售科目：文案已在共享缓存里，复用别人的转写结果没有按次
    # 供应商成本，只有生产那一次付过转写费，所以 provider 记 platform。
    "viral_copy": Service("爆款视频文案", "call", "platform", "viral"),
    # 售价由管理员在「价格与套餐 → 逐项成本与售价」填写；默认 8 积分的种子见
    # 定价页初始值，代码里不写死价格。
    "account_diagnosis": Service("账号诊断", "call", "tikhub", "account"),
    "link_resolution": Service("链接解析", "call", "douyidou", "workbench"),
    "prompt_optimize": Service("提示词 AI 优化", "call", "apilio", "workbench"),
    "avatar_clone": Service("口播分身创建", "call", "hifly", "people"),
    "voice_clone": Service("声音克隆", "call", "hifly", "people"),
    "quality_inspection": Service("图片及视频质量检查", "call", "apilio", "internal", False),
    "analysis_repair": Service("分析结果修复", "call", "apilio", "internal", False),
    "analysis_repair_deepseek": Service(
        "分析结果修复 · DeepSeek", "call", "deepseek", "internal", False
    ),
    "cos": Service("云存储", "call", "cos", "infrastructure", False, True),
    "zpay": Service("支付通道", "call", "zpay", "infrastructure", False, True),
}

VIDEO_SERVICES = ("video_768p", "video_768p_long", "video_2k")

# Existing cost hooks refer to these provider subjects; they share the same tariff.
COST_SUBJECTS = {
    "video_generation_768p": "video_768p",
    "video_generation_768p_long": "video_768p_long",
    "video_generation_2k": "video_2k",
    "video_analysis_768p": "analysis",
    "video_analysis_2k": "analysis",
    "first_frame_image": "first_frame",
    "character_sheet_image": "character",
}

# 客户可配置的消耗侧折扣接口目录（管理员在套餐里勾选；空范围 = 全部接口）。
INTERFACE_KEYS: tuple[str, ...] = (
    "video_generation",
    "video_analysis",
    "first_frame",
    "character",
    "script_rewrite",
    "oral",
    "asr",
    "viral_extract",
    "account_diagnosis",
    "link_resolution",
    "prompt_optimize",
)

# 平台内部科目（客户不可充值消费）统一归入内部接口，不出现在套餐勾选目录。
PLATFORM_INTERFACE_KEY = "platform_internal"

# 计费科目 → 折扣接口键（覆盖 SERVICES 全集；可计费科目的键必须在 INTERFACE_KEYS 中）。
SERVICE_INTERFACE: dict[str, str] = {
    "video_768p": "video_generation",
    "video_768p_long": "video_generation",
    "video_2k": "video_generation",
    "analysis": "video_analysis",
    "first_frame": "first_frame",
    "character": "character",
    "rewrite": "script_rewrite",
    "oral": "oral",
    "asr": "asr",
    "viral_data": "viral_extract",
    "viral_search": "viral_extract",
    "viral_search_refresh": "viral_extract",  # Refresh uses same discount interface
    "viral_statistics": "viral_extract",
    "viral_detail": "viral_extract",
    "viral_copy": "viral_extract",
    "account_diagnosis": "account_diagnosis",
    "link_resolution": "link_resolution",
    "prompt_optimize": "prompt_optimize",
    "avatar_clone": "oral",
    "voice_clone": "oral",
    "quality_inspection": PLATFORM_INTERFACE_KEY,
    "analysis_repair": PLATFORM_INTERFACE_KEY,
    "analysis_repair_deepseek": PLATFORM_INTERFACE_KEY,
    "rewrite_gemini": PLATFORM_INTERFACE_KEY,
    "cos": PLATFORM_INTERFACE_KEY,
    "zpay": PLATFORM_INTERFACE_KEY,
}


def interface_for_service(service: str) -> str:
    """计费科目对应的折扣接口键；未知科目显式拒绝（沿用 read_tariff 口径）."""
    if service not in SERVICES:
        raise ValueError("未知计费科目")
    return SERVICE_INTERFACE[service]


def generation_service_for(resolution: str, seconds: int) -> str:
    """视频生成计费科目：报价、预留与结算必须同用本函数选档.

    16-30 秒是独立计费档（上游长视频按基础费用 2 倍计费，客户售价单独配置）；
    2K 不存在超 15 秒的合法请求（契约层已拒绝），这里只按分辨率归档。
    """
    if str(resolution).upper() == "2K":
        return "video_2k"
    return "video_768p_long" if seconds > 15 else "video_768p"


class Tariff(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    unit_credits: Decimal | None = Field(default=None, ge=0, le=1_000_000, decimal_places=6)
    unit_cost_fen: Decimal | None = Field(default=None, ge=0, le=100_000_000, decimal_places=6)
    unit_rounding: Literal["ceil", "exact"] = "ceil"
    version: int = Field(default=0, ge=0)


def amount(value: Decimal | str | int | float) -> Decimal:
    try:
        result = Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError("计费用量格式不正确") from exc
    if not result.is_finite() or result < 0 or result > MAX_BILLABLE_UNITS:
        raise ValueError("计费用量必须是有限非负数且不超出允许范围")
    return result.quantize(Decimal("0.000001"))


def calculate_credits(
    tariff: Tariff | None,
    units: Decimal | str | int | float,
    *,
    discount_basis_points: int = 10_000,
    rounding: str = "ceil",
) -> int:
    usage = amount(units)
    if tariff is None or not tariff.enabled or not tariff.unit_credits or not usage:
        return 0
    if not 1 <= discount_basis_points <= 10_000:
        raise ValueError("折扣超出允许范围")
    if tariff.unit_rounding == "ceil":
        usage = usage.to_integral_value(rounding=ROUND_CEILING)
    value = usage * tariff.unit_credits * Decimal(discount_basis_points) / 10_000
    credits = max(
        1,
        int(
            value.to_integral_value(rounding=ROUND_FLOOR if rounding == "floor" else ROUND_CEILING)
        ),
    )
    if credits > 2_147_483_647:
        raise CreditOverflow("积分金额超出允许范围")
    return credits


def merge_customer_discount(platform_basis_points: int, rate: Decimal | None) -> int:
    """平台口径与客户折扣「取更优」：折算 basis points 后取较小者（bp 越小折扣越强）.

    客户折扣是售价侧概念（R-A），只作用于 ``discount_basis_points``；平台侧已有更
    强折扣时不会被客户的弱折扣顶掉。
    """
    if rate is None:
        return platform_basis_points
    from app.discount_service import validate_discount_rate

    checked = validate_discount_rate(rate)
    customer_basis_points = int((checked * 10_000).to_integral_value(rounding=ROUND_FLOOR))
    return max(1, min(platform_basis_points, customer_basis_points))


# 旧爆款价目仍用于追溯历史账单，当前价格页只允许查看。
_READ_ONLY_COST_SERVICES = frozenset({"viral_search", "viral_detail", "viral_copy"})


def unconfigured_cost_services(conn: BusinessConnection) -> list[str]:
    """提示对客服务及近期实用的内部服务缺少成本单价，忽略明确免计费的通道。"""
    configured = {
        str(row[0])
        for row in conn.execute(
            "SELECT service FROM billing_tariffs WHERE unit_cost_fen IS NOT NULL"
        ).fetchall()
    }
    recently_used = {
        str(row[0])
        for row in conn.execute(
            "SELECT DISTINCT service FROM billing_attempts "
            "WHERE created_at >= now() - interval '24 hours' AND usage > 0"
        ).fetchall()
    }
    return sorted(
        key
        for key, item in SERVICES.items()
        if key not in configured
        and key not in _READ_ONLY_COST_SERVICES
        and (item.customer_charge_allowed or (key in recently_used and not item.zero_cost_platform))
    )


def read_tariff(conn: BusinessConnection, service: str) -> Tariff | None:
    return read_tariffs(conn, [service]).get(service)


def read_tariffs(conn: BusinessConnection, services: list[str]) -> dict[str, Tariff]:
    if any(service not in SERVICES for service in services):
        raise ValueError("未知计费科目")
    rows = conn.execute(
        "SELECT service, enabled, unit_credits, unit_cost_fen, unit_rounding, version "
        "FROM billing_tariffs WHERE service = ANY(%s) ORDER BY service FOR SHARE",
        (services,),
    ).fetchall()
    return {
        row["service"]: Tariff(**{key: row[key] for key in Tariff.model_fields}) for row in rows
    }


def retail_snapshot(
    conn: BusinessConnection,
    service: str,
    units: Decimal | str | int | float,
    *,
    user_id: str | None = None,
    at_time: datetime | None = None,
) -> dict[str, object]:
    """零售计价快照；``user_id`` 给出时合并该用户的消耗侧折扣（取更优）.

    折扣在快照里冻结为 ``discount_basis_points`` + ``discount_rate``（生效率）
    + ``discount_source``（客户权益来源 token；平台口径更强时为 None）；
    结算侧只读快照重算，事后改折扣配置不重算历史（R-D）。
    """
    return read_retail_price(conn, service, user_id=user_id, at_time=at_time).snapshot(units)


def read_retail_price(
    conn: BusinessConnection,
    service: str,
    *,
    user_id: str | None = None,
    at_time: datetime | None = None,
) -> RetailPrice:
    from app.customer_pricing import read_pricing
    from app.discount_service import get_best_discount

    _, config = read_pricing(conn)
    tariff = read_tariff(conn, service)
    record = None
    if user_id is not None and SERVICES[service].customer_charge_allowed and conn.is_postgres:
        # SES-01：valid_from 由 DB 侧 clock_timestamp() 写入，生效判断必须同源
        # 取 DB 时钟；用应用墙钟会在进程时钟落后时漏掉刚授予的套餐权益，
        # 让客户按原价被预扣（上线评审 H-1）。SELECT 无 FROM 恒返回一行，
        # None 分支仅为类型收窄（不可达）。
        if at_time is None:
            now_row = conn.raw.execute("SELECT clock_timestamp()").fetchone()
            at_time = now_row[0] if now_row is not None else datetime.now(UTC)
        record = get_best_discount(
            conn.raw,
            user_id=user_id,
            interface_key=interface_for_service(service),
            at_time=at_time,
        )
    return RetailPrice(service, config, tariff, record)


@dataclass(frozen=True)
class RetailPrice:
    """同一事务内的计价依据，目录、单价与总价共用快照算法。"""

    service: str
    config: PricingConfig | None
    tariff: Tariff | None
    record: DiscountRecord | None = None

    def snapshot(self, units: Decimal | str | int | float) -> dict[str, object]:
        service, config, tariff, record = self.service, self.config, self.tariff, self.record
        platform_basis_points = config.discount_basis_points if config else 10000
        rounding = config.consumption_rounding if config else "ceil"
        permitted = SERVICES[service].customer_charge_allowed
        record_rate = record.discount_rate if record is not None else None
        discount = merge_customer_discount(platform_basis_points, record_rate)
        # 生效折扣归因：平台口径严格更强时不得虚报客户权益来源；``discount_rate``
        # 冻结生效值（= bp/10000），账目与展示须与实收一致。客户权益与平台同强
        # （record 折算 bp == 合并值）时仍归客户：权益真实生效。无任何折扣 → None。
        if (
            record is not None
            and int((record.discount_rate * 10_000).to_integral_value(rounding=ROUND_FLOOR))
            <= discount
        ):
            discount_rate = record_rate
            discount_source = "recharge_package" if record.source_recharge_order_id else "manual"
        else:
            discount_rate = (
                (Decimal(discount) / Decimal(10_000)).quantize(Decimal("0.0001"))
                if discount < 10_000
                else None
            )
            discount_source = None
        credits = calculate_credits(
            tariff if permitted else None, units, discount_basis_points=discount, rounding=rounding
        )
        return {
            "service": service,
            "version": tariff.version if tariff else 0,
            "unit": SERVICES[service].unit,
            "units": str(amount(units)),
            "enabled": bool(permitted and tariff and tariff.enabled and tariff.unit_credits),
            "unit_credits": str(tariff.unit_credits or 0) if tariff else "0",
            "unit_rounding": tariff.unit_rounding if tariff else "ceil",
            "credits": credits,
            "discount_basis_points": discount,
            "discount_rate": str(discount_rate) if discount_rate is not None else None,
            "discount_source": discount_source,
            "consumption_rounding": rounding,
            "points_per_yuan": config.points_per_yuan if config else None,
            "free_reason": None
            if credits
            else (
                "platform_service"
                if not permitted
                else "unconfigured"
                if tariff is None
                else "disabled"
                if not tariff.enabled
                else "zero_price"
            ),
        }


def credits_from_snapshot(snapshot: dict[str, object], units: Decimal | str | int | float) -> int:
    return calculate_credits(
        Tariff(
            enabled=bool(snapshot["enabled"]),
            unit_credits=Decimal(str(snapshot["unit_credits"])),
            unit_rounding=cast(Literal["ceil", "exact"], str(snapshot["unit_rounding"])),
        ),
        units,
        discount_basis_points=int(str(snapshot["discount_basis_points"])),
        rounding=str(snapshot["consumption_rounding"]),
    )


def snapshot_discount_rate(snapshot: dict[str, object]) -> Decimal | None:
    """快照里冻结的折扣率（账目落库侧解析）；缺失/非法一律 None."""
    raw = snapshot.get("discount_rate")
    if raw is None:
        return None
    try:
        rate = Decimal(str(raw))
    except InvalidOperation:
        return None
    if not rate.is_finite() or rate <= 0 or rate > 1:
        return None
    return rate.quantize(Decimal("0.0001"))


def oral_budget_units(
    conn: BusinessConnection, *, script_text: str | None, audio_asset_id: str | None
) -> Decimal:
    if not audio_asset_id:
        return Decimal(max(1, (len(script_text or "") + 1) // 2))
    import json

    asset = conn.execute(
        "SELECT metadata_json FROM assets WHERE id=%s", (audio_asset_id,)
    ).fetchone()
    metadata = json.loads(str(asset[0] or "{}")) if asset else {}
    return amount(
        metadata.get("audio_duration_seconds")
        or metadata.get("duration_seconds")
        or metadata.get("duration_sec")
        or 0
    )
