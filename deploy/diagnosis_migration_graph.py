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
    import warnings

    from alembic.config import Config
    from alembic.script import ScriptDirectory

    root = Path(server).resolve()
    config_path = root / "alembic.ini"
    if not config_path.is_file():
        raise ValueError("缺少 Alembic 配置")
    config = Config(str(config_path))
    location = config.get_main_option("script_location")
    if not location:
        raise ValueError("缺少迁移目录配置")
    if not Path(location).is_absolute() and ":" not in location:
        config.set_main_option("script_location", str(root / location))
    with warnings.catch_warnings():
        warnings.simplefilter("error", UserWarning)
        script = ScriptDirectory.from_config(config)
        seen: set[str] = set()
        # Alembic revision map 默认只警告重复标识；装载前明确拒绝。
        for revision in script._load_revisions():
            if revision.revision in seen:
                raise ValueError("迁移 revision 标识重复")
            seen.add(revision.revision)
        heads = script.get_heads()
        if len(heads) != 1:
            raise ValueError("迁移图必须具有唯一头")
        parents: dict[str, list[str]] = {}
        dependencies: dict[str, list[str]] = {}

        def resolve(group: str | tuple[str, ...] | None) -> list[str]:
            edges = []
            for edge in (
                () if group is None else (group,) if isinstance(group, str) else group
            ):
                resolved = script.get_revision(edge)
                if resolved is None:
                    raise ValueError("迁移边指向不存在的版本")
                edges.append(resolved.revision)
            if len(edges) != len(set(edges)):
                raise ValueError("迁移边重复")
            return sorted(edges)

        for revision in script.walk_revisions():
            parents[revision.revision] = resolve(revision.down_revision)
            dependencies[revision.revision] = resolve(revision.dependencies)
    if seen != set(parents):
        raise ValueError("迁移图包含不可达节点")
    graph = {"head": heads[0], "parents": parents, "dependencies": dependencies}
    validate_graph(graph)
    return graph


def ancestors(
    graph: dict[str, Any], head: str, *, include_dependencies: bool = False
) -> set[str]:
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
        edges = parents[revision]
        if include_dependencies:
            edges = edges + graph["dependencies"][revision]
        for parent in edges:
            visit(parent)
        active.remove(revision)
        found.add(revision)

    visit(head)
    return found


def validate_graph(graph: dict[str, Any]) -> None:
    parents, dependencies, head = graph["parents"], graph["dependencies"], graph["head"]
    if not isinstance(parents, dict) or not isinstance(dependencies, dict):
        raise TypeError("迁移图格式无效")
    if set(parents) != set(dependencies) or not isinstance(head, str):
        raise ValueError("迁移节点与依赖不一致")
    for revision in parents:
        if not isinstance(revision, str) or not revision:
            raise ValueError("迁移 revision 标识无效")
        for edges in (parents[revision], dependencies[revision]):
            if not isinstance(edges, list) or any(
                not isinstance(edge, str) for edge in edges
            ):
                raise ValueError("迁移边格式无效")
            if edges != sorted(set(edges)):
                raise ValueError("迁移边未规范化")
    if ancestors(graph, head, include_dependencies=True) != set(parents):
        raise ValueError("迁移图包含不可达节点")


def check_graphs(
    target: dict[str, Any],
    running: dict[str, Any],
    target_head: str,
    running_head: str,
    release: str,
) -> None:
    if target["head"] != target_head or running["head"] != running_head:
        raise ValueError("镜像或目标迁移头与实际图不一致")
    validate_graph(target)
    validate_graph(running)
    target_ancestors = ancestors(target, target_head)
    running_ancestors = ancestors(running, running_head)
    for revision in target["parents"].keys() & running["parents"].keys():
        if target["parents"][revision] != running["parents"][revision]:
            raise ValueError("同一迁移的父关系不一致")
        if target["dependencies"][revision] != running["dependencies"][revision]:
            raise ValueError("同一迁移的依赖关系不一致")
    for head, nodes, graph in (
        (target_head, target_ancestors, target),
        (running_head, running_ancestors, running),
    ):
        # 依赖边引入的诊断节点也不能走普通发布，但不能冒充父链祖先。
        if M1 in graph["parents"] and head not in (M1, M2):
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
    except Exception as exc:  # noqa: BLE001 -- 发布预检遇到任何图加载异常都必须关闭。
        print(f"PRECHECK_FAILED: 迁移图校验失败: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
