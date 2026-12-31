"""T20 / SES-03 — the customer session fencing verifier (dev doc §12.4).

The frozen file (code checklist §9.2): every customer *write* route must call
``verify_session_context`` inside its business transaction (T21 wires them
up) to re-check the session authority before any business write lands. The
verifier is deliberately minimal and self-contained:

- it resolves the presented session token to the single live
  ``customer_session_state`` row under a row lock (§11.2: one live session
  per user, proven by the schema itself);
- it answers the minimal ``CustomerSessionContext`` — user, activation
  code, device, session id, epoch, lease — nothing more ever leaves the
  verifier (§9.2: the smallest authority surface, no credential material);
- a token that no longer owns the row answers ``SESSION_REPLACED`` — an
  unknown token, or one displaced by a switch/takeover/revocation (the
  §12.3 rule that a stale device's write must never observe its epoch
  coming back);
- a matching token under a lapsed lease answers ``SESSION_EXPIRED`` and the
  session is never resurrected (§3.4);
- the authority chain is re-checked inside the same transaction: a
  non-ACTIVE activation code or a released device answers
  ``SESSION_REPLACED`` even if the lease still looks alive — the defence in
  depth behind the suspend/revoke revocation propagation (SES-03);
- the ``expected_*`` parameters mirror §12.4's in-transaction re-comparison
  (``user_id + device_id + session_id + session_epoch + lease``): any
  identity mismatch or shortened lease answers ``SESSION_REPLACED`` so a
  request can never commit after a switch. A heartbeat may extend the same
  session during slow business requests; logout/revocation still fences it.
- after a fully successful verification the session expiry slides forward
  (``renew_session_expiry``, throttled to one write per hour per session):
  the 7-day sliding validity (2026-11-02 契约变更) replaced SES-01's
  90-second lease/heartbeat pair, whose terminal lapse turned any
  ≥90-second server disruption into a mass logout of every live user.

Timestamps: PostgreSQL is the only trusted clock (SES-01) — the lease
judgement samples ``SELECT clock_timestamp()`` after the row lock, so a
write transaction that began while the lease was valid but waited on the
``FOR UPDATE`` until after it expired is judged at the *actual* wall-clock
time (``now()`` is fixed at transaction start and would authorise the
stale write; PR #52 P2). Only keyed digests of the presented token
ever reach the database (§7); a misconfigured device-domain key raises
``ActivationKeyError`` for the calling route to fail closed with 503 (never
a 500, never a client-credential error).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime

import psycopg

from app.customer_device_service import _token_digests
from app.software_licenses import LICENSE_EXPIRED, LICENSE_EXPIRED_MESSAGE, software_license_expired
from app.sub_account_auth import password_login_account_ok

# Stable fencing error codes (dev doc §13.2).
SESSION_REPLACED = "SESSION_REPLACED"
SESSION_EXPIRED = "SESSION_EXPIRED"


class SessionFencingError(Exception):
    """A fenced-out session write; ``code`` carries the §13.2 stable code."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class CustomerSessionContext:
    """The minimal session authority context (code checklist §9.2).

    Exactly these six fields — no token, no digest, nothing a caller could
    reuse as a credential: the smallest surface a customer write route may
    act on.
    """

    user_id: str
    activation_code_id: str | None
    device_id: str
    session_id: str
    session_epoch: int
    lease_until: str


# SELECT column order: (user_id, activation_code_id, device_id, session_id,
# session_epoch, lease_until, token_digest, last_seen_at, checked_at).
# 锁等待可能跨过到期时刻。先物化已加锁的行，再由外层读取实际时间；
# 不能把 clock_timestamp() 放进 FOR UPDATE 所在投影，它可能在等待之前求值。
_ROW_SQL = """
    WITH locked AS MATERIALIZED (
        SELECT user_id, activation_code_id, device_id, session_id,
               session_epoch, lease_until, token_digest, last_seen_at
        FROM customer_session_state WHERE token_digest = ANY(%s)
        LIMIT 1 FOR UPDATE
    )
    SELECT locked.*,clock_timestamp() FROM locked
"""


def _as_utc(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


def _replaced(message: str) -> SessionFencingError:
    return SessionFencingError(SESSION_REPLACED, message)


def verify_session_context(
    conn: psycopg.Connection,
    *,
    presentation_session_token: str,
    expected_user_id: str | None = None,
    expected_device_id: str | None = None,
    expected_session_id: str | None = None,
    expected_session_epoch: int | None = None,
    expected_lease_until: str | None = None,
) -> CustomerSessionContext:
    """Fence one customer write behind the live session row (dev doc §12.4).

    Runs inside the caller's business transaction: the row lock taken here
    serializes against the switch/takeover/revocation writers, so once this
    answers a context the epoch cannot move until the caller commits — a
    request whose expectations were formed before a switch observes the
    bump and is fenced out instead of committing over the new session.

    成功通过全部校验后附带一次节流续期（``renew_session_expiry``）：把
    ``lease_until`` 滑动到 now + 7 天，作为 7 天滑动有效期契约的服务端
    续命点；校验失败的请求不留下任何续期写。
    """
    digests = _token_digests(presentation_session_token)
    # 与换管及撤销同序，先锁公司再锁成员及会话。凭证仍须在加锁后重新核验。
    conn.execute(
        """WITH company AS MATERIALIZED (
               SELECT m.user_id FROM customer_session_state s
               JOIN tenant_memberships m ON m.user_id=s.user_id
               JOIN tenants t ON t.id=m.tenant_id
               WHERE s.token_digest=ANY(%s) FOR SHARE OF t
           )
           SELECT u.id FROM company c JOIN users u ON u.id=c.user_id
           FOR NO KEY UPDATE OF u""",
        (digests,),
    )
    row = conn.execute(_ROW_SQL, (digests,)).fetchone()
    if row is None:
        # The token never resolved to the live row: unknown, or displaced by
        # a switch/takeover/revocation. One answer, no oracle (§13.2).
        raise _replaced("This session was replaced by another device.")

    user_id = str(row[0])
    activation_code_id = str(row[1]) if row[1] is not None else None
    device_id = str(row[2])
    session_id = str(row[3])
    session_epoch = int(row[4])
    lease_until_raw = str(row[5])

    # §12.4 in-transaction re-comparison: the request's expectations (formed
    # when it passed the earlier dependency) must still describe the row —
    # otherwise a switch happened in between and this write must not commit.
    if expected_user_id is not None and expected_user_id != user_id:
        raise _replaced("This session no longer belongs to the expected user.")
    if expected_device_id is not None and expected_device_id != device_id:
        raise _replaced("This session no longer rides the expected device.")
    if expected_session_id is not None and expected_session_id != session_id:
        raise _replaced("This session was replaced by a newer session.")
    if expected_session_epoch is not None and expected_session_epoch != session_epoch:
        raise _replaced("This session epoch was superseded by a newer session.")
    if expected_lease_until is not None and _as_utc(lease_until_raw) < _as_utc(
        expected_lease_until
    ):
        # A normal heartbeat can extend this same session while a provider or
        # media request is in flight. Identity/epoch were compared above under
        # the row lock; only a shortened lease invalidates that snapshot.
        # Logout/revocation and actual expiry still fence the write. Compare
        # instants rather than text so equivalent timestamp formats agree.
        raise _replaced("This session lease snapshot was superseded by a newer session.")

    # SES-01: PostgreSQL is the only trusted clock — the lease judgement
    # runs on the *actual* verification time, never the transaction-start
    # timestamp nor a skewed app clock. clock_timestamp() advances with the
    # wall clock, so a transaction that waited on the row lock until after
    # the lease expired still fences the write (PR #52 P2).
    now = row[8]
    if now > _as_utc(lease_until_raw):
        raise SessionFencingError(SESSION_EXPIRED, "This session lease has expired.")

    # Defence in depth (SES-03): the revocation paths pull the lease first,
    # but the verifier re-checks the authority chain itself — a non-ACTIVE
    # code or a released device fences the write even if the lease still
    # looks alive. Plain snapshot reads: no second lock is needed, the row
    # lock above already serializes the outcome against the writers.
    if activation_code_id is None:
        # Password-lane accounts (self-registered masters and admin-created
        # sub-accounts) share one admission rule with the login route: a
        # deactivated master fences every session riding under it, so a
        # sub-account session dies with its master without a second sweep.
        account = conn.execute(
            "SELECT is_active, role, password_hash, registration_source, "
            "account_type, parent_user_id FROM users WHERE id = %s",
            (user_id,),
        ).fetchone()
        if (
            account is None
            or not account[0]
            or account[1] != "customer"
            or not account[2]
            or not password_login_account_ok(
                conn,
                registration_source=account[3],
                account_type=account[4],
                parent_user_id=str(account[5]) if account[5] is not None else None,
            )
        ):
            raise _replaced("The customer account is unavailable.")
    else:
        # 旧激活凭据与密码登录一样只代表客户，不能随旧账号角色变化取得平台权限。
        # 必须在会话锁之后开启新语句，才能看见等锁期间提交的角色和激活状态。
        account = conn.execute(
            "SELECT u.is_active,c.status FROM users u "
            "LEFT JOIN activation_codes c ON c.id=%s "
            "WHERE u.id=%s AND u.role NOT IN ('admin','auditor')",
            (activation_code_id, user_id),
        ).fetchone()
        if account is None or not account[0]:
            raise _replaced("The customer account is unavailable.")
        if account[1] != "ACTIVE":
            raise _replaced("The activation code behind this session is no longer active.")

    device_row = conn.execute(
        "SELECT status, user_id, activation_code_id FROM customer_devices WHERE id = %s",
        (device_id,),
    ).fetchone()
    if device_row is None or str(device_row[0]) != "BOUND":
        raise _replaced("The device behind this session has been released.")
    if activation_code_id is None and (str(device_row[1]) != user_id or device_row[2] is not None):
        raise _replaced("The device does not belong to this registered customer.")
    if software_license_expired(conn, user_id):
        raise SessionFencingError(LICENSE_EXPIRED, LICENSE_EXPIRED_MESSAGE)

    # 会话续期（7 天滑动有效期的续命点）：全部校验通过后才滑动 lease_until，
    # 失败路径绝不留下续期写。函数内导入与 customer_device_service 引
    # revoke_session 同因——customer_session_service 依赖本模块的 digest
    # 工具族，模块级导入会成环。
    from app.customer_session_service import renew_session_expiry

    renewed_expiry = renew_session_expiry(
        conn,
        session_id=session_id,
        lease_until=_as_utc(lease_until_raw),
        last_seen_at=_as_utc(str(row[7])) if row[7] is not None else None,
        now=now,
    )
    return CustomerSessionContext(
        user_id=user_id,
        activation_code_id=activation_code_id,
        device_id=device_id,
        session_id=session_id,
        session_epoch=session_epoch,
        lease_until=renewed_expiry or lease_until_raw,
    )
