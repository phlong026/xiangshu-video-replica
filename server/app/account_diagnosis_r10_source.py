"""由快照采集阶段留存的 R10 最小原值。仅供服务端同版发布和复算。"""

from __future__ import annotations

from datetime import UTC
from typing import Annotated, Literal, Self

from pydantic import AwareDatetime, ConfigDict, Field, field_validator, model_validator

from app.account_diagnosis_contract import DiagnosisEvidenceId, DiagnosisId, DiagnosisModel


class R10ReportVersion(DiagnosisModel):
    reportId: DiagnosisId
    snapshotVersion: Annotated[int, Field(strict=True, ge=1)]


class R10CapturedWork(DiagnosisModel):
    model_config = ConfigDict(frozen=True)

    canonicalVideoId: DiagnosisId
    evidenceRef: DiagnosisEvidenceId
    title: str
    publishedAt: AwareDatetime | None

    @field_validator("publishedAt")
    @classmethod
    def normalize_publication_time(cls, value: AwareDatetime | None) -> AwareDatetime | None:
        return value.astimezone(UTC) if value is not None else None


class R10SnapshotSource(R10ReportVersion):
    model_config = ConfigDict(frozen=True)

    sourceVersion: Literal[1] = 1
    taskId: DiagnosisId
    actorId: DiagnosisId
    walletOwnerId: DiagnosisId
    platform: Literal["douyin"]
    canonicalAccountId: DiagnosisId
    capturedAt: AwareDatetime
    works: Annotated[tuple[R10CapturedWork, ...], Field(max_length=100)]

    @field_validator("capturedAt")
    @classmethod
    def normalize_capture_time(cls, value: AwareDatetime) -> AwareDatetime:
        return value.astimezone(UTC)

    @model_validator(mode="after")
    def validate_work_ids(self) -> Self:
        if len({work.canonicalVideoId for work in self.works}) != len(self.works) or len(
            {work.evidenceRef for work in self.works}
        ) != len(self.works):
            raise ValueError("快照原值须按规范作品及证据唯一留存")
        return self
