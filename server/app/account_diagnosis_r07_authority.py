"""受控 R07 只读取本机固定的权威视图；生产授权接入须经独立复评。"""

from __future__ import annotations

import hashlib
import json
import os
from fractions import Fraction
from ipaddress import ip_address
from pathlib import Path
from typing import Literal

from psycopg import ProgrammingError
from psycopg.conninfo import conninfo_to_dict
from pydantic import Field, model_validator

from app.account_diagnosis_content import (
    ReferenceSourceQuery,
    ReferenceSourceReceipt,
    ReferenceSourceSnapshot,
)
from app.account_diagnosis_contract import DiagnosisId, DiagnosisModel
from app.account_diagnosis_job import ReferenceResumeMode
from app.account_diagnosis_media_analysis import AuthorizedMedia
from app.account_diagnosis_peer_evidence import Sha256
from app.db_pg import is_customer_production, resolve_database_config
from app.storage import storage_object_ref_from_uri

FIXED_AUTHORITY_ENV = "VIDEO_REPLICA_R07_FIXED_AUTHORITY_FILE"
VERSIONED_AUTHORITY_ENV = "VIDEO_REPLICA_R07_VERSIONED_AUTHORITY_FILE"


class ReferenceAuthorityUnavailable(RuntimeError):
    pass


class FixedSourceReceipt(DiagnosisModel):
    id: DiagnosisId
    kind: Literal["ai", "render", "real", "mixed", "unknown"]
    start_pts: int | None = None
    end_pts: int | None = None
    time_base: str | None = None

    @model_validator(mode="after")
    def valid_range(self) -> FixedSourceReceipt:
        if self.start_pts is None and self.end_pts is None and self.time_base is None:
            return self
        if (
            self.start_pts is None
            or self.end_pts is None
            or self.start_pts >= self.end_pts
            or self.time_base is None
            or Fraction(self.time_base) <= 0
        ):
            raise ValueError("来源收据时间范围不可验证")
        return self


class FixedPeerGrant(DiagnosisModel):
    actor_id: DiagnosisId
    account_id: DiagnosisId
    video_id: DiagnosisId
    asset_id: DiagnosisId
    uri: str
    sha256: Sha256
    kind: Literal["video", "image"]
    asset_version: DiagnosisId
    authorization_id: DiagnosisId
    authorization_version: DiagnosisId
    revision: DiagnosisId
    allow_audio: bool = False
    creative_project_id: DiagnosisId | None = None
    creative_asset_id: DiagnosisId | None = None
    breakdown_version: DiagnosisId | None = None
    independent_video_version: DiagnosisId | None = None
    receipts: list[FixedSourceReceipt] = Field(default_factory=list, max_length=128)

    @model_validator(mode="after")
    def local_asset(self) -> FixedPeerGrant:
        if storage_object_ref_from_uri(self.uri).provider != "local" or len(
            {receipt.id for receipt in self.receipts}
        ) != len(self.receipts):
            raise ValueError("固定来源必须使用本机资产与唯一原始收据")
        creative = (self.creative_project_id, self.creative_asset_id, self.breakdown_version)
        if (any(creative) and (not all(creative) or self.kind != "video")) or (
            self.independent_video_version is not None and not all(creative)
        ):
            raise ValueError("创作用途许可须绑定完整且可验证的原件")
        return self


class FixedReferenceAuthority(DiagnosisModel):
    version: Literal[1]
    grants: list[FixedPeerGrant] = Field(max_length=128)

    def grant(self, actor_id: str, original: AuthorizedMedia) -> FixedPeerGrant | None:
        records = [
            row
            for row in self.grants
            if (row.actor_id, row.account_id, row.video_id, row.uri, row.sha256, row.kind)
            == (
                actor_id,
                original.work_id.canonical_account_id,
                original.work_id.canonical_video_id,
                original.storage_uri,
                original.sha256,
                original.kind,
            )
        ]
        return records[0] if len(records) == 1 and original.work_id.platform == "douyin" else None

    def snapshot(self, query: ReferenceSourceQuery) -> ReferenceSourceSnapshot | None:
        row = self.grant(query.actor_id, query.original)
        if row is None or (row.asset_version, row.authorization_id, row.authorization_version) != (
            query.original_version,
            query.authorization_id,
            query.authorization_version,
        ):
            return None
        if not query.frame_points:
            return None
        try:
            bases = [Fraction(time_base) for _, _, time_base in query.frame_points]
        except (ValueError, ZeroDivisionError):
            return None
        if any(base <= 0 for base in bases):
            return None
        points = [point[1] * base for point, base in zip(query.frame_points, bases, strict=True)]
        first, last = min(points), max(points)
        receipts = sorted(
            (
                receipt
                for receipt in row.receipts
                if receipt.time_base is None
                or (
                    receipt.start_pts is not None
                    and receipt.end_pts is not None
                    and receipt.start_pts * Fraction(receipt.time_base) <= last
                    and receipt.end_pts * Fraction(receipt.time_base) > first
                )
            ),
            key=lambda receipt: receipt.id,
        )
        encoded = json.dumps(
            [str(first), str(last), row.revision, [r.model_dump(mode="json") for r in receipts]],
            sort_keys=True,
            ensure_ascii=False,
        ).encode()
        return ReferenceSourceSnapshot(
            row.revision,
            hashlib.sha256(encoded).hexdigest(),
            tuple(
                ReferenceSourceReceipt(
                    receipt.id,
                    query.original,
                    row.authorization_id,
                    row.asset_version,
                    receipt.kind,
                    row.authorization_version,
                    receipt.time_base is None,
                    receipt.start_pts,
                    receipt.end_pts,
                    receipt.time_base,
                )
                for receipt in receipts
            ),
        )


def reference_loopback_enabled() -> bool:
    """只按 libpq 解析的单一有效环回目标开放受控操作。"""
    if is_customer_production() or os.environ.get("PGSERVICE"):
        return False
    try:
        config = resolve_database_config()
        params = conninfo_to_dict(config.dsn or "")
        if "service" in params:
            return False
        host = str(params.get("host") or os.environ.get("PGHOST", ""))
        address = str(params.get("hostaddr") or os.environ.get("PGHOSTADDR", ""))
        port = str(params.get("port") or os.environ.get("PGPORT", ""))
        if port and (not port.isascii() or not port.isdecimal() or not 1 <= int(port) <= 65535):
            return False
        # hostaddr 生效时仍要求 host 为单一环回标识，避免连接回退与环境歧义。
        if address and not ip_address(address).is_loopback:
            return False
        if host == "localhost":
            return bool(address)
        return ip_address(host).is_loopback
    except (ProgrammingError, RuntimeError, ValueError):
        return False


def fixed_reference_authority(*, versioned: bool = False) -> FixedReferenceAuthority | None:
    configured = os.environ.get(VERSIONED_AUTHORITY_ENV if versioned else FIXED_AUTHORITY_ENV)
    if not configured or not reference_loopback_enabled():
        return None
    path = Path(configured)
    if not path.is_absolute():
        return None
    try:
        with path.open("rb") as file:
            data = file.read(1024 * 1024 + 1)
        return (
            FixedReferenceAuthority.model_validate_json(data) if len(data) <= 1024 * 1024 else None
        )
    except (OSError, ValueError, ZeroDivisionError):
        return None


def read_versioned_source_snapshot(query: ReferenceSourceQuery) -> ReferenceSourceSnapshot | None:
    current = fixed_reference_authority(versioned=True)
    return current.snapshot(query) if current is not None else None


def reference_resume_available(mode: ReferenceResumeMode) -> bool:
    authority = fixed_reference_authority(versioned=mode == "versioned")
    return authority is not None and bool(authority.grants)
