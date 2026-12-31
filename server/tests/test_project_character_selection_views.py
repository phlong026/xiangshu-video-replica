"""项目人物候选的视图暴露：按快照实际存在的视图返回，五类仍是完整性的下限。"""

from __future__ import annotations

import hashlib
from typing import Any

from app.character_identity import (
    CHARACTER_PUBLISHED_VIEW_TYPES,
    REQUIRED_CHARACTER_VIEW_TYPES,
    encode_json,
)
from app.project_character_selection import available_option_from_rows

_SCOPE = ["internal-short-video"]


def _option(views: tuple[str, ...]) -> Any:
    assets_by_view = {
        view: {
            "approved_asset_id": f"approved-{view}",
            "character_asset_id": f"candidate-{view}",
            "content_type": "image/png",
            "storage_uri": f"fake://bucket/{view}.png",
            "sha256": "a" * 64,
            "size_bytes": 100,
        }
        for view in views
    }
    snapshot = {
        "schema_version": "character-publication.v1",
        "character_version_id": "cv-1",
        "required_view_types": list(views),
        "assets_by_view": assets_by_view,
    }
    snapshot_json = encode_json(snapshot)
    version = {
        "character_version_id": "cv-1",
        "version_number": 1,
        "identity_id": "identity-1",
        "persona_id": "persona-1",
        "provider": "fake",
        "model": "gpt-image-2",
        "template_version": "character-assets-v1",
        "template_hash": "b" * 64,
        "required_view_types_json": encode_json(list(views)),
        "persona_snapshot_json": encode_json({"usage_scope_json": _SCOPE}),
        "authorization_scope": encode_json(_SCOPE),
        "publication_snapshot_json": snapshot_json,
        "publication_hash": hashlib.sha256(snapshot_json.encode()).hexdigest(),
        "published_at": "2026-12-05T00:00:00+00:00",
        "authorization_expires_at": None,
        "identity_name": "张工",
    }
    asset_rows = [
        {
            "character_asset_id": f"candidate-{view}",
            "asset_id": f"approved-{view}",
            "view_type": view,
            "storage_uri": f"fake://bucket/{view}.png",
            "sha256": "a" * 64,
            "size_bytes": 100,
            "content_type": "image/png",
        }
        for view in views
    ]
    return available_option_from_rows(version, asset_rows, project_id="project-1")  # type: ignore[arg-type]


def test_six_view_publication_exposes_left_45_face_as_a_candidate() -> None:
    option = _option(CHARACTER_PUBLISHED_VIEW_TYPES)
    assert option is not None
    assert {asset.view_type for asset in option.assets} == set(CHARACTER_PUBLISHED_VIEW_TYPES)
    left_45_face = next(asset for asset in option.assets if asset.view_type == "LEFT_45_FACE")
    assert left_45_face.asset_id == "approved-LEFT_45_FACE"


def test_five_view_publication_still_exposes_exactly_five_candidates() -> None:
    option = _option(REQUIRED_CHARACTER_VIEW_TYPES)
    assert option is not None
    assert {asset.view_type for asset in option.assets} == set(REQUIRED_CHARACTER_VIEW_TYPES)
