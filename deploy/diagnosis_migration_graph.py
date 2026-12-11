"""从实际 Alembic 图验证发布路径；未知诊断后继保持关闭。"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

M1 = "20261208T1100_account_diagnosis_jobs"
M2 = "20261208T1200_diagnosis_profile_corrections"
BRIDGE = "01440b81a30534985f2f8b59a887d355dde03932"


def read_graph(server: str) -> dict[str, Any]:
    from alembic.script import ScriptDirectory

    script = ScriptDirectory(str(Path(server) / "migrations"))
    heads = script.get_heads()
    if len(heads) != 1:
        raise ValueError("迁移图必须具有唯一头")
    parents: dict[str, list[str]] = {}
    for revision in script.walk_revisions():
        edges = []
        for group in (revision.down_revision, revision.dependencies):
            for edge in (
                () if group is None else (group,) if isinstance(group, str) else group
            ):
                resolved = script.get_revision(edge)
                if resolved is None:
                    raise ValueError("迁移父节点不存在")
                edges.append(resolved.revision)
        parents[revision.revision] = sorted(set(edges))
    return {"head": heads[0], "parents": parents}


def ancestors(graph: dict[str, Any], head: str) -> set[str]:
    parents = graph["parents"]
    if head not in parents:
        raise ValueError("版本不在迁移图中")
    found: set[str] = set()
    active: set[str] = set()

    def visit(revision: str) -> None:
        if revision in active:
            raise ValueError("迁移图存在循环")
        if revision in found:
            return
        if revision not in parents:
            raise ValueError("迁移父节点不存在")
        active.add(revision)
        for parent in parents[revision]:
            visit(parent)
        active.remove(revision)
        found.add(revision)

    visit(head)
    if found != set(parents):
        raise ValueError("迁移图包含不可达节点")
    return found


def check_graphs(
    target: dict[str, Any],
    running: dict[str, Any],
    target_head: str,
    running_head: str,
    release: str,
) -> None:
    if target["head"] != target_head or running["head"] != running_head:
        raise ValueError("镜像或目标迁移头与实际图不一致")
    target_ancestors = ancestors(target, target_head)
    running_ancestors = ancestors(running, running_head)
    for revision in target_ancestors & running_ancestors:
        if target["parents"][revision] != running["parents"][revision]:
            raise ValueError("同一迁移的父关系不一致")
    for head, nodes in (
        (target_head, target_ancestors),
        (running_head, running_ancestors),
    ):
        if M1 in nodes and head not in (M1, M2):
            raise ValueError("诊断后继缺少经评审的发布路线及兼容桥")
        if head == M2 and M1 not in nodes:
            raise ValueError("M2 迁移图缺少 M1 祖先")
    retained_bridge = release == BRIDGE and target_head == M1 and running_head == M2
    if not retained_bridge and running_head not in target_ancestors:
        raise ValueError("运行中迁移头不是目标的祖先")


def main() -> int:
    try:
        if len(sys.argv) == 3 and sys.argv[1] == "graph":
            print(
                json.dumps(
                    read_graph(sys.argv[2]), sort_keys=True, separators=(",", ":")
                )
            )
        elif len(sys.argv) == 5 and sys.argv[1] == "check":
            target, running = (json.loads(sys.stdin.readline()) for _ in range(2))
            check_graphs(target, running, *sys.argv[2:])
        else:
            raise ValueError("参数无效")
    except (KeyError, TypeError, ValueError, ImportError) as exc:
        print(f"PRECHECK_FAILED: 迁移图校验失败: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
