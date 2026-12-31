"""五视角合同收窄后的存量兼容契约：旧七资产人物照常可用，RIGHT_* 不再派生。"""

from __future__ import annotations

import hashlib
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException

from app.character_identity import REQUIRED_CHARACTER_VIEW_TYPES, encode_json
from app.character_prompt_contract import CHARACTER_CONTACT_SHEET_LAYOUT, CHARACTER_IDENTITY_LOCK
from app.character_reference_matching import (
    SourceFrameFeatures as _Features,
)
from app.character_reference_matching import (
    recommended_body_view,
    validated_publication,
)
from app.simple_character import SIMPLE_CONTACT_SHEET_PROMPT, scene_contact_sheet_prompt
from app.simple_character_routes import read_simple_library


class _FakeRow(dict):
    def __getitem__(self, key):  # noqa: D105 - dict access
        return dict.__getitem__(self, key)


def _publication_snapshot(views: list[str]) -> tuple[dict, str]:
    snapshot = {
        "schema_version": "character-publication.v1",
        "character_version_id": "cv-1",
        "required_view_types": views,
        "assets_by_view": {view: {"asset_id": f"asset-{view.lower()}"} for view in views},
    }
    return snapshot, hashlib.sha256(encode_json(snapshot).encode()).hexdigest()


def _version_row(views: list[str]) -> _FakeRow:
    snapshot, publication_hash = _publication_snapshot(views)
    return _FakeRow(
        id="cv-1",
        publication_snapshot_json=encode_json(snapshot),
        publication_hash=publication_hash,
    )


def test_required_view_types_are_exactly_the_five_real_views() -> None:
    assert REQUIRED_CHARACTER_VIEW_TYPES == (
        "FRONT_FACE",
        "FRONT_HALF",
        "FRONT_FULL",
        "LEFT_45",
        "LEFT_SIDE",
    )


def test_five_view_prompts_define_natural_unretouched_photography() -> None:
    scene_prompt = scene_contact_sheet_prompt(
        scene_description="乡村工地",
        costume_description="蓝色施工马甲",
    )

    for prompt in (SIMPLE_CONTACT_SHEET_PROMPT, scene_prompt):
        # 提示词按行宽折行，断言只关心措辞本身，不应被折行位置左右。
        flat = " ".join(prompt.split())
        # 材质要点在提示词里是列表项、句首大写，这一类措辞用大小写不敏感比对。
        lowered = flat.lower()

        assert "visible pores" in flat or "fine pores" in flat, "Must describe skin texture"
        assert "vellus hairs" in flat or "peach fuzz" in flat or "individual strands" in flat, (
            "Must describe hair detail"
        )
        assert "fabric weave" in lowered or "fabric texture" in lowered, (
            "Must describe clothing texture"
        )

        assert "plastic skin" in flat or "smooth plastic skin" in flat, (
            "Must reject plastic appearance"
        )
        assert "beauty filter" in flat or "beauty-filter" in flat, (
            "Must reject beauty filter effects"
        )
        assert "natural" in lowered
        assert "unedited" in lowered or "unretouched" in lowered
        for beautifying_anchor in ("Canon", "85mm", "Elinchrom", "commercial", "editorial"):
            assert beautifying_anchor.lower() not in lowered


def test_contact_sheet_prompts_share_one_layout_contract() -> None:
    scene_prompt = scene_contact_sheet_prompt(
        scene_description="乡村工地",
        costume_description="蓝色施工马甲",
    )
    assert SIMPLE_CONTACT_SHEET_PROMPT.count(CHARACTER_CONTACT_SHEET_LAYOUT) == 1
    assert scene_prompt.count(CHARACTER_CONTACT_SHEET_LAYOUT) == 1


def test_five_view_prompts_share_model_neutral_identity_lock() -> None:
    scene_prompt = scene_contact_sheet_prompt(
        scene_description="乡村工地",
        costume_description="蓝色施工马甲",
    )

    for prompt in (SIMPLE_CONTACT_SHEET_PROMPT, scene_prompt):
        assert CHARACTER_IDENTITY_LOCK in prompt
        flattened = " ".join(prompt.split()).lower()
        assert "authoritative identity reference" in flattened
        assert "visible facial asymmetry" in flattened
        assert "apparent age" in flattened
        assert "do not beautify" in flattened
        assert "do not invent" in flattened


def test_five_view_closeups_have_unambiguous_angles() -> None:
    for prompt in (
        SIMPLE_CONTACT_SHEET_PROMPT,
        scene_contact_sheet_prompt(
            scene_description="乡村工地",
            costume_description="蓝色施工马甲",
        ),
    ):
        flattened = " ".join(prompt.split()).lower()
        assert "fully frontal head-and-shoulders" in flattened
        assert "same 45-degree left three-quarter angle as panel 2" in flattened
        assert "consistent with panel 3 profile" not in flattened


def test_prompts_preserve_source_expression_and_facial_shadows() -> None:
    prompts = (
        SIMPLE_CONTACT_SHEET_PROMPT,
        scene_contact_sheet_prompt(
            scene_description="乡村工地",
            costume_description="蓝色施工马甲",
        ),
    )
    for prompt in prompts:
        lowered = " ".join(prompt.split()).lower()
        assert "expression" in lowered
        assert "facial contours" in lowered
        assert "shadows" in lowered


def test_old_negative_word_wall_removed() -> None:
    """Confirm we removed the old wall-of-negatives approach."""
    flat_base = " ".join(SIMPLE_CONTACT_SHEET_PROMPT.split())

    # This exact string was in the old prompt as a continuous negative list
    old_nasty_string = (
        "waxy or plastic skin, porcelain-doll smoothness, rubbery facial features, "
        "CGI sheen, excessive denoising, beauty-filter skin, artificial HDR, and uniformly "
        "airbrushed texture"
    )
    assert old_nasty_string not in flat_base, (
        "Old negative word wall should be removed and distributed into specific constraints"
    )


@pytest.mark.parametrize("legacy_views", [[], ["RIGHT_45", "RIGHT_SIDE"], ["IMPORTED_REFERENCE"]])
def test_library_response_accepts_legacy_assets_without_breaking_all_people(legacy_views) -> None:
    """Exercise the library mapper AND response validation with historical rows."""
    rows = [
        {
            "identity_id": "identity-1",
            "display_name": "历史人物",
            "owner_user_id": "customer-1",
            "identity_status": "ACTIVE",
            "persona_id": "persona-1",
            "occupation": "讲解员",
            "appearance_constraints_json": "{}",
            "version_id": "version-1",
            "version_number": 1,
            "model": "gpt-image-2",
            "published_at": "2026-09-01T00:00:00Z",
            "snapshot_json": "{}",
            "view_type": view,
            "asset_id": f"asset-{view}",
        }
        for view in [*REQUIRED_CHARACTER_VIEW_TYPES, *legacy_views]
    ]
    conn = MagicMock()
    conn.execute.side_effect = [
        MagicMock(fetchone=lambda: {"total": 1}),
        MagicMock(fetchall=lambda: [{"id": "identity-1", "created_at": "2026-09-01"}]),
        MagicMock(fetchall=lambda: rows),
    ]
    page = read_simple_library(
        conn=conn,
        actor=SimpleNamespace(id="customer-1", role="customer"),
        limit=12,
        cursor=None,
        query="",
    )
    assert page.total == 1
    assert page.items[0].display_name == "历史人物"
    assert {view.view_type for view in page.items[0].views} == set(REQUIRED_CHARACTER_VIEW_TYPES)
    assert page.items[0].model == "gpt-image-2"


def test_library_response_includes_new_left_45_face_view_for_recent_versions() -> None:
    """新发布的第六类单图要能进入人物库响应，不被旧五类过滤掉。"""
    views = [*REQUIRED_CHARACTER_VIEW_TYPES, "LEFT_45_FACE"]
    rows = [
        {
            "identity_id": "identity-1",
            "display_name": "新发布人物",
            "owner_user_id": "customer-1",
            "identity_status": "ACTIVE",
            "persona_id": "persona-1",
            "occupation": "",
            "appearance_constraints_json": "{}",
            "version_id": "version-1",
            "version_number": 1,
            "model": "nano-banana-pro-2k",
            "published_at": "2026-12-05T00:00:00Z",
            "snapshot_json": "{}",
            "view_type": view,
            "asset_id": f"asset-{view}",
        }
        for view in views
    ]
    conn = MagicMock()
    conn.execute.side_effect = [
        MagicMock(fetchone=lambda: {"total": 1}),
        MagicMock(fetchall=lambda: [{"id": "identity-1", "created_at": "2026-12-05"}]),
        MagicMock(fetchall=lambda: rows),
    ]
    page = read_simple_library(
        conn=conn,
        actor=SimpleNamespace(id="customer-1", role="customer"),
        limit=12,
        cursor=None,
        query="",
    )
    assert {view.view_type for view in page.items[0].views} == set(views)
    assert page.items[0].model == "nano-banana-pro-2k"


def test_legacy_seven_view_publication_still_validates() -> None:
    row = _version_row(
        [
            "FRONT_FACE",
            "FRONT_HALF",
            "FRONT_FULL",
            "LEFT_45",
            "RIGHT_45",
            "LEFT_SIDE",
            "RIGHT_SIDE",
        ]
    )
    result, publication_hash = validated_publication(row)
    assert publication_hash == row["publication_hash"]
    assert set(REQUIRED_CHARACTER_VIEW_TYPES).issubset(set(result["assets_by_view"]))


def test_publication_missing_a_required_view_is_rejected() -> None:
    row = _version_row(["FRONT_FACE", "FRONT_FULL"])
    with pytest.raises(HTTPException) as exc:
        validated_publication(row)
    assert exc.value.detail["code"] == "CHARACTER_PUBLICATION_INVALID"


@pytest.mark.parametrize(
    ("orientation", "expected"),
    [
        ("LEFT_45", "LEFT_45"),
        ("RIGHT_45", "LEFT_45"),
        ("LEFT_SIDE", "LEFT_SIDE"),
        ("RIGHT_SIDE", "LEFT_SIDE"),
    ],
)
def test_right_facing_source_frames_map_to_the_real_left_views(
    orientation: str, expected: str
) -> None:
    features = _Features(
        orientation=orientation,  # type: ignore[arg-type]
        shot_size="FULL_BODY",
        face_visible=True,
        body_completeness="FULL_BODY",
    )
    assert recommended_body_view(features) == expected


def test_contact_sheet_size_is_wide_enough_for_the_full_body_panels() -> None:
    """整图必须足够宽，否则左侧全身格会被右侧近景列挤到验收区间以下。

    实测（2026-09-22，同源图同提示词）：模型把约 815px 固定留给近景列，剩余宽度才
    分给三个全身格。2048x1152 时最窄全身格只有 386px，比不声明尺寸时的 405px 还窄；
    2560x1440 时全身格 548~573px，才落进计划的 500-700px 验收区间。
    """
    from app.simple_character import CONTACT_SHEET_SIZE

    width_text, height_text = CONTACT_SHEET_SIZE.split("x")
    width, height = int(width_text), int(height_text)

    assert width % 16 == 0, f"{CONTACT_SHEET_SIZE} 宽度 {width} 不能被 16 整除"
    assert height % 16 == 0, f"{CONTACT_SHEET_SIZE} 高度 {height} 不能被 16 整除"
    # 近景列实测约占 815px，三个全身格各需 ≥500px。
    assert width >= 3 * 500 + 815, (
        f"{CONTACT_SHEET_SIZE} 太窄：全身格会被近景列挤到 500px 验收下限以下"
    )


def test_contact_sheet_below_the_resolution_floor_is_rejected() -> None:
    """低于清晰度下限的五视图必须报错，而不是静默发布成客户人物形象。"""
    from fastapi import HTTPException

    from app.simple_character import (
        CONTACT_SHEET_MIN_SHEET_WIDTH,
        _require_contact_sheet_resolution,
        contact_sheet_placeholder_png,
    )

    narrow = contact_sheet_placeholder_png(b"narrow", width=CONTACT_SHEET_MIN_SHEET_WIDTH - 16)
    with pytest.raises(HTTPException) as excinfo:
        _require_contact_sheet_resolution(narrow, "image/png")
    assert excinfo.value.status_code == 502
    assert excinfo.value.detail["code"] == "CONTACT_SHEET_RESOLUTION_TOO_LOW"

    wide = contact_sheet_placeholder_png(b"wide", width=CONTACT_SHEET_MIN_SHEET_WIDTH)
    _require_contact_sheet_resolution(wide, "image/png")


def test_sixth_single_view_crops_the_lower_right_closeup() -> None:
    """合成图右下 45° 特写必须有对应的单图，像素来自第五格本身。

    修复前裁剪器只输出五类，映射实际为格 1、1、4、2、3：右下格的颜色在任何
    单图里都找不到；正面半身则从第一格全身上方 62% 裁出。
    """
    from app.simple_character import (
        _decode_png_rgb,
        _panel_color,
        contact_sheet_placeholder_png,
        crop_contact_sheet_views,
    )

    seed = b"five-visible-patches"
    sheet = contact_sheet_placeholder_png(seed, width=1600, height=900)
    crops = crop_contact_sheet_views(sheet, "image/png")
    assert crops is not None
    assert set(crops) == {
        "FRONT_FULL",
        "FRONT_HALF",
        "FRONT_FACE",
        "LEFT_45",
        "LEFT_SIDE",
        "LEFT_45_FACE",
    }

    def center_pixel(png: bytes) -> tuple[int, ...]:
        decoded = _decode_png_rgb(png)
        assert decoded is not None
        width, height, rows = decoded
        center_x = width // 2
        return tuple(rows[height // 2][center_x * 3 : center_x * 3 + 3])

    # 调色板顺序：左三全身格 0/1/2，右上正面特写 3，右下 45° 特写 4。
    assert center_pixel(crops["FRONT_FULL"]) == tuple(_panel_color(seed, 0))
    assert center_pixel(crops["FRONT_FACE"]) == tuple(_panel_color(seed, 3))
    assert center_pixel(crops["LEFT_45_FACE"]) == tuple(_panel_color(seed, 4))


def test_published_view_types_extend_required_views_with_lower_right_closeup() -> None:
    """旧版本的五类必选视图继续有效；新发布的版本多一类 45° 特写。"""
    from app.character_identity import CHARACTER_PUBLISHED_VIEW_TYPES

    assert REQUIRED_CHARACTER_VIEW_TYPES == (
        "FRONT_FACE",
        "FRONT_HALF",
        "FRONT_FULL",
        "LEFT_45",
        "LEFT_SIDE",
    )
    assert CHARACTER_PUBLISHED_VIEW_TYPES == (*REQUIRED_CHARACTER_VIEW_TYPES, "LEFT_45_FACE")
