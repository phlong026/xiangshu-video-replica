#!/usr/bin/env python3
"""清洗存量培训素材标签的空白变体（2026-12-11 标签归一化改造配套脚本）。

标签规范化规则改为「去除全部空白」后，存量数据里「AI 即创」与「AI即创」
这类仅空格差异的变体仍会让 tag_facet 出现重复 chip。本脚本复用路由模块的
``_normalize_tags``，把每行 tags 按新规则重写（去空白 + 去重），有变化才
UPDATE，并逐行写审计日志。

纯数据清洗，不改 schema，故不需要 alembic 迁移。在 api 容器内运行::

    python scripts/normalize_training_material_tags.py [--dry-run] [--limit N]
"""

from __future__ import annotations

import argparse
import json
import sys
import uuid
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "server"))

from app.db_pg import pg_transaction
from app.db_portable import BusinessConnection
from app.training_material_routes import _normalize_tags
from fastapi import HTTPException


def _rewrite(tags: object) -> tuple[list[str], list[str]] | None:
    """返回 (新标签, 原标签)；无变化返回 None。"""
    if not isinstance(tags, list):
        return None
    original = [str(item) for item in tags]
    try:
        normalized = _normalize_tags(original)
    except HTTPException:
        # 历史脏数据（超长/非法字符）跳过，避免清洗脚本整体失败。
        return None
    if normalized == original:
        return None
    return normalized, original


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="只统计，不写库")
    parser.add_argument("--limit", type=int, default=0, help="最多处理行数（0=不限）")
    args = parser.parse_args()

    changed = 0
    scanned = 0
    with pg_transaction() as pg:
        business = BusinessConnection.postgres(pg)
        rows = business.execute(
            "SELECT id, tags FROM training_materials "
            "WHERE deleted_at IS NULL ORDER BY created_at"
        ).fetchall()
        for row in rows:
            if args.limit and scanned >= args.limit:
                break
            scanned += 1
            result = _rewrite(row["tags"])
            if result is None:
                continue
            normalized, original = result
            material_id = str(row["id"])
            if args.dry_run:
                print(f"WOULD_CHANGE {material_id}: {original} -> {normalized}")
            else:
                business.execute(
                    "UPDATE training_materials SET tags=%s::jsonb WHERE id=%s",
                    (json.dumps(normalized, ensure_ascii=False), material_id),
                )
                business.execute(
                    "INSERT INTO audit_logs (id, actor_user_id, action, entity_type, "
                    "entity_id, metadata_json) VALUES (%s,%s,"
                    "'training_material.tags_normalize','training_material',%s,%s)",
                    (
                        str(uuid.uuid4()),
                        None,
                        material_id,
                        json.dumps(
                            {"before": original, "after": normalized},
                            ensure_ascii=False,
                        ),
                    ),
                )
                print(f"CHANGED {material_id}: {original} -> {normalized}")
            changed += 1

    print(f"done: scanned={scanned} changed={changed} dry_run={args.dry_run}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
