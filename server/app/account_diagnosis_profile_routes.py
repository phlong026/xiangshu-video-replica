"""已授权报告的用户画像纠正入口。"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Response
from pydantic import AwareDatetime, StringConstraints

from app.account_diagnosis_contract import DiagnosisId, DiagnosisModel
from app.account_diagnosis_profile import LabelKind, ProfileField
from app.account_diagnosis_profile_store import (
    PROFILE_REQUEST_FIELDS,
    SavedProfileCorrection,
    get_profile_corrections,
    save_profile_corrections,
)
from app.auth import AuthenticatedUser, Database

router = APIRouter(prefix="/api/account-diagnosis/v2", tags=["account-diagnosis"])
CorrectionText = Annotated[str, StringConstraints(max_length=120)]


class ProfileCorrectionPatch(DiagnosisModel):
    business: CorrectionText | None = None
    role: CorrectionText | None = None
    serviceArea: CorrectionText | None = None


class ProfileCorrectionResponse(DiagnosisModel):
    field: ProfileField
    value: str | None
    kind: LabelKind
    missingReason: str | None
    evidenceRef: str
    correctedAt: AwareDatetime
    revision: int


def _response(items: tuple[SavedProfileCorrection, ...]) -> list[ProfileCorrectionResponse]:
    return [
        ProfileCorrectionResponse(
            field=item.field,
            value=item.label.value,
            kind=item.label.kind,
            missingReason=item.label.missing_reason,
            evidenceRef=item.label.evidence_refs[0],
            correctedAt=item.created_at,
            revision=item.revision,
        )
        for item in items
    ]


@router.get("/reports/{report_id}/profile-corrections")
def get_diagnosis_profile_corrections(
    report_id: DiagnosisId, user: AuthenticatedUser, conn: Database, response: Response
) -> list[ProfileCorrectionResponse]:
    response.headers["Cache-Control"] = "no-store"
    return _response(get_profile_corrections(conn, actor_id=user.id, report_id=report_id))


@router.patch("/reports/{report_id}/profile-corrections")
def patch_diagnosis_profile_corrections(
    report_id: DiagnosisId,
    payload: ProfileCorrectionPatch,
    user: AuthenticatedUser,
    conn: Database,
    response: Response,
) -> list[ProfileCorrectionResponse]:
    response.headers["Cache-Control"] = "no-store"
    changes = {
        PROFILE_REQUEST_FIELDS[key]: val
        for key, val in payload.model_dump(exclude_unset=True).items()
    }
    return _response(
        save_profile_corrections(conn, actor_id=user.id, report_id=report_id, changes=changes)
    )
