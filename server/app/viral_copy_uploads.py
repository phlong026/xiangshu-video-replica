"""音轨上传暂存凭据：先登记后写入，失败对象按持久凭据重试清理.

2026-11 爆款链路改造（WP2）：``POST /videos/copy`` 受理端点已退役为 410，
本模块不再有生产写入方；受理原语保留供存量凭据回收（reclaim_staged_uploads，
由 worker 内容回收扫掠调用）与历史任务夹具使用，直至存量凭据清空。
"""

from uuid import uuid4

from app import content_store
from app.db_portable import BusinessConnection
from app.storage import StorageAdapter


def lock_upload_request(conn: BusinessConnection, owner: str, key: str) -> None:
    conn.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
        (f"viral-copy-upload:{owner}:{key}",),
    )


def stage_upload(
    conn: BusinessConnection,
    *,
    owner: str,
    key: str,
    request_hash: str,
    storage: StorageAdapter,
    object_key: str,
) -> str:
    receipt_id = str(uuid4())
    conn.execute(
        "INSERT INTO viral_copy_upload_receipts "
        "(id,owner_user_id,idempotency_key,request_hash,storage_namespace,object_key) "
        "VALUES(%s,%s,%s,%s,%s,%s)",
        (receipt_id, owner, key, request_hash, storage.cache_namespace, object_key),
    )
    return receipt_id


def reclaim_staged_uploads(
    conn: BusinessConnection,
    storage: StorageAdapter,
    *,
    limit: int = 50,
    receipt_id: str | None = None,
) -> dict[str, int]:
    """只清理已登记未发布对象；行锁排除仍在写入者，墓碑继续复查迟到的存储写入。"""
    rows = conn.execute(
        "SELECT * FROM viral_copy_upload_receipts WHERE storage_namespace=%s "
        "AND state<>'PUBLISHED' AND ((%s::text IS NOT NULL AND id=%s) OR "
        "(%s::text IS NULL AND next_cleanup_at<=now())) "
        "ORDER BY next_cleanup_at,id LIMIT %s FOR UPDATE SKIP LOCKED",
        (storage.cache_namespace, receipt_id, receipt_id, receipt_id, limit),
    ).fetchall()
    result = {"deleted": 0, "failed": 0, "skipped": 0}
    for row in rows:
        key = str(row["object_key"])
        try:
            if not key.startswith("viral/copy/"):
                raise RuntimeError("暂存凭据命名空间无效")
            obj = storage.head_object(key)
            # 发布提交结果未知时，以资产引用为准，绝不靠异常类型猜是否能删除。
            referenced = (
                obj is not None
                and conn.execute(
                    "SELECT 1 FROM assets WHERE storage_uri=%s LIMIT 1", (obj.uri,)
                ).fetchone()
                is not None
            )
            if referenced:
                conn.execute(
                    "UPDATE viral_copy_upload_receipts SET state='PUBLISHED',updated_at=now() "
                    "WHERE id=%s",
                    (row["id"],),
                )
                result["skipped"] += 1
                continue
            if obj is not None:
                if not content_store.delete_object_outside_content_namespace(
                    storage, key, actor_id="viral-copy-staging-gc"
                ):
                    raise RuntimeError("暂存对象不在可清理命名空间")
                result["deleted"] += 1
            conn.execute(
                "UPDATE viral_copy_upload_receipts SET state='REAPED',cleanup_error=NULL, "
                "cleanup_attempts=cleanup_attempts+1,next_cleanup_at=now()+interval '1 hour', "
                "updated_at=now() WHERE id=%s",
                (row["id"],),
            )
        except Exception as exc:
            conn.execute(
                "UPDATE viral_copy_upload_receipts SET state='CLEANUP',cleanup_error=%s, "
                "cleanup_attempts=cleanup_attempts+1,next_cleanup_at=now()+interval '5 minutes', "
                "updated_at=now() WHERE id=%s",
                (type(exc).__name__, row["id"]),
            )
            result["failed"] += 1
    return result
