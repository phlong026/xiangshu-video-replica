"""R05 的可重算指标投影。发布层另行校验原始引用的授权。"""

from __future__ import annotations

import math
from datetime import timedelta
from statistics import median
from typing import Annotated, Literal, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints, model_validator

from app.account_diagnosis_scoring import MIN_RELIABLE_SAMPLE, TREND_MATURE_DAYS

type EvidenceId = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}$")]
type Identifier = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)
]
type Count = Annotated[int, Field(strict=True, ge=0)]
type Number = Count | Annotated[float, Field(strict=True, ge=0, allow_inf_nan=False)]
type Basis = Literal["interactions_per_play", "public_interactions"]


class _Projection(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class OwnPerformanceValue(_Projection):
    value: Count
    evidenceRef: EvidenceId


class OwnPerformanceMember(_Projection):
    canonicalVideoId: Identifier
    publishedAt: AwareDatetime
    likes: OwnPerformanceValue
    comments: OwnPerformanceValue
    favorites: OwnPerformanceValue
    shares: OwnPerformanceValue
    plays: OwnPerformanceValue | None
    metricValue: Number

    def raw_values(self) -> dict[str, OwnPerformanceValue]:
        values = {
            "likes": self.likes,
            "comments": self.comments,
            "favorites": self.favorites,
            "shares": self.shares,
        }
        if self.plays is not None:
            values["plays"] = self.plays
        return values

    def recompute(self, basis: Basis) -> int | float:
        count = self.likes.value + self.comments.value + self.favorites.value + self.shares.value
        if basis == "interactions_per_play":
            if self.plays is None or self.plays.value == 0:
                raise ValueError("播放口径须持有正的同次播放分母。")
            return count / self.plays.value
        if self.plays is not None:
            raise ValueError("公开互动口径不能携带播放分母。")
        return count


class OwnPerformanceOutput(_Projection):
    canonicalVideoId: Identifier
    evidenceRef: EvidenceId
    selectionMetric: Number
    relativeIndex: Number | None


class OwnPerformanceProvenance(_Projection):
    version: Literal[1] = 1
    ruleVersion: Literal["relative-performance-v2"] = "relative-performance-v2"
    platform: Literal["douyin"] = "douyin"
    canonicalAccountId: Identifier
    capturedAt: AwareDatetime
    basis: Basis
    unit: Literal["ratio", "count"]
    playDefinition: Identifier | None
    contentForm: Identifier
    windowDays: Literal[30, 90]
    median: Number
    members: Annotated[tuple[OwnPerformanceMember, ...], Field(min_length=2, max_length=100)]
    outputs: Annotated[tuple[OwnPerformanceOutput, ...], Field(min_length=1, max_length=6)]

    def recompute(self) -> tuple[int | float, dict[str, int | float]]:
        """从成员原值重算当前组中位数及每个成员的同口径值。"""
        values = {row.canonicalVideoId: row.recompute(self.basis) for row in self.members}
        return median(values.values()), values

    @model_validator(mode="after")
    def validate_calculations(self) -> Self:
        uses_plays = self.basis == "interactions_per_play"
        if uses_plays != (self.unit == "ratio") or uses_plays != (self.playDefinition is not None):
            raise ValueError("指标单位或播放定义与口径不一致。")
        computed, by_work = self.recompute()
        raw_owners: dict[str, str] = {}
        dates = [row.publishedAt for row in self.members]
        if max(dates) - min(dates) > timedelta(days=30):
            raise ValueError("基准成员发布时间跨度超出可比窗口。")
        if len(by_work) != len(self.members):
            raise ValueError("基准成员不能重复。")
        for row in self.members:
            if not (
                timedelta(days=TREND_MATURE_DAYS)
                <= self.capturedAt - row.publishedAt
                <= timedelta(days=self.windowDays)
            ):
                raise ValueError("基准成员不在可比时间范围。")
            if not math.isclose(
                by_work[row.canonicalVideoId], row.metricValue, rel_tol=1e-12, abs_tol=0
            ):
                raise ValueError("基准成员指标不能从原值重算。")
            for raw in row.raw_values().values():
                if (
                    raw_owners.setdefault(raw.evidenceRef, row.canonicalVideoId)
                    != row.canonicalVideoId
                ):
                    raise ValueError("原始指标引用不能跨作品。")
        if computed <= 0 or not math.isclose(computed, self.median, rel_tol=1e-12, abs_tol=0):
            raise ValueError("基准中位数不能从成员重算。")
        reliable = len(by_work) >= MIN_RELIABLE_SAMPLE
        outputs: set[str] = set()
        references = set(raw_owners)
        for result in self.outputs:
            value = by_work.get(result.canonicalVideoId)
            if (
                value is None
                or result.canonicalVideoId in outputs
                or result.evidenceRef in references
                or not math.isclose(value, result.selectionMetric, rel_tol=1e-12, abs_tol=0)
                or reliable != (result.relativeIndex is not None)
                or (
                    result.relativeIndex is not None
                    and not math.isclose(
                        value / computed, result.relativeIndex, rel_tol=1e-12, abs_tol=0
                    )
                )
            ):
                raise ValueError("派生指标、成员归属或引用与基准不一致。")
            outputs.add(result.canonicalVideoId)
            references.add(result.evidenceRef)
        return self
