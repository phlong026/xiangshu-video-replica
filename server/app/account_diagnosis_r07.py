"""受控同行阶段的发布投影、原件证明与同版权威复核。"""

from __future__ import annotations

import hashlib
from collections import defaultdict
from collections.abc import Callable, Mapping
from dataclasses import replace
from itertools import chain

from app.account_diagnosis_content import (
    ReferenceAnalysis,
    ReferenceMedia,
    ReferenceSourceProof,
    ReferenceSourceQuery,
    ReferenceSourceSnapshot,
    VerifiedReferenceAudio,
    VerifiedReferenceFrame,
    _check_cover_bytes,
    _source_for_frames,
    read_reference_image,
    read_verified_reference_frame,
    verify_reference_audio,
)
from app.account_diagnosis_contract import (
    DiagnosisActionCard,
    DiagnosisEvidence,
    DiagnosisEvidenceGrant,
    DiagnosisFinding,
    DiagnosisModel,
    DiagnosisReportDocumentV2,
    DiagnosisReportPublication,
)
from app.account_diagnosis_media_analysis import AuthorizedMedia, Evidence, EvidenceScope
from app.account_diagnosis_peer_evidence import (
    DiagnosisPeerEvidenceCheckpoint,
    DiagnosisPeerFrameBinding,
)
from app.account_diagnosis_r07_authority import FixedPeerGrant, FixedReferenceAuthority
from app.account_diagnosis_relative_metrics import WorkId
from app.storage import StorageAdapter, require_storage_match, storage_object_ref_from_uri

type ResolveStorage = Callable[[str], StorageAdapter]


class PrivatePeerImage(DiagnosisModel):
    original: AuthorizedMedia
    evidence: Evidence
    frame: VerifiedReferenceFrame | None
    asset_version: str
    authorization_version: str
    revision: str


class PrivateSourceQuery(DiagnosisModel):
    query: ReferenceSourceQuery
    revision: str | None
    sha256: str | None
    conflict: bool = False


class PrivatePeerEvidence(DiagnosisModel):
    versioned: bool = False
    images: dict[str, PrivatePeerImage]
    sources: dict[str, ReferenceSourceProof]
    audio: dict[str, VerifiedReferenceAudio]
    asr: dict[str, Evidence]
    queries: list[PrivateSourceQuery]

    def retained_source_queries(self) -> PrivatePeerEvidence:
        # 旧检查点可能为仅剩音段的作品保存了来源查询。有来源说明的作品仍须复核全部范围，
        # 包括其中身份或版本异常的查询。
        works = {proof.query.original.work_id for proof in self.sources.values()}
        frames = {ref for ref, image in self.images.items() if image.original.work_id in works}
        return self.model_copy(
            update={
                "queries": [
                    entry
                    for entry in self.queries
                    if entry.query.original.work_id in works
                    or any(ref in frames for ref, _, _ in entry.query.frame_points)
                ]
            }
        )


class SourceViewChanged(ValueError):
    pass


def without_source_claims(
    payload: DiagnosisReportPublication, refs: set[str]
) -> DiagnosisReportPublication:
    report = payload.report.model_dump(mode="json")
    section = report["modules"]["referenceWorks"]
    for work in section["data"] or []:
        work["evidenceRefs"] = [ref for ref in work["evidenceRefs"] if ref not in refs]
        for field in ("findings", "hooks", "structure", "adaptable", "avoid"):
            work[field] = [
                item for item in work[field] if not refs.intersection(item["evidenceRefs"])
            ]
    section["evidenceRefs"] = [ref for ref in section["evidenceRefs"] if ref not in refs]
    report["findings"] = [
        item for item in report["findings"] if not refs.intersection(item["evidenceRefs"])
    ]
    report["evidence"] = [item for item in report["evidence"] if item["evidenceId"] not in refs]
    report["missingReasons"] = list(
        dict.fromkeys((*report["missingReasons"], "REFERENCE_SOURCE_NOT_VERIFIED"))
    )
    return replace(
        payload,
        report=DiagnosisReportDocumentV2.model_validate(report),
        grants=tuple(item for item in payload.grants if item.evidence.evidenceId not in refs),
    )


def _grant_matches(
    row: FixedPeerGrant,
    asset_version: str | None,
    authorization_id: str | None,
    authorization_version: str | None,
) -> bool:
    return (row.asset_version, row.authorization_id, row.authorization_version) == (
        asset_version,
        authorization_id,
        authorization_version,
    )


def fixed_reference_media(
    authority: FixedReferenceAuthority, actor_id: str, media: ReferenceMedia
) -> bool:
    grant = authority.grant(actor_id, media.original)
    return grant is not None and _grant_matches(
        grant, media.original_version, media.authorization_id, media.authorization_version
    )


def fixed_reference_audio(
    authority: FixedReferenceAuthority, proof: VerifiedReferenceAudio
) -> bool:
    grant = authority.grant(proof.actor_id, proof.original)
    return (
        grant is not None
        and grant.allow_audio
        and _grant_matches(
            grant, proof.original_version, proof.authorization_id, proof.authorization_version
        )
    )


def _png_binding(
    original: AuthorizedMedia,
    row: Evidence,
    frame: VerifiedReferenceFrame | None,
    grant: FixedPeerGrant,
    purpose: str,
    observation_ref: str,
    storage: StorageAdapter,
) -> DiagnosisPeerFrameBinding:
    original_ref = storage_object_ref_from_uri(original.storage_uri)
    require_storage_match(storage, original_ref)
    original_header = storage.head_object(original_ref.key)
    png = storage.head_object(row.asset_key) if row.asset_key else None
    if (
        original_header is None
        or png is None
        or (
            frame is not None
            and (frame.original_size, frame.png_size) != (original_header.size, png.size)
        )
    ):
        raise ValueError("同行原件或截图已经失效")
    return DiagnosisPeerFrameBinding.model_validate(
        {
            "role": "peer",
            "purpose": purpose,
            "platform": row.work_id.platform,
            "canonicalAccountId": row.work_id.canonical_account_id,
            "canonicalVideoId": row.work_id.canonical_video_id,
            "sourceObservationRef": observation_ref,
            "capturedAt": row.captured_at,
            "timeMs": row.time_ms,
            "pts": {"value": frame.pts, "timeBase": frame.time_base} if frame else None,
            "authorization": {
                "status": "authorized",
                "authorizationId": grant.authorization_id,
                "actorId": grant.actor_id,
            },
            "originalAsset": {
                "assetId": grant.asset_id,
                "storageUri": original.storage_uri,
                "sha256": original.sha256,
                "byteLength": original_header.size,
            },
            "pngAsset": {
                "assetId": png.key,
                "storageUri": png.uri,
                "sha256": row.content_sha256,
                "byteLength": png.size,
            },
        }
    )


def project_reference_stage(
    analysis: ReferenceAnalysis,
    media: dict[WorkId, ReferenceMedia],
    *,
    scope: EvidenceScope,
    actor_id: str,
    storage: StorageAdapter,
    authority: FixedReferenceAuthority,
    queries: Mapping[ReferenceSourceQuery, ReferenceSourceSnapshot | None],
    versioned: bool,
    conflicted_queries: set[ReferenceSourceQuery],
) -> tuple[
    DiagnosisPeerEvidenceCheckpoint,
    PrivatePeerEvidence,
    list[DiagnosisActionCard],
    tuple[DiagnosisEvidenceGrant, ...],
]:
    provenance = analysis.provenance_checkpoint()
    visible = {ref for ref in analysis.private_frame_bindings()}
    shown = {row.evidence_id for item in analysis.works if item.work for row in item.frames}
    bindings: dict[str, DiagnosisPeerFrameBinding] = {}
    images: dict[str, PrivatePeerImage] = {}

    def add_image(
        original: AuthorizedMedia,
        row: Evidence,
        frame: VerifiedReferenceFrame | None,
        purpose: str,
        observation_ref: str,
        versions: tuple[str | None, str | None, str | None],
    ) -> None:
        grant = authority.grant(actor_id, original)
        if grant is None or not _grant_matches(grant, *versions):
            raise ValueError("同行图像缺少当前发起者的独立许可")
        bindings[row.evidence_id] = _png_binding(
            original, row, frame, grant, purpose, observation_ref, storage
        )
        images[row.evidence_id] = PrivatePeerImage(
            original=original,
            evidence=row,
            frame=frame,
            asset_version=grant.asset_version,
            authorization_version=grant.authorization_version,
            revision=grant.revision,
        )

    for proof in analysis.frame_proofs:
        ref = proof.frame.evidence_id
        if ref in visible:
            add_image(
                proof.original,
                proof.frame,
                proof,
                "frame" if ref in shown else "group_format",
                proof.source_observation_id,
                (proof.original_version, proof.authorization_id, proof.authorization_version),
            )
    for item in analysis.works:
        grant_media = media.get(item.id)
        if item.work and item.cover and grant_media and grant_media.cover:
            add_image(
                grant_media.cover,
                item.cover,
                None,
                "cover",
                item.raw.evidence.evidence_id,
                (
                    grant_media.cover_version,
                    grant_media.cover_authorization_id,
                    grant_media.cover_authorization_version,
                ),
            )
    eligible = [item.id for item in analysis.works if item.work is not None]
    allowed_actions = analysis.action_reference_refs(eligible)
    cards: list[DiagnosisActionCard] = []
    for index, ref in enumerate(allowed_actions, 1):
        work = next(
            item.work
            for item in analysis.works
            if item.work and any(row.evidence_id == ref for row in item.frames)
        )
        assert work is not None
        cards.append(
            DiagnosisActionCard(
                actionId=f"peer-reference-{index}",
                priority="P2",
                problem=DiagnosisFinding(
                    text="开场画面的表达可对照同行实证。", kind="observed", evidenceRefs=[ref]
                ),
                steps=[work.adaptable[0].text],
                acceptance="对照同版参考帧核验开场表现。",
                referenceEvidenceRefs=[ref],
            )
        )
    stage = DiagnosisPeerEvidenceCheckpoint.model_validate(
        {
            "version": 1,
            "taskId": scope.task_id,
            "reportId": scope.report_id,
            "actorId": actor_id,
            "walletOwnerId": scope.owner_id,
            "platform": "douyin",
            "canonicalAccountId": scope.target_account_id,
            "works": provenance["works"],
            "rawObservations": provenance["rawObservations"],
            "derivedMetrics": provenance["derivedMetrics"],
            "frameBindings": bindings,
            "actionReferenceRefs": allowed_actions,
        }
    )
    claims = analysis.private_source_checks()
    source_groups = {_source_group(proof.query) for proof in claims.values()}
    shown_images = {ref: image for ref, image in images.items() if ref in shown}
    used_queries = {
        query: view for query, view in queries.items() if _source_group(query) in source_groups
    }
    # 否决与空集仍是存续说明的依赖。缺任一真实展示支撑时整组降级。
    incomplete = {
        _source_group(query) for query in used_queries if not _query_has_frames(query, shown_images)
    }
    incomplete.update(
        _source_group(proof.query) for proof in claims.values() if proof.query not in used_queries
    )
    sources = {
        ref: proof for ref, proof in claims.items() if _source_group(proof.query) not in incomplete
    }
    parents = analysis.private_asr_parents()
    audio = analysis.private_audio_bindings()
    asr = {row.evidence_id: row for row in analysis.trusted_evidence if row.evidence_id in parents}
    grants = tuple(
        replace(item, evidence=item.evidence.model_copy(update={"inputRefs": ()}))
        if item.evidence.evidenceId in claims
        else item
        for item in analysis.grants()
    )
    return (
        stage,
        PrivatePeerEvidence(
            versioned=versioned,
            images=images,
            sources=sources,
            audio=audio,
            asr=asr,
            queries=[
                PrivateSourceQuery(
                    query=query,
                    revision=view.revision if view else None,
                    sha256=view.sha256 if view else None,
                    conflict=query in conflicted_queries,
                )
                for query, view in used_queries.items()
                if _source_group(query) not in incomplete
            ],
        ),
        cards,
        grants,
    )


def read_peer_image(
    binding: DiagnosisPeerFrameBinding,
    proof: PrivatePeerImage,
    *,
    scope: EvidenceScope,
    actor_id: str,
    authority: FixedReferenceAuthority,
    resolve_storage: ResolveStorage,
) -> bytes:
    original, row, frame = proof.original, proof.evidence, proof.frame
    grant = authority.grant(actor_id, original)
    if (
        grant is None
        or grant.revision != proof.revision
        or original.scope != scope
        or row.scope != scope
        or row.work_id != original.work_id
        or row.kind != ("cover" if binding.purpose == "cover" else "frame")
        or (frame is None) != (binding.purpose == "cover")
        or not _grant_matches(
            grant,
            proof.asset_version,
            binding.authorization.authorizationId,
            proof.authorization_version,
        )
        or binding.authorization.actorId != actor_id
    ):
        raise ValueError("同行截图授权或原件版本已经变化")
    storage = resolve_storage(original.storage_uri)
    if binding != _png_binding(
        original, row, frame, grant, binding.purpose, binding.sourceObservationRef, storage
    ):
        raise ValueError("同行截图与固定许可或资产定位不一致")
    if frame is not None:
        if (
            frame.original != original
            or frame.frame != row
            or (frame.source_observation_id != binding.sourceObservationRef)
        ):
            raise ValueError("同行截图和原始帧不一致")
        return read_verified_reference_frame(
            frame, scope=scope, storage=storage, authorize_media=lambda media: media == original
        )
    expected = _check_cover_bytes(row, original, storage)
    actual = read_reference_image(
        row, report_scope=scope, storage=storage, expected_size=binding.pngAsset.byteLength
    )
    if actual != expected:
        raise ValueError("同行封面与独立授权原件不一致")
    return actual


def verify_peer_delivery(
    stage: DiagnosisPeerEvidenceCheckpoint,
    private: PrivatePeerEvidence,
    report: DiagnosisReportDocumentV2,
    *,
    scope: EvidenceScope,
    actor_id: str,
    authority: FixedReferenceAuthority,
    resolve_storage: ResolveStorage,
) -> None:
    evidence = {row.evidenceId: row for row in report.evidence}
    verify_source_queries(private, scope=scope, actor_id=actor_id, authority=authority)
    if set(private.images) != set(stage.frameBindings):
        raise ValueError("同行图像与本次私有阶段不一致")
    for ref, image in private.images.items():
        if ref != image.evidence.evidence_id or ref not in evidence:
            raise ValueError("同行截图缺少本次报告的证据")
        read_peer_image(
            stage.frameBindings[ref],
            image,
            scope=scope,
            actor_id=actor_id,
            authority=authority,
            resolve_storage=resolve_storage,
        )

    if set(private.sources) != {
        row.evidenceId
        for row in evidence.values()
        if "mediaProvenance" in row.coveredFields
        and row.canonicalAccountId != scope.target_account_id
    }:
        raise ValueError("同行来源公开引用与私有证明不一致")
    groups: dict[tuple[object, ...], list[ReferenceSourceProof]] = defaultdict(list)
    for ref, proof in private.sources.items():
        query = proof.query
        if evidence[ref] != DiagnosisEvidence.model_validate(
            replace(proof.evidence, input_refs=()).contract_record()
        ):
            raise ValueError("同行来源证明与当前工作或授权主体不一致")
        for frame_ref, pts, time_base in query.frame_points:
            frame = private.images.get(frame_ref)
            if (
                frame is None
                or frame.original != query.original
                or frame.frame is None
                or (frame.frame.pts, frame.frame.time_base) != (pts, time_base)
            ):
                raise ValueError("同行来源缺少真实支撑帧")
        current = authority.snapshot(query)
        if (
            current is None
            or (current.revision, current.sha256) != (proof.revision, proof.snapshot_sha256)
            or proof.receipt not in current.receipts
        ):
            raise SourceViewChanged("同行来源的当前固定视图或范围摘要不一致")
        groups[
            (
                query.original,
                query.original_version,
                query.authorization_id,
                query.authorization_version,
            )
        ].append(proof)
    for proofs in groups.values():
        union = tuple(sorted({point for proof in proofs for point in proof.query.frame_points}))
        current = authority.snapshot(replace(proofs[0].query, frame_points=union))
        if current is None or any(
            proof.revision != current.revision or proof.receipt not in current.receipts
            for proof in proofs
        ):
            raise SourceViewChanged("同一同行许可不能混用权威来源版本")

    for ref, transcript in private.asr.items():
        parent = private.audio.get(transcript.derived_from or "")
        if (
            ref != transcript.evidence_id
            or parent is None
            or transcript.kind != "asr"
            or transcript.scope != scope
            or transcript.work_id != parent.segment.work_id
            or transcript.original_sha256 != parent.segment.original_sha256
            or transcript.stream_index != parent.stream_index
            or (transcript.time_ms, transcript.end_time_ms)
            != (parent.segment.time_ms, parent.segment.end_time_ms)
            or not transcript.text
            or hashlib.sha256(transcript.text.encode()).hexdigest() != transcript.content_sha256
            or evidence.get(ref) != DiagnosisEvidence.model_validate(transcript.contract_record())
        ):
            raise ValueError("同行转写与实际父音段不一致")
    if set(private.asr) != {
        row.evidenceId
        for row in evidence.values()
        if "transcript" in row.coveredFields and row.canonicalAccountId != scope.target_account_id
    }:
        raise ValueError("同行转写缺少实际父音段")
    for ref, audio in private.audio.items():
        if ref != audio.segment.evidence_id or evidence.get(
            ref
        ) != DiagnosisEvidence.model_validate(audio.segment.contract_record()):
            raise ValueError("同行父音段不属于本次发布")
        verify_reference_audio(
            audio,
            scope=scope,
            actor_id=actor_id,
            storage=resolve_storage(audio.storage_uri),
            authorize_media=lambda media: authority.grant(actor_id, media) is not None,
            authorize_audio=lambda audio: fixed_reference_audio(authority, audio),
        )


def _query_has_frames(query: ReferenceSourceQuery, images: Mapping[str, PrivatePeerImage]) -> bool:
    return bool(query.frame_points) and all(
        (image := images.get(ref)) is not None
        and image.original == query.original
        and (frame := image.frame) is not None
        and (frame.pts, frame.time_base) == (pts, time_base)
        and (frame.original_version, frame.authorization_id, frame.authorization_version)
        == (query.original_version, query.authorization_id, query.authorization_version)
        for ref, pts, time_base in query.frame_points
    )


def verify_source_identity(
    private: PrivatePeerEvidence, *, scope: EvidenceScope, actor_id: str
) -> None:
    """发起者、报告作用域和作品归属不随权威重查变化。"""
    for query in chain(
        (entry.query for entry in private.queries),
        (proof.query for proof in private.sources.values()),
    ):
        if (
            query.actor_id != actor_id
            or query.original.scope != scope
            or any(
                (image := private.images.get(ref)) is not None
                and (image.original.scope, image.original.work_id)
                != (scope, query.original.work_id)
                for ref, _, _ in query.frame_points
            )
        ):
            raise ValueError("同行来源查询不属于本次固定授权范围")
    for ref, proof in private.sources.items():
        original = proof.query.original
        if (
            proof.receipt.original != original
            or proof.evidence.evidence_id != ref
            or proof.evidence.scope != scope
            or proof.evidence.work_id != original.work_id
            or proof.evidence.original_sha256 != original.sha256
        ):
            raise ValueError("同行来源证明与当前工作或授权主体不一致")


def verify_source_queries(
    private: PrivatePeerEvidence,
    *,
    scope: EvidenceScope,
    actor_id: str,
    authority: FixedReferenceAuthority,
) -> None:
    verify_source_identity(private, scope=scope, actor_id=actor_id)
    used = set()
    confirmed = {proof.query for proof in private.sources.values()}
    revisions: dict[tuple[object, ...], set[str | None]] = defaultdict(set)
    for entry in private.queries:
        query = entry.query
        if query in used:
            raise ValueError("同行来源查询不属于本次固定授权范围")
        if not _query_has_frames(query, private.images):
            raise ValueError("同行范围查询缺少原件内的真实帧")
        used.add(query)
        current = authority.snapshot(query)
        if (
            entry.conflict
            or current is None
            or (entry.revision, entry.sha256) != (current.revision, current.sha256)
        ):
            raise SourceViewChanged("同行来源查询的版本或同范围摘要不一致")
        revisions[
            (
                query.original,
                query.original_version,
                query.authorization_id,
                query.authorization_version,
            )
        ].add(entry.revision)
    if not confirmed.issubset(used) or any(len(values) != 1 for values in revisions.values()):
        raise SourceViewChanged("同行来源查询不能混用权威版本")


def _source_group(query: ReferenceSourceQuery) -> tuple[object, ...]:
    return (
        query.actor_id,
        query.original,
        query.original_version,
        query.authorization_id,
        query.authorization_version,
    )


def reconcile_versioned_sources(
    private: PrivatePeerEvidence, authority: FixedReferenceAuthority, *, actor_id: str
) -> tuple[PrivatePeerEvidence, set[str]]:
    """新视图按整组重验。组内任一范围失效都不沿用其旧确认。"""
    groups: dict[tuple[object, ...], list[PrivateSourceQuery]] = defaultdict(list)
    for entry in private.queries:
        groups[_source_group(entry.query)].append(entry)
    sources: dict[str, ReferenceSourceProof] = {}
    queries: list[PrivateSourceQuery] = []
    for group, entries in groups.items():
        scope_queries = {entry.query: entry for entry in entries}
        if (
            len({entry.revision for entry in entries}) != 1
            or len(scope_queries) != len(entries)
            or any(entry.conflict or not entry.revision or not entry.sha256 for entry in entries)
        ):
            continue
        views = {query: authority.snapshot(query) for query in scope_queries}
        points = tuple(sorted({point for query in scope_queries for point in query.frame_points}))
        combined = authority.snapshot(replace(entries[0].query, frame_points=points))
        if combined is None or any(
            view is None
            or view.revision != combined.revision
            or (entry.revision == view.revision and entry.sha256 != view.sha256)
            for query, entry in scope_queries.items()
            for view in (views[query],)
        ):
            continue
        verified: dict[str, ReferenceSourceProof] = {}
        for ref, proof in private.sources.items():
            if _source_group(proof.query) != group:
                continue
            previous = scope_queries.get(proof.query)
            view = views.get(proof.query)
            frames = [
                image.frame
                for frame_ref, _, _ in proof.query.frame_points
                if (image := private.images.get(frame_ref)) is not None and image.frame is not None
            ]
            if (
                previous is None
                or view is None
                or (previous.revision, previous.sha256) != (proof.revision, proof.snapshot_sha256)
                or proof.receipt not in view.receipts
                or len(frames) != len(proof.query.frame_points)
                or _source_for_frames(proof.receipt.kind, frames, combined.receipts)
                != proof.receipt
            ):
                break
            verified[ref] = replace(proof, revision=view.revision, snapshot_sha256=view.sha256)
        else:
            sources.update(verified)
            queries.extend(
                PrivateSourceQuery(query=query, revision=view.revision, sha256=view.sha256)
                for query, view in views.items()
                if view is not None
            )

    # 来源说明改版不改变已授权的原片标识，稍后的锁内检查仍须重读每个 PNG 和音段。
    images = {
        ref: image.model_copy(update={"revision": current.revision}) if current else image
        for ref, image in private.images.items()
        for current in (authority.grant(actor_id, image.original),)
    }
    return (
        private.model_copy(update={"sources": sources, "queries": queries, "images": images}),
        private.sources.keys() - sources.keys(),
    )
