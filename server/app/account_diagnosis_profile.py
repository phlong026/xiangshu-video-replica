"""账号诊断 V2 行业标签和近期作品分布，只处理调用方已取得的证据。"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Literal
from unicodedata import normalize

from app.account_diagnosis_scoring import TREND_MATURE_DAYS

TAXONOMY_VERSION = "industry-labels-v1"
MAX_RECENT_WORKS = 100


class Topic(StrEnum):
    BUDGET = "budget"
    CONSTRUCTION = "construction"
    PITFALLS = "pitfalls"
    FLOOR_PLAN = "floor_plan"
    CASE_STUDY = "case_study"
    RENOVATION = "renovation"
    TRUST = "trust"
    HOMECOMING = "homecoming"


class WorkFormat(StrEnum):
    REAL_PERSON_TALKING = "real_person_talking"
    CONSTRUCTION_FOOTAGE = "construction_footage"
    CASE_SHOWCASE = "case_showcase"
    FLOOR_PLAN_WALKTHROUGH = "floor_plan_walkthrough"
    BEFORE_AFTER = "before_after"
    EXPLAINER = "explainer"
    STORY = "story"
    AI_VISUAL = "ai_visual"
    DIGITAL_HUMAN_TALKING = "digital_human_talking"


_TOPIC_TERMS = {
    Topic.BUDGET: ("造价", "预算", "建房成本", "费用清单"),
    Topic.CONSTRUCTION: ("施工工艺", "施工节点", "钢筋绑扎", "防水施工"),
    Topic.PITFALLS: ("避坑", "踩坑", "签约前核对"),
    Topic.FLOOR_PLAN: ("户型", "平面图", "动线"),
    Topic.CASE_STUDY: ("完工案例", "建房案例", "落地案例", "项目案例"),
    Topic.RENOVATION: ("改造", "翻新", "旧房修缮"),
    Topic.TRUST: ("工程验收", "工地验收", "客户回访", "施工日志"),
    Topic.HOMECOMING: ("回乡建房", "返乡建房", "回老家建房"),
}

_BUSINESS = {
    "乡墅设计": "villa_design",
    "乡墅施工": "villa_construction",
    "设计施工一体": "design_and_build",
    "旧房改造": "renovation",
    "建材供应": "building_materials",
}
_PERSONAS = {
    "老板": "owner",
    "设计师": "designer",
    "施工负责人": "construction_lead",
    "官方号": "official_account",
    "业主": "homeowner",
}

type ProfileField = Literal["business", "persona", "service_area"]
type ProfileSource = Literal["authorized", "public", "media", "inferred"]
type WorkSource = Literal["caption", "asr", "ocr", "visual", "media_provenance"]
type LabelKind = Literal["confirmed", "observed", "inferred", "unknown"]

_PROFILE_PRIORITY: dict[ProfileSource, int] = {
    "inferred": 0,
    "media": 1,
    "public": 2,
    "authorized": 3,
}
_BIO_FIELDS: dict[str, ProfileField] = {
    "主营": "business",
    "角色": "persona",
    "服务范围": "service_area",
}
_UNKNOWN_PROFILE_VALUES = {"未知", "不详", "未填写", "待确认", "待定", "暂无", "-", "unknown"}
_UNDISCLOSED_AREAS = _UNKNOWN_PROFILE_VALUES | {
    "未公开",
    "未披露",
    "不公开",
    "不披露",
    "n/a",
    "na",
    "n.a.",
    "none",
    "null",
}
_VOICE_FORMATS = {WorkFormat.REAL_PERSON_TALKING, WorkFormat.DIGITAL_HUMAN_TALKING}
_FORMAT_SOURCES: dict[WorkFormat, frozenset[WorkSource]] = {
    WorkFormat.REAL_PERSON_TALKING: frozenset({"media_provenance"}),
    WorkFormat.CONSTRUCTION_FOOTAGE: frozenset({"media_provenance"}),
    WorkFormat.CASE_SHOWCASE: frozenset({"visual"}),
    WorkFormat.FLOOR_PLAN_WALKTHROUGH: frozenset({"visual", "ocr"}),
    WorkFormat.BEFORE_AFTER: frozenset({"visual"}),
    WorkFormat.EXPLAINER: frozenset({"asr", "ocr"}),
    WorkFormat.STORY: frozenset({"asr", "ocr", "visual"}),
    WorkFormat.AI_VISUAL: frozenset({"media_provenance"}),
    WorkFormat.DIGITAL_HUMAN_TALKING: frozenset({"media_provenance"}),
}


@dataclass(frozen=True)
class EvidenceUse:
    ref: str
    source: ProfileSource | WorkSource | Literal["user"]


@dataclass(frozen=True)
class Label[T]:
    kind: LabelKind
    value: T | None = None
    evidence: tuple[EvidenceUse, ...] = ()
    missing_reason: str | None = None

    @property
    def evidence_refs(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(item.ref for item in self.evidence))


@dataclass(frozen=True)
class ProfileObservation:
    field: ProfileField
    value: str
    source: ProfileSource
    evidence_ref: str


@dataclass(frozen=True)
class ProfileCorrection:
    value: str | None
    evidence_ref: str


def observations_from_bio(bio: str, evidence_ref: str) -> tuple[ProfileObservation, ...]:
    """只认直接标明的字段，避免把账号所在地、出镜身份和作品话题当作业务事实。"""
    observations = []
    for clause in re.split(r"[\n；;|｜]", bio):
        parts = re.split(r"[:：]", clause, maxsplit=1)
        if len(parts) == 2 and (field := _BIO_FIELDS.get(parts[0].strip())) is not None:
            observations.append(ProfileObservation(field, parts[1].strip(), "public", evidence_ref))
    return tuple(observations)


def profile_label_name(field: ProfileField, value: str) -> str:
    names = _BUSINESS if field == "business" else _PERSONAS if field == "persona" else {}
    return next((name for name, code in names.items() if code == value), value)


def _profile_value(field: ProfileField, value: str) -> str | None:
    value = " ".join(value.split())
    if field == "service_area":
        token = "".join(normalize("NFKC", value).casefold().split())
        if not token or token in _UNDISCLOSED_AREAS or re.fullmatch(r"[-‐‑‒–—―−]+", token):
            return None
        return value
    if not value or value in _UNKNOWN_PROFILE_VALUES:
        return None
    labels = _BUSINESS if field == "business" else _PERSONAS
    return value if value in labels.values() else labels.get(value)


def resolve_profile(
    observations: Iterable[ProfileObservation],
    *,
    corrections: Mapping[ProfileField, ProfileCorrection] | None = None,
) -> dict[ProfileField, Label[str]]:
    """服务范围只接受明确声明，纠正来自已经校验账号归属的用户输入。"""
    candidates: dict[ProfileField, list[tuple[str, ProfileObservation]]] = defaultdict(list)
    undisclosed_areas: list[EvidenceUse] = []
    for observation in observations:
        if not observation.evidence_ref.strip():
            continue
        if observation.field == "service_area" and observation.source not in {
            "authorized",
            "public",
        }:
            continue
        value = _profile_value(observation.field, observation.value)
        if value is not None:
            candidates[observation.field].append((value, observation))
        elif observation.field == "service_area":
            undisclosed_areas.append(EvidenceUse(observation.evidence_ref, observation.source))

    result: dict[ProfileField, Label[str]] = {}
    for field in _BIO_FIELDS.values():
        correction = corrections.get(field) if corrections is not None else None
        if correction is not None:
            if not correction.evidence_ref.strip():
                raise ValueError("用户纠正缺少依据")
            correction_evidence = (EvidenceUse(correction.evidence_ref, "user"),)
            if correction.value is None:
                result[field] = Label(
                    "unknown", evidence=correction_evidence, missing_reason="user_unset"
                )
            elif (value := _profile_value(field, correction.value)) is not None:
                result[field] = Label("confirmed", value, correction_evidence)
            elif field == "service_area":
                result[field] = Label(
                    "unknown",
                    evidence=correction_evidence,
                    missing_reason="service_area_placeholder",
                )
            else:
                raise ValueError("用户纠正的标签不在可用范围内")
            continue

        entries = candidates[field]
        if not entries:
            if field == "service_area" and undisclosed_areas:
                result[field] = Label(
                    "unknown",
                    evidence=tuple(dict.fromkeys(undisclosed_areas)),
                    missing_reason="service_area_placeholder",
                )
            else:
                result[field] = Label("unknown", missing_reason="no_evidence")
            continue
        priority = max(_PROFILE_PRIORITY[item.source] for _, item in entries)
        best = [(val, item) for val, item in entries if _PROFILE_PRIORITY[item.source] == priority]
        values = {val for val, _ in best}
        evidence = tuple(
            dict.fromkeys(EvidenceUse(item.evidence_ref, item.source) for _, item in best)
        )
        if len(values) > 1:
            result[field] = Label(
                "unknown", evidence=evidence, missing_reason="conflicting_evidence"
            )
        else:
            kind: LabelKind = "inferred" if best[0][1].source == "inferred" else "observed"
            result[field] = Label(kind, best[0][0], evidence)
    return result


@dataclass(frozen=True)
class WorkObservation:
    source: WorkSource
    evidence_ref: str
    topic: Topic | None = None
    format: WorkFormat | None = None
    caption: str = ""
    segment_id: str | None = None


@dataclass(frozen=True)
class ProfileWork:
    canonical_video_id: str
    published_at: datetime | None
    observations: tuple[WorkObservation, ...] = ()


@dataclass(frozen=True)
class WorkFormatConflict:
    segment_key: str
    real_person_evidence: tuple[EvidenceUse, ...]
    digital_human_evidence: tuple[EvidenceUse, ...]
    scope: Literal["segment", "evidence_ref"]
    status: Literal["review_required"] = "review_required"
    reason: Literal["conflicting_labels", "ambiguous_segment"] = "conflicting_labels"

    @property
    def evidence_refs(self) -> tuple[str, ...]:
        return tuple(
            dict.fromkeys(
                item.ref for item in (*self.real_person_evidence, *self.digital_human_evidence)
            )
        )


@dataclass(frozen=True)
class ClassifiedWork:
    canonical_video_id: str
    topics: tuple[Label[Topic], ...]
    formats: tuple[Label[WorkFormat], ...]
    format_conflicts: tuple[WorkFormatConflict, ...] = ()


def classify_work(work: ProfileWork) -> ClassifiedWork:
    topic_evidence: dict[Topic, list[EvidenceUse]] = defaultdict(list)
    format_evidence: dict[WorkFormat, list[EvidenceUse]] = defaultdict(list)
    voices: list[tuple[WorkFormat, EvidenceUse, str]] = []
    segment_ids_by_ref: dict[str, set[str]] = defaultdict(set)
    for observation in work.observations:
        if not observation.evidence_ref.strip():
            continue
        evidence = EvidenceUse(observation.evidence_ref, observation.source)
        if observation.source == "caption":
            for topic, terms in _TOPIC_TERMS.items():
                if any(term in observation.caption for term in terms):
                    topic_evidence[topic].append(evidence)
        elif observation.topic is not None:
            topic_evidence[observation.topic].append(evidence)
        form = observation.format
        if form is None or observation.source not in _FORMAT_SOURCES[form]:
            continue
        # 片段定位取所有可信表达的依据，口播排他判断只处理有效口播。
        segment_id = (observation.segment_id or "").strip()
        if segment_id:
            segment_ids_by_ref[evidence.ref].add(segment_id)
        if form in _VOICE_FORMATS:
            voices.append((form, evidence, segment_id))
        else:
            format_evidence[form].append(evidence)

    voice_by_segment: dict[
        tuple[Literal["segment", "evidence_ref"], str], dict[WorkFormat, list[EvidenceUse]]
    ] = defaultdict(dict)
    ambiguous: dict[str, dict[WorkFormat, list[EvidenceUse]]] = defaultdict(dict)
    for form, evidence, segment_id in voices:
        known_segments = segment_ids_by_ref[evidence.ref]
        if not segment_id and len(known_segments) > 1:
            # 旧记录仅在能唯一定位时对齐，避免让一份有争议的引用覆盖多个片段。
            ambiguous[evidence.ref].setdefault(form, []).append(evidence)
            continue
        matched = segment_id or next(iter(known_segments), "")
        key: tuple[Literal["segment", "evidence_ref"], str] = (
            ("segment", matched) if matched else ("evidence_ref", evidence.ref)
        )
        voice_by_segment[key].setdefault(form, []).append(evidence)

    conflicts = []
    for (scope, segment), by_format in voice_by_segment.items():
        if len(by_format) == 2:
            conflicts.append(
                WorkFormatConflict(
                    segment,
                    tuple(dict.fromkeys(by_format[WorkFormat.REAL_PERSON_TALKING])),
                    tuple(dict.fromkeys(by_format[WorkFormat.DIGITAL_HUMAN_TALKING])),
                    scope,
                )
            )
        else:
            for form, evidence_items in by_format.items():
                independent = [item for item in evidence_items if item.ref not in ambiguous]
                if independent:
                    format_evidence[form].extend(independent)

    for ref, legacy in ambiguous.items():
        for segment in sorted(segment_ids_by_ref[ref]):
            for form, evidence_items in voice_by_segment.get(("segment", segment), {}).items():
                legacy.setdefault(form, []).extend(evidence_items)
        conflicts.append(
            WorkFormatConflict(
                ref,
                tuple(dict.fromkeys(legacy.get(WorkFormat.REAL_PERSON_TALKING, ()))),
                tuple(dict.fromkeys(legacy.get(WorkFormat.DIGITAL_HUMAN_TALKING, ()))),
                "evidence_ref",
                reason="ambiguous_segment",
            )
        )

    topics = tuple(
        Label(
            "observed" if any(item.source != "caption" for item in evidence) else "inferred",
            topic,
            tuple(dict.fromkeys(evidence)),
        )
        for topic, evidence in sorted(topic_evidence.items())
    )
    formats = tuple(
        Label("observed", form, tuple(dict.fromkeys(evidence)))
        for form, evidence in sorted(format_evidence.items())
    )
    return ClassifiedWork(work.canonical_video_id, topics, formats, tuple(conflicts))


@dataclass(frozen=True)
class MixRow:
    dimension: Literal["topic", "format"]
    label: Topic | WorkFormat | None
    work_count: int
    evidence_refs: tuple[str, ...]


@dataclass(frozen=True)
class ContentMix:
    collected_at: datetime
    window_days: Literal[30, 90]
    works: tuple[ClassifiedWork, ...]
    rows: tuple[MixRow, ...]
    excluded_counts: Mapping[str, int]
    taxonomy_version: str = TAXONOMY_VERSION

    @property
    def sample_size(self) -> int:
        return len(self.works)

    @property
    def format_conflict_count(self) -> int:
        return sum(bool(work.format_conflicts) for work in self.works)


def classify_recent_works(
    works: Iterable[ProfileWork],
    *,
    collected_at: datetime,
    window_days: Literal[30, 90] = 30,
) -> ContentMix:
    if collected_at.utcoffset() is None or window_days not in (30, 90):
        raise ValueError("需要带时区的采集时间和 30 或 90 天窗口")
    collected_at = collected_at.astimezone(UTC)
    by_id: dict[str, list[ProfileWork]] = defaultdict(list)
    excluded: Counter[str] = Counter()
    for work in works:
        if work.canonical_video_id.strip():
            by_id[work.canonical_video_id].append(work)
        else:
            excluded["missing_video_id"] += 1

    eligible = []
    for video_id, copies in by_id.items():
        excluded["duplicate"] += len(copies) - 1
        dates = {
            work.published_at.astimezone(UTC)
            for work in copies
            if work.published_at is not None and work.published_at.utcoffset() is not None
        }
        if len(dates) != 1:
            excluded["conflicting_published_at" if dates else "missing_published_at"] += 1
            continue
        (published_at,) = dates
        age = collected_at - published_at
        if age < timedelta(0):
            excluded["future"] += 1
        elif age < timedelta(days=TREND_MATURE_DAYS):
            excluded["immature"] += 1
        elif age > timedelta(days=window_days):
            excluded["outside_window"] += 1
        else:
            observations = tuple(obs for work in copies for obs in work.observations)
            eligible.append((published_at, video_id, observations))

    eligible.sort(key=lambda item: (item[0], item[1]), reverse=True)
    excluded["over_limit"] = max(0, len(eligible) - MAX_RECENT_WORKS)
    classified = tuple(
        classify_work(ProfileWork(video_id, published_at, observations))
        for published_at, video_id, observations in eligible[:MAX_RECENT_WORKS]
    )
    dimensions: tuple[Literal["topic", "format"], ...] = ("topic", "format")
    counts: Counter[tuple[Literal["topic", "format"], Topic | WorkFormat | None]] = Counter()
    refs: dict[tuple[Literal["topic", "format"], Topic | WorkFormat | None], dict[str, None]] = (
        defaultdict(dict)
    )
    for item in classified:
        for dimension in dimensions:
            labels = item.topics if dimension == "topic" else item.formats
            if not labels:
                counts[dimension, None] += 1
                if dimension == "format":
                    for conflict in item.format_conflicts:
                        refs[dimension, None].update(dict.fromkeys(conflict.evidence_refs))
            for label in labels:
                key = (dimension, label.value)
                counts[key] += 1
                refs[key].update(dict.fromkeys(label.evidence_refs))
    rows = tuple(
        MixRow(dimension, label, count, tuple(refs[dimension, label]))
        for (dimension, label), count in sorted(
            counts.items(), key=lambda row: (row[0][0], row[0][1] or "")
        )
    )
    return ContentMix(collected_at, window_days, classified, rows, dict(+excluded))
