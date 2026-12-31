"""只返回对外品牌，付款、成员和配置不进入公开响应。"""

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel

from app.customer_fence import customer_read_transaction
from app.db_pg import pg_transaction

router = APIRouter(prefix="/api")
_HEADERS = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"}


class CompanyBrand(BaseModel):
    slug: str
    name: str
    logo_url: str | None
    primary_color: str | None
    login_title: str | None
    login_description: str | None
    version: int


_BRAND = """
SELECT t.slug,t.name,t.logo_png IS NOT NULL,t.primary_color,
       t.login_title,t.login_description,t.version
FROM tenants t WHERE t.status='ACTIVE' AND t.valid_until>clock_timestamp()
"""


def _brand(row: tuple[object, ...]) -> CompanyBrand:
    return CompanyBrand(
        slug=str(row[0]),
        name=str(row[1]),
        logo_url=f"/api/branding/{row[0]}/logo?v={row[6]}" if row[2] else None,
        primary_color=str(row[3]) if row[3] else None,
        login_title=str(row[4]) if row[4] else None,
        login_description=str(row[5]) if row[5] else None,
        version=int(str(row[6])),
    )


@router.get("/branding/{slug}")
def public_brand(slug: str, response: Response) -> CompanyBrand:
    with pg_transaction() as conn:
        row = conn.execute(_BRAND + " AND t.slug=%s", (slug,)).fetchone()
    if not row:
        raise HTTPException(404, detail="品牌不可用", headers=_HEADERS)
    response.headers.update(_HEADERS)
    return _brand(row)


@router.get("/branding/{slug}/logo", response_class=Response)
def public_logo(slug: str, v: int) -> Response:
    with pg_transaction() as conn:
        row = conn.execute(
            "SELECT logo_png FROM tenants WHERE slug=%s AND version=%s "
            "AND status='ACTIVE' AND valid_until>clock_timestamp()",
            (slug, v),
        ).fetchone()
    if not row or not row[0]:
        raise HTTPException(404, detail="品牌不可用", headers=_HEADERS)
    return Response(bytes(row[0]), media_type="image/png", headers=_HEADERS)


@router.get("/customer/branding")
def customer_brand(request: Request, response: Response) -> CompanyBrand | None:
    with customer_read_transaction(request) as (conn, user_id):
        row = conn.execute(
            _BRAND + " AND t.id=(SELECT tenant_id FROM tenant_memberships "
            "WHERE user_id=%s AND revoked_at IS NULL)",
            (user_id,),
        ).fetchone()
    response.headers.update(_HEADERS)
    return _brand(row) if row else None
