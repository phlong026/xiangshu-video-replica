#!/usr/bin/env python3
"""回填存量培训视频的自动封面（2026-12-11 素材封面改造的配套运维脚本）。

``cover_uri`` 列上线前上传的视频没有封面；本脚本逐个把 ``kind=video`` 且
``cover_uri IS NULL`` 的行从 COS 拉到临时文件、ffmpeg 抽帧、回传
``training-materials/{id}/cover.jpg`` 并更新行，行为与上传链路的自动封面
完全一致（失败跳过，不阻塞后续行）。图片素材无需回填（列表端点对
``kind=image`` 已有的语义不变），音频/文档没有视觉封面。

在 api 容器内运行（依赖 server 运行时与 ffmpeg）::

    python scripts/backfill_training_material_covers.py [--limit N] [--dry-run]
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
import uuid
from pathlib import Path

# 脚本位于 <repo>/scripts；server 运行时在 <repo>/server。
REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "server"))

from app.db_pg import MissingDatabaseConfigError, pg_transaction
from app.db_portable import BusinessConnection
from app.storage import storage_object_ref_from_uri

# 复用路由模块的抽帧与存储解析，保证回填与上传链路行为一致。
from app.training_material_routes import (
    COVER_CONTENT_TYPE,
    COVER_SUFFIX,
    extract_video_cover,
    get_training_material_cos_storage,
)

# get_object 是整字节读取：超限行跳过并提示分批/人工处理，避免容器内存爆。
_MAX_SOURCE_BYTES = 512 * 1024 * 1024


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--limit",
        type=int,
        default=0,
        help="最多回填 N 条（默认不限制）。",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="只列出待回填素材，不执行抽帧与上传。",
    )
    args = parser.parse_args()

    try:
        with pg_transaction() as pg:
            business = BusinessConnection.postgres(pg)
            rows = business.execute(
                "SELECT id, title, storage_uri FROM training_materials "
                "WHERE kind = 'video' AND deleted_at IS NULL "
                "AND cover_uri IS NULL AND storage_uri IS NOT NULL "
                "ORDER BY created_at",
                (),
            ).fetchall()
    except (RuntimeError, MissingDatabaseConfigError) as exc:
        print(f"database unavailable: {exc}", file=sys.stderr)
        return 2

    pending = [
        (str(row["id"]), str(row["title"]), str(row["storage_uri"])) for row in rows
    ]
    if args.limit > 0:
        pending = pending[: args.limit]
    if not pending:
        print("no video training materials without cover; nothing to do")
        return 0
    print(f"pending materials: {len(pending)}")
    for material_id, title, _uri in pending:
        print(f"  - {material_id} {title}")
    if args.dry_run:
        return 0

    succeeded: list[str] = []
    failed: list[tuple[str, str]] = []
    for material_id, title, storage_uri in pending:
        try:
            storage, _version = get_training_material_cos_storage(storage_uri)
            reference = storage_object_ref_from_uri(storage_uri)
            head = storage.head_object(reference.key)
            if head is None:
                failed.append((material_id, "source object missing"))
                continue
            if head.size > _MAX_SOURCE_BYTES:
                failed.append((material_id, f"source too large: {head.size} bytes"))
                continue
            payload = storage.get_object(reference.key)
            with tempfile.TemporaryDirectory(prefix="training-cover-backfill-") as tmp:
                source_tmp = Path(tmp) / f"source{Path(reference.key).suffix}"
                source_tmp.write_bytes(payload)
                cover_tmp = Path(tmp) / f"cover{COVER_SUFFIX}"
                if not extract_video_cover(source_tmp, cover_tmp):
                    failed.append((material_id, "cover extraction failed"))
                    continue
                cover_key = (
                    f"training-materials/{material_id}/cover{COVER_SUFFIX}"
                )
                cover_upload = storage.put_file(
                    cover_key, cover_tmp, content_type=COVER_CONTENT_TYPE
                )
            with pg_transaction() as pg:
                conn = BusinessConnection.postgres(pg)
                updated = conn.execute(
                    "UPDATE training_materials SET cover_uri = %s, updated_at = now() "
                    "WHERE id = %s AND cover_uri IS NULL RETURNING id",
                    (cover_upload.uri, material_id),
                ).fetchone()
                if updated is not None:
                    conn.execute(
                        "INSERT INTO audit_logs (id, actor_user_id, action, entity_type, "
                        "entity_id, metadata_json) VALUES (%s,NULL,"
                        "'training_material.cover_backfill','training_material',%s,%s)",
                        (
                            str(uuid.uuid4()),
                            material_id,
                            json.dumps(
                                {"cover_key": cover_upload.key},
                                ensure_ascii=False,
                                separators=(",", ":"),
                            ),
                        ),
                    )
            succeeded.append(material_id)
            print(f"  backfilled {material_id} {title}")
        except Exception as exc:  # noqa: BLE001 - 单条失败不阻塞整批
            failed.append((material_id, repr(exc)))

    print(f"done: succeeded={len(succeeded)} failed={len(failed)}")
    for material_id, reason in failed:
        print(f"  FAILED {material_id}: {reason}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
