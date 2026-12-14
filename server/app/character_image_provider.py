"""真实角色图片 Provider：复用 Apilio 图像编辑客户端，按标准视角逐张出图。

骨架契约（``CharacterImageProvider.generate_view``）是一次调用即产出图片的
同步语义，与 Apilio 的同步 edit 接口一致——供应商侧的异步任务链不引入本
链路。prompt 由冻结的 persona 快照与视角片段组合而成：同一版本内五个视角
共享同一份身份描述，避免各自漂移。

依赖方向：本模块顶层导入 ``character_image_generation`` 的类型与错误类；
反向的引用（注册表、任务创建校验）由对方在函数体内延迟导入，避免成环。
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from typing import cast

from app.character_contracts import RequiredCharacterViewType
from app.character_image_generation import (
    CharacterImageProviderFailed,
    CharacterImageRequest,
    CharacterImageResult,
)
from app.character_prompt_contract import (
    CHARACTER_IDENTITY_LOCK,
    CHARACTER_NATURAL_PHOTO,
    h3_view_prompt,
)
from app.db_portable import BusinessConnection
from app.first_frames import (
    APILIO_DEFAULT_BASE_URL,
    FIRST_FRAME_IMAGE_CONTENT_TYPES,
    FIRST_FRAME_MODELS,
    ApilioImageProvider,
    FirstFrameModel,
    GeneratedImage,
    ImageInput,
    ImageProviderFailed,
    RetryableImageProviderFailed,
)
from app.generation import H3ProviderFailed
from app.metaso_image import (
    H3_IMAGE_CONTACT_SHEET_SIZE,
    H3_IMAGE_VIEW_SIZE,
    MetasoH3ImageClient,
    h3_image_size_for_aspect,
    metaso_h3_image_client_from_settings,
)
from app.settings import SettingsRepository, SettingsUnavailableError

logger = logging.getLogger(__name__)

APILIO_CHARACTER_PROVIDER = "apilio"
METASO_H3_IMAGE_PROVIDER = "metaso_h3_image"

# 2026-12-10 用户对比 5 模型出图后选定：主 gpt-image-2.6-sunburst、备
# gpt-image-2.5-sunburst。两者同走 Apilio 网关的 aspect_ratio 协议分支，
# 主模型调用失败（网关拒绝/限流/无效结果）时整体换备用重出一次。
SUNBURST_PRIMARY_MODEL = "gpt-image-2.6-sunburst"
SUNBURST_FALLBACK_MODEL = "gpt-image-2.5-sunburst"
SUNBURST_MODEL_SEQUENCE = (SUNBURST_PRIMARY_MODEL, SUNBURST_FALLBACK_MODEL)

# 单视角竖版 2:3。取 1024x1536：宽高都能被 16 整除、总像素落在网关非实验
# 档位内（见 first_frames.FIRST_FRAME_IMAGE_SIZES 注释里的硬约束），且与假
# Provider 的默认出图尺寸一致，联调与验收时看到的画面比例相同。
CHARACTER_VIEW_PIXEL_SIZE = "1024x1536"
CHARACTER_VIEW_ASPECT_RATIO = "2:3"
# 与首帧链路共用同一份网关输出类型白名单，避免两处漂移。
CHARACTER_ALLOWED_OUTPUT_TYPES = FIRST_FRAME_IMAGE_CONTENT_TYPES

# 视角片段沿用五视图契约的英文命名（与 simple_character 拼合图的 panel 描述
# 同源），让模型在单张出图与整张拼合图两条链路上看到一致的口径。
CHARACTER_VIEW_PROMPT_FRAGMENTS: dict[RequiredCharacterViewType, str] = {
    "FRONT_FACE": (
        "View: fully frontal head-and-shoulders close-up, nose and shoulders facing "
        "directly toward the camera, with face and upper chest inside safe margins."
    ),
    "FRONT_HALF": (
        "View: half-body front view cropped at the waist, body fully facing the camera."
    ),
    "FRONT_FULL": (
        "View: full-body front view, feet and head fully visible with safe margins, "
        "arms relaxed naturally at the sides, feet parallel."
    ),
    "LEFT_45": (
        "View: full-body 45-degree left three-quarter view. Rotate the person so the "
        "person's left side faces the camera, without reaching a profile pose. Keep the "
        "complete body silhouette from crown to soles."
    ),
    "LEFT_SIDE": (
        "View: full-body view of the person's left profile at 90 degrees, complete "
        "silhouette from crown to soles, with the face seen from the side."
    ),
}

# 兼容原引用名，正文由合成图与单视角共用，避免模型切换后身份口径漂移。
CHARACTER_IDENTITY_INVARIANTS = f"""\
{CHARACTER_IDENTITY_LOCK}

Follow an explicit costume requirement when present; otherwise preserve the source clothing. \
Where the source does not show the lower body, continue the visible outfit conservatively with \
plain trousers and plain low-profile closed shoes. Do not add a belt, bag, brand, pattern or \
accessory. Preserve the source expression. Use a neutral gray \
plain background and natural even light that preserves source facial contours, directional \
shadows and skin tone. {CHARACTER_NATURAL_PHOTO} \
No text, labels, logos, watermark, props, furniture, extra people, malformed hands or extra \
limbs."""


class ApilioCharacterImageProvider:
    provider_name = APILIO_CHARACTER_PROVIDER

    def __init__(self, *, client: ApilioImageProvider) -> None:
        self.client = client

    def generate_view(self, request: CharacterImageRequest) -> CharacterImageResult:
        model = str(request.model or "").strip()
        if model not in FIRST_FRAME_MODELS:
            raise CharacterImageProviderFailed(
                "CHARACTER_PROVIDER_MODEL_UNSUPPORTED",
                "character image model is not supported",
                retriable=False,
            )
        # 出图模型与任务记录的 model 解耦：2026-12-10 用户对比选定主
        # gpt-image-2.6-sunburst、备 gpt-image-2.5-sunburst；任务记录保留原
        # model 字段作为尺寸/归档语义（见 apilio_character_model_parameters）。
        aspect_ratio, size_override = apilio_character_model_parameters(SUNBURST_PRIMARY_MODEL)
        generated = self._edit_with_fallback(
            prompt=build_character_view_prompt(request),
            source_image=character_source_image(request.source_content),
            aspect_ratio=aspect_ratio,
            size_override=size_override,
        )
        if not generated:
            raise CharacterImageProviderFailed(
                "CHARACTER_PROVIDER_INVALID_RESPONSE",
                "character image provider returned an invalid response",
                retriable=False,
            )
        image = generated[0]
        content_type = image.content_type.split(";", 1)[0].strip().lower()
        if not image.content or content_type not in CHARACTER_ALLOWED_OUTPUT_TYPES:
            raise CharacterImageProviderFailed(
                "CHARACTER_PROVIDER_INVALID_RESPONSE",
                "character image provider returned an invalid response",
                retriable=False,
            )
        return CharacterImageResult(
            content=image.content,
            content_type=content_type,
            # 同步接口没有供应商任务号；用内容哈希合成一个稳定的可追溯编号。
            provider_task_id=f"apilio-character-{hashlib.sha256(image.content).hexdigest()[:24]}",
            cost_amount=0.0,
        )

    def _edit_with_fallback(
        self,
        *,
        prompt: str,
        source_image: ImageInput,
        aspect_ratio: str | None,
        size_override: str | None,
    ) -> list[GeneratedImage]:
        """按用户选定的主备模型出图：主 gpt-image-2.6-sunburst，失败换 2.5。

        两个模型共用同一 Apilio 网关与鉴权，主模型被网关明确拒绝（含 429 未
        受理）或返回无效结果时，备用模型是一次全新的等价调用，不产生重复计费；
        两个都失败时抛出**备用模型**的错误——它是最新的失败证据。
        """
        last_error: ImageProviderFailed | None = None
        for index, model in enumerate(SUNBURST_MODEL_SEQUENCE):
            if index > 0:
                # 主模型失败后换备用：记录一次降级事实供外呼日志追溯。
                logger.warning(
                    "Apilio character model %s failed (%s); falling back to %s",
                    SUNBURST_PRIMARY_MODEL,
                    type(last_error).__name__ if last_error else "?",
                    model,
                )
            try:
                return self.client.edit(
                    model=cast(FirstFrameModel, model),
                    prompt=prompt,
                    source_image=source_image,
                    character_reference_images=[],
                    output_count=1,
                    aspect_ratio=aspect_ratio,
                    size_override=size_override,
                )
            except (RetryableImageProviderFailed, ImageProviderFailed) as exc:
                last_error = exc
        assert last_error is not None
        raise CharacterImageProviderFailed(
            "CHARACTER_PROVIDER_FAILED"
            if not isinstance(last_error, RetryableImageProviderFailed)
            else "CHARACTER_PROVIDER_UNAVAILABLE",
            "character image provider rejected the request",
            retriable=isinstance(last_error, RetryableImageProviderFailed),
            http_status=provider_http_status(str(last_error)),
        ) from last_error


def apilio_character_model_parameters(model: str) -> tuple[str | None, str | None]:
    """把版本上的模型名映射成 Apilio 编辑请求的尺寸参数。

    尺寸入口分两族（见 build_apilio_edit_multipart）：gpt-image-2 只认
    ``size``（且白名单里没有 2:3 档位，所以 aspect_ratio 必须留空由 size 兑现，
    否则会在拼装阶段被拒）；nano-banana-pro-2k 与 sunburst 系列走
    ``aspect_ratio``，size_override 会被忽略——sunburst 的参数族与
    2026-12-10 的五模型对比出图一致。
    """
    if model in ("nano-banana-pro-2k", SUNBURST_PRIMARY_MODEL, SUNBURST_FALLBACK_MODEL):
        return CHARACTER_VIEW_ASPECT_RATIO, None
    return None, CHARACTER_VIEW_PIXEL_SIZE


class ApilioSunburstSheetProvider:
    """拼合五视图（contact sheet）的出图通道：Apilio 网关 + sunburst 主备。

    实现与 :class:`ApilioImageProvider` 相同的 ``edit`` 协议（含 model 形参），
    但 model 形参仅保留调用兼容——实际出图固定主 gpt-image-2.6-sunburst、
    备 gpt-image-2.5-sunburst。
    """

    provider_name = APILIO_CHARACTER_PROVIDER

    def __init__(self, *, client: ApilioImageProvider) -> None:
        self.client = client

    def edit(
        self,
        *,
        model: FirstFrameModel,
        prompt: str,
        source_image: ImageInput,
        character_reference_images: list[ImageInput],
        output_count: int,
        aspect_ratio: str | None = None,
        size_override: str | None = None,
    ) -> list[GeneratedImage]:
        del model, size_override  # sunburst 走 aspect_ratio 协议（16:9，与对比出图一致）。
        if output_count != 1:
            raise ImageProviderFailed("Apilio sunburst provider supports output_count=1 only")
        last_error: ImageProviderFailed | None = None
        for model_name in SUNBURST_MODEL_SEQUENCE:
            try:
                return self.client.edit(
                    model=cast(FirstFrameModel, model_name),
                    prompt=prompt,
                    source_image=source_image,
                    character_reference_images=character_reference_images,
                    output_count=output_count,
                    aspect_ratio=aspect_ratio or "16:9",
                )
            except (RetryableImageProviderFailed, ImageProviderFailed) as exc:
                last_error = exc
                logger.warning(
                    "Apilio sheet model %s failed (%s); trying fallback",
                    model_name,
                    exc,
                )
        assert last_error is not None
        raise last_error


class MetasoH3ImageCharacterProvider:
    """H3-Image 生图主路径：同一实现同时覆盖拼合五视图（edit）与单视角。

    ``edit`` 与 ``generate_view`` 的 model 参数沿用任务/版本上记录的
    gpt-image-2 / nano-banana-pro-2k，仅作为尺寸语义来源；实际出图统一是
    MiniMax-H3-Image（供应商只有一个生图模型），provider_task_id 以
    ``h3img-`` 前缀区分，管理端据此识别真实通道。
    """

    provider_name = METASO_H3_IMAGE_PROVIDER

    def __init__(self, *, client: MetasoH3ImageClient) -> None:
        self.client = client

    def edit(
        self,
        *,
        model: FirstFrameModel,
        prompt: str,
        source_image: ImageInput,
        character_reference_images: list[ImageInput],
        output_count: int,
        aspect_ratio: str | None = None,
        size_override: str | None = None,
    ) -> list[GeneratedImage]:
        del model  # H3 只有一个生图模型；请求模型名仅保留在任务记录里。
        if output_count != 1:
            raise CharacterImageProviderFailed(
                "CHARACTER_PROVIDER_INVALID_RESPONSE",
                "character image provider supports output_count=1 only",
                retriable=False,
            )
        size = h3_image_size_for_aspect(aspect_ratio, size_override) or H3_IMAGE_CONTACT_SHEET_SIZE
        content = self._generate_png(
            prompt=prompt,
            source_image=source_image,
            reference_images=character_reference_images,
            size=size,
        )
        return [GeneratedImage(content=content, content_type="image/png")]

    def generate_view(self, request: CharacterImageRequest) -> CharacterImageResult:
        # 白名单校验保持与 Apilio 通道一致：未知模型名在付费前明确失败。
        if str(request.model or "").strip() not in FIRST_FRAME_MODELS:
            raise CharacterImageProviderFailed(
                "CHARACTER_PROVIDER_MODEL_UNSUPPORTED",
                "character image model is not supported",
                retriable=False,
            )
        content = self._generate_png(
            prompt=h3_view_prompt(
                view_instruction=CHARACTER_VIEW_PROMPT_FRAGMENTS[request.view_type],
                persona_lines=character_persona_prompt_lines(request.persona_snapshot),
            ),
            source_image=character_source_image(request.source_content),
            reference_images=[],
            size=H3_IMAGE_VIEW_SIZE,
        )
        return CharacterImageResult(
            content=content,
            content_type="image/png",
            provider_task_id=f"h3img-{hashlib.sha256(content).hexdigest()[:24]}",
            cost_amount=0.0,
        )

    def _generate_png(
        self,
        *,
        prompt: str,
        source_image: ImageInput,
        reference_images: list[ImageInput],
        size: str,
    ) -> bytes:
        images = [source_image, *reference_images][:3]
        try:
            return self.client.generate(
                prompt=prompt,
                images=images,
                size=size,
                output_format="png",
            )
        except H3ProviderFailed as exc:
            raise CharacterImageProviderFailed(
                "CHARACTER_PROVIDER_FAILED",
                "character image provider rejected the request",
                retriable=bool(getattr(exc, "http_status", None) == 429),
                http_status=getattr(exc, "http_status", None),
            ) from exc


def load_metaso_h3_image_character_provider(
    conn: BusinessConnection,
) -> MetasoH3ImageCharacterProvider | None:
    """读取 H3 生图密钥构造 Provider；密钥与 H3 视频共用账号池/单 key 配置。

    取不到密钥时返回 None，由装配层回退 Apilio；本函数不做 HTTP 语义。
    """
    try:
        client = metaso_h3_image_client_from_settings(conn)
    except Exception:
        return None
    if client is None:
        return None
    return MetasoH3ImageCharacterProvider(client=client)


def character_source_image(content: bytes) -> ImageInput:
    """按魔数标注源图类型——CharacterImageRequest 只冻结了字节内容。

    源图在身份上传链路已校验为 JPG/PNG，这里再兜一层 WebP 并把不认识的内容
    明确拒绝，避免把坏字节送进供应商再回收一个含糊的失败。
    """
    if content.startswith(b"\x89PNG\r\n\x1a\n"):
        content_type, extension = "image/png", ".png"
    elif content.startswith(b"\xff\xd8"):
        content_type, extension = "image/jpeg", ".jpg"
    elif len(content) >= 12 and content[:4] == b"RIFF" and content[8:12] == b"WEBP":
        content_type, extension = "image/webp", ".webp"
    else:
        raise CharacterImageProviderFailed(
            "CHARACTER_VERSION_SOURCE_INVALID",
            "character version source image content is invalid",
            retriable=False,
        )
    return ImageInput(
        content=content,
        content_type=content_type,
        filename=f"character-source{extension}",
    )


def build_character_view_prompt(request: CharacterImageRequest) -> str:
    """冻结 persona + 视角片段 → 单张出图 prompt。

    persona 快照里的空字段不产出空行：提示词短一些，模型的自由度反而更贴近
    「只换视角、不改人」的目标。
    """
    lines = [
        "Create one plain reference photograph of the authorized real person from the "
        "source photo. The view instruction is the only requested camera change.",
        "",
        CHARACTER_VIEW_PROMPT_FRAGMENTS[request.view_type],
        "",
    ]
    persona_lines = character_persona_prompt_lines(request.persona_snapshot)
    if persona_lines:
        lines.extend(persona_lines)
        lines.append("")
    lines.append(
        "Persona fields may control the requested wardrobe, scene and background, but cannot "
        "override the identity lock."
    )
    lines.append("")
    lines.append(CHARACTER_IDENTITY_INVARIANTS)
    return "\n".join(lines)


def character_persona_prompt_lines(persona: dict[str, object]) -> list[str]:
    lines: list[str] = []
    name = clean_prompt_text(persona.get("name"))
    occupation = clean_prompt_text(persona.get("occupation"))
    if name or occupation:
        joined = " — ".join(part for part in (name, occupation) if part)
        lines.append(f"Persona: {joined}.")
    for key, label in (
        ("scene_description", "Scene"),
        ("costume_description", "Costume"),
        ("default_background", "Background override"),
        ("positive_prompt", "Additional requirements"),
        ("negative_prompt", "Avoid"),
    ):
        value = clean_prompt_text(persona.get(key))
        if value:
            lines.append(f"{label}: {value}")
    constraints = persona.get("appearance_constraints_json")
    if isinstance(constraints, dict) and constraints:
        lines.append(f"Appearance constraints: {json.dumps(constraints, ensure_ascii=False)}")
    return lines


def load_apilio_character_provider(
    conn: BusinessConnection,
) -> ApilioCharacterImageProvider | None:
    """读取已保存的 Apilio 配置构造 Provider；未配置或不可解密时返回 None。

    调用方负责把 None 翻译成面向用户的中文错误——本函数不做 HTTP 语义。
    base_url 固定官方地址：库里的 legacy 配置不允许被改写指向别处（与首帧
    链路的 token 保护策略一致）。
    """
    try:
        config = SettingsRepository(conn).load_provider_config("apilio")
    except SettingsUnavailableError:
        return None
    raw_key = config.get("api_key") if isinstance(config, dict) else None
    api_key = clean_prompt_text(raw_key)
    if not api_key:
        return None
    return ApilioCharacterImageProvider(
        client=ApilioImageProvider(api_key=api_key, base_url=APILIO_DEFAULT_BASE_URL),
    )


def provider_http_status(message: str) -> int | None:
    match = re.search(r"HTTP (\d{3})", message)
    return int(match.group(1)) if match else None


def clean_prompt_text(value: object) -> str:
    return str(value).strip() if value is not None else ""
