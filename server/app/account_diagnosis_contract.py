"""账号诊断 V2 报告的内部契约；不改变 V1 接口或历史记录。"""

from __future__ import annotations

from typing import Literal, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from app.account_diagnosis_scoring import DataLevel


class DiagnosisEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid")

    evidenceId: str = Field(min_length=1)
    platform: Literal["douyin"]
    canonicalAccountId: str = Field(min_length=1)
    canonicalVideoId: str | None = Field(default=None, min_length=1)
    source: Literal["public", "authorized", "media"]
    capturedAt: AwareDatetime
    timeMs: int | None = Field(default=None, ge=0, strict=True)

    @model_validator(mode="after")
    def validate_timestamp_source(self) -> Self:
        if self.timeMs is not None and (self.source != "media" or self.canonicalVideoId is None):
            raise ValueError("时间戳必须归属已标识的视频证据")
        return self


class DiagnosisFinding(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str = Field(min_length=1)
    kind: Literal["observed", "inferred", "unknown"]
    evidenceRefs: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_observation(self) -> Self:
        if self.kind == "observed" and not self.evidenceRefs:
            raise ValueError("事实观察必须提供证据")
        return self


class DiagnosisReportV2(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schemaVersion: Literal[2] = 2
    dataLevel: DataLevel
    completeness: Literal["complete", "partial", "basic_only"]
    missingReasons: list[str] = Field(default_factory=list)
    findings: list[DiagnosisFinding] = Field(default_factory=list)
    evidence: list[DiagnosisEvidence] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_evidence_refs(self) -> Self:
        if self.completeness != "complete" and not self.missingReasons:
            raise ValueError("未完整交付须说明缺项")
        ids = {entry.evidenceId for entry in self.evidence}
        if len(ids) != len(self.evidence):
            raise ValueError("同一报告内证据编号不能重复")
        if any(ref not in ids for finding in self.findings for ref in finding.evidenceRefs):
            raise ValueError("结论只能引用本报告内的证据")
        return self
