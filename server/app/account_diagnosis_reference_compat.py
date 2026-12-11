"""冻结同行分析的模型原始观察输入，独立于自身报告的候选投影。"""

from collections.abc import Mapping
from typing import Literal

from pydantic import ValidationError

from app.account_diagnosis_knowledge import ContentEvidence, Source, assess_claim
from app.account_diagnosis_media_analysis import (
    _SENSITIVE_FACT,
    _VISUAL_KINDS,
    AuthorizedMedia,
    Evidence,
    Finding,
    MediaModel,
    ModelMedia,
    ModelObservations,
    Route,
    _source_bytes,
)
from app.analysis import AnalysisProviderFailed
from app.external_calls import redact_text
from app.storage import StorageAdapter

_SOURCE_KINDS = {
    "frame": Source.VISUAL,
    "image": Source.VISUAL,
    "cover": Source.COVER,
    "title": Source.TITLE,
    "scene_cut": Source.VISUAL,
    "audio": Source.AUDIO,
    "asr": Source.ASR,
    "subtitle": Source.OCR,
}


def reference_source_bytes(media: AuthorizedMedia, storage: StorageAdapter) -> bytes:
    return _source_bytes(media.storage_uri, media.sha256, storage)


def resolve_reference_findings(
    route: Route,
    evidence: tuple[Evidence, ...],
    images: Mapping[str, bytes],
    model: MediaModel | None,
    missing: list[str],
) -> tuple[tuple[Finding, ...], Literal["low", "medium", "high"], bool]:
    allowed = {row.evidence_id: row for row in evidence if row.kind != "audio"}
    if model is None or not allowed:
        missing.append("OWN_MEDIA_MODEL_UNAVAILABLE")
        return (), "low", False
    reviewed = False
    try:
        result = ModelObservations.model_validate(
            model(ModelMedia(route, tuple(allowed.values()), images))
        )
        if result.conflict:
            reviewed = True
            result = ModelObservations.model_validate(
                model(ModelMedia(route, tuple(allowed.values()), images, review=True))
            )
    except (AnalysisProviderFailed, ValidationError, ValueError, TimeoutError, OSError):
        missing.append("OWN_MEDIA_CONFLICT" if reviewed else "OWN_MEDIA_MODEL_INVALID")
        return (), "low", reviewed
    if result.conflict or result.confidence == "low":
        missing.append("OWN_MEDIA_CONFLICT" if result.conflict else "OWN_MEDIA_LOW_CONFIDENCE")
        return (), "low", reviewed
    findings = []
    for item in result.findings:
        refs = set(item.refs)
        if len(refs) != len(item.refs) or refs - allowed.keys():
            missing.append("OWN_MEDIA_INVALID_REFERENCE")
            continue
        rows = tuple(allowed[ref] for ref in item.refs)
        kinds = {row.kind for row in rows}
        if (
            (item.aspect in {"ocr", "visual_hook", "scene"} and not kinds & _VISUAL_KINDS)
            or (item.aspect == "cover" and "cover" not in kinds)
            or (item.aspect == "title" and "title" not in kinds)
            or (item.aspect in {"oral_hook", "tone"} and "asr" not in kinds)
            or (item.aspect == "text_hook" and not kinds & (_VISUAL_KINDS | {"subtitle"}))
        ):
            missing.append("OWN_MEDIA_INVALID_REFERENCE")
            continue
        if item.claim is not None:
            qualified = assess_claim(
                item.claim,
                video_id=rows[0].work_id.canonical_video_id,
                evidence=(
                    ContentEvidence(
                        row.evidence_id, row.work_id.canonical_video_id, _SOURCE_KINDS[row.kind]
                    )
                    for row in rows
                ),
                conflict="clear",
            )
            if qualified.status != "supported":
                missing.append("OWN_MEDIA_UNVERIFIED_CLAIM")
                continue
        if _SENSITIVE_FACT.search(item.text) or redact_text(item.text) != item.text:
            missing.append("OWN_MEDIA_UNVERIFIED_CLAIM")
            continue
        findings.append(item)
    return tuple(findings), result.confidence, reviewed
