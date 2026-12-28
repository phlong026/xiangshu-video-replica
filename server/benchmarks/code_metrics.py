"""代码量静态基线（PERF-BASELINE-20261225）。

只读统计，用来回答「代码到底有多少、在哪、有多少可能是死的」：

1. 分类行数：按目录 × 角色（生产 / 测试 / 生成物 / 第三方 / 迁移）统计物理行、
   空行、注释行、代码行；
2. Python 函数规模分布与最大的函数；
3. 服务端死代码候选（AST + 全仓名字引用）：排除路由处理函数、带装饰器的
   入口后，模块顶层函数/类里在 ``app/`` 内零引用的，再区分「仅测试引用」与
   「任何地方都不引用」；
4. 已退役的 SQLite 双真源残留（``is_postgres`` 分支等）；
5. 前端导出符号中没有被任何非测试文件导入的。

结果是**候选清单**而不是结论：名字匹配分不清同名异义，也看不到字符串拼出来的
引用。真正能删多少要靠「删掉 → 跑测试 → mypy/ruff」验证。

用法（仓库根目录）::

    python server/benchmarks/code_metrics.py --out server/benchmarks/results/code-metrics.json
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import sys
import tokenize
from collections import defaultdict
from io import BytesIO
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
SERVER = ROOT / "server"
CLIENT = ROOT / "client"

ROUTE_DECORATOR = re.compile(
    r"^(router|app|admin_router|[a-z_]+_router)\.(get|post|put|patch|delete)$"
)


def classify(path: Path) -> str | None:
    """返回角色标签；None 表示不纳入统计（依赖、构建产物、文档）。"""
    parts = path.parts
    name = path.name
    if name.endswith((".py",)):
        if "publishers" in parts and "vendor" in parts:
            return "server/vendor"
        if "migrations" in parts:
            return "server/migrations"
        if "tests" in parts:
            return "server/test"
        if "benchmarks" in parts:
            return "server/bench"
        if "scripts" in parts:
            return "server/scripts"
        return "server/app"
    if name.endswith((".ts", ".tsx")):
        if "generated" in parts:
            return "client/generated"
        if name.endswith((".test.ts", ".test.tsx")) or "test" in parts:
            return "client/test"
        if "e2e" in parts:
            return "e2e"
        if "src" in parts:
            return "client/app"
        return "scripts-ts"
    if name.endswith(".css"):
        return "client/css"
    if name.endswith(".rs"):
        return "tauri"
    if name.endswith((".sh", ".ps1", ".service", ".timer", ".conf", ".yaml", ".yml")):
        return "deploy/scripts"
    return None


def python_lines(path: Path) -> tuple[int, int, int]:
    """(物理行, 空行, 注释行)——按 token 判定，避免把文档字符串里的文字算成注释。"""
    physical = blank = comment = 0
    with path.open("rb") as handle:
        for line in handle:
            physical += 1
            text = line.strip()
            if not text:
                blank += 1
                continue
            try:
                tokens = list(
                    tokenize.tokenize(
                        BytesIO(line if line.endswith(b"\n") else line + b"\n").readline
                    )
                )
            except (tokenize.TokenError, SyntaxError, IndentationError):
                tokens = []
            meaningful = [
                t
                for t in tokens
                if t.type
                not in {
                    tokenize.NEWLINE,
                    tokenize.NL,
                    tokenize.ENDMARKER,
                    tokenize.INDENT,
                    tokenize.DEDENT,
                    tokenize.ENCODING,
                }
            ]
            if meaningful and all(t.type == tokenize.COMMENT for t in meaningful):
                comment += 1
    return physical, blank, comment


def other_lines(path: Path) -> tuple[int, int, int]:
    physical = blank = comment = 0
    in_block = False
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        physical += 1
        text = raw.strip()
        if not text:
            blank += 1
            continue
        if in_block:
            comment += 1
            if "*/" in text:
                in_block = False
            continue
        if text.startswith("//") or text.startswith("/*"):
            comment += 1
            if text.startswith("/*") and "*/" not in text:
                in_block = True
    return physical, blank, comment


def collect(root: Path) -> dict[str, dict[str, int]]:
    totals: dict[str, dict[str, int]] = defaultdict(
        lambda: {"files": 0, "physical": 0, "blank": 0, "comment": 0, "code": 0}
    )
    skip = {
        "node_modules",
        ".venv",
        "target",
        "dist",
        "build",
        ".git",
        "__pycache__",
        "output",
        "test-results",
    }
    for path in root.rglob("*"):
        if not path.is_file() or skip & set(path.parts):
            continue
        role = classify(path.relative_to(root))
        if role is None:
            continue
        if path.suffix == ".py":
            physical, blank, comment = python_lines(path)
        else:
            physical, blank, comment = other_lines(path)
        bucket = totals[role]
        bucket["files"] += 1
        bucket["physical"] += physical
        bucket["blank"] += blank
        bucket["comment"] += comment
        bucket["code"] += physical - blank - comment
    return dict(totals)


# --------------------------------------------------------------------------- Python AST


def _module_files() -> list[Path]:
    return sorted(
        path
        for path in (SERVER / "app").rglob("*.py")
        if "vendor" not in path.parts and "__pycache__" not in path.parts
    )


_IDENTIFIER_IN_TEXT = re.compile(r"[A-Za-z_]\w*")


def _all_identifier_uses(files: list[Path]) -> dict[str, int]:
    """这批文件里每个名字被「引用」的总次数（不含 def/class 声明本身）。

    名字节点、属性访问、以及字符串里出现的标识符（``monkeypatch.setattr`` 的
    点分路径、路由注册表）都算一次；声明语句的名字字段不是 Name 节点，天然不计。
    """
    uses: dict[str, int] = defaultdict(int)

    def visit(node: ast.AST) -> None:
        if isinstance(node, ast.Name):
            uses[node.id] += 1
        elif isinstance(node, ast.Attribute):
            uses[node.attr] += 1
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            for name in _IDENTIFIER_IN_TEXT.findall(node.value):
                uses[name] += 1
        for child in ast.iter_child_nodes(node):
            visit(child)

    for path in files:
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except SyntaxError:
            continue
        visit(tree)
    return dict(uses)


def python_shape() -> dict[str, Any]:
    functions: list[tuple[int, str, str, int]] = []
    for path in _module_files():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                length = (node.end_lineno or node.lineno) - node.lineno + 1
                functions.append(
                    (length, path.relative_to(SERVER).as_posix(), node.name, node.lineno)
                )
    functions.sort(reverse=True)
    lengths = sorted(item[0] for item in functions)
    return {
        "modules": len(_module_files()),
        "functions": len(functions),
        "function_lines_total": sum(lengths),
        "functions_over_100_lines": sum(1 for length in lengths if length > 100),
        "functions_over_200_lines": sum(1 for length in lengths if length > 200),
        "lines_in_functions_over_100": sum(length for length in lengths if length > 100),
        "largest": [
            {"lines": length, "file": file, "function": name, "line": line}
            for length, file, name, line in functions[:25]
        ],
    }


def dead_candidates() -> dict[str, Any]:
    app_files = _module_files()
    other_files = sorted(
        path
        for base in (SERVER / "tests", SERVER / "scripts", ROOT / "scripts")
        for path in base.rglob("*.py")
        if "__pycache__" not in path.parts
    )
    app_uses = _all_identifier_uses(app_files)
    other_uses = _all_identifier_uses(other_files)

    def _is_entry(node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef) -> bool:
        for decorator in node.decorator_list:
            text = ast.unparse(decorator)
            if (
                ROUTE_DECORATOR.search(text.split("(")[0].strip())
                or "router" in text
                or "app." in text
            ):
                return True
        return False

    candidates: list[dict[str, Any]] = []
    for path in app_files:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in tree.body:
            if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
                continue
            if _is_entry(node) or node.name.startswith("__"):
                continue
            if node.name in {"main"}:
                continue
            if app_uses.get(node.name, 0) > 0:
                continue
            length = (node.end_lineno or node.lineno) - node.lineno + 1
            candidates.append(
                {
                    "file": path.relative_to(SERVER).as_posix(),
                    "name": node.name,
                    "kind": "class" if isinstance(node, ast.ClassDef) else "function",
                    "line": node.lineno,
                    "lines": length,
                    "referenced_outside_app": other_uses.get(node.name, 0) > 0,
                }
            )
    only_tests = [item for item in candidates if item["referenced_outside_app"]]
    nowhere = [item for item in candidates if not item["referenced_outside_app"]]
    return {
        "zero_reference_in_app": len(candidates),
        "zero_reference_in_app_lines": sum(item["lines"] for item in candidates),
        "referenced_only_from_tests_or_scripts": len(only_tests),
        "referenced_only_from_tests_or_scripts_lines": sum(item["lines"] for item in only_tests),
        "referenced_nowhere": len(nowhere),
        "referenced_nowhere_lines": sum(item["lines"] for item in nowhere),
        "largest": sorted(candidates, key=lambda item: -item["lines"])[:40],
    }


def sqlite_residue() -> dict[str, Any]:
    patterns = {
        "is_postgres": re.compile(r"\bis_postgres\b"),
        "DatabaseMode.SQLITE": re.compile(r"DatabaseMode\.SQLITE"),
        "sqlite (any)": re.compile(r"sqlite", re.IGNORECASE),
        "conn.row_factory / dict rows fallback": re.compile(
            r"\b(_named_row_factory|row_factory)\b"
        ),
    }
    hits: dict[str, dict[str, int]] = {key: {} for key in patterns}
    for path in _module_files():
        text = path.read_text(encoding="utf-8")
        for key, pattern in patterns.items():
            count = len(pattern.findall(text))
            if count:
                hits[key][path.relative_to(SERVER).as_posix()] = count
    return {
        key: {
            "total": sum(files.values()),
            "files": len(files),
            "top": dict(sorted(files.items(), key=lambda kv: -kv[1])[:8]),
        }
        for key, files in hits.items()
    }


# --------------------------------------------------------------------------- TypeScript

EXPORT = re.compile(
    r"^export\s+(?:async\s+)?(?:function|const|class|type|interface|enum)\s+([A-Za-z_$][\w$]*)",
    re.M,
)


TS_IDENTIFIER = re.compile(r"[A-Za-z_$][\w$]*")


def _word_occurrences(files: list[Path]) -> dict[str, int]:
    counter: dict[str, int] = defaultdict(int)
    for path in files:
        text = path.read_text(encoding="utf-8", errors="replace")
        for name in TS_IDENTIFIER.findall(text):
            counter[name] += 1
    return dict(counter)


def client_exports() -> dict[str, Any]:
    source_files = sorted(
        path
        for path in (CLIENT / "src").rglob("*")
        if path.suffix in {".ts", ".tsx"} and "generated" not in path.parts
    )
    is_test = lambda path: path.name.endswith((".test.ts", ".test.tsx")) or "test" in path.parts  # noqa: E731
    app_files = [path for path in source_files if not is_test(path)]
    test_files = [path for path in source_files if is_test(path)]
    app_counts = _word_occurrences(app_files)
    test_counts = _word_occurrences(test_files)
    unused: list[dict[str, Any]] = []
    exported = 0
    for path in app_files:
        text = path.read_text(encoding="utf-8", errors="replace")
        for match in EXPORT.finditer(text):
            exported += 1
            name = match.group(1)
            # 声明行本身占 1 次；非测试代码里再没出现即「导出但没人用」。
            if app_counts.get(name, 0) > 1:
                continue
            line = text.count("\n", 0, match.start()) + 1
            unused.append(
                {
                    "file": path.relative_to(CLIENT).as_posix(),
                    "name": name,
                    "line": line,
                    "used_by_tests": test_counts.get(name, 0) > 0,
                }
            )
    return {
        "exported_symbols": exported,
        "never_referenced_again": len(unused),
        "of_which_used_by_tests": sum(1 for item in unused if item["used_by_tests"]),
        "items": unused,
    }


# --------------------------------------------------------------------------- main


def main() -> None:
    parser = argparse.ArgumentParser(description="代码量静态基线")
    parser.add_argument("--out", type=Path, default=None)
    args = parser.parse_args()

    lines = collect(ROOT)
    result = {
        "lines_by_role": lines,
        "python_shape": python_shape(),
        "dead_candidates": dead_candidates(),
        "sqlite_residue": sqlite_residue(),
        "client_exports": client_exports(),
    }
    print("== 行数（按角色）==", flush=True)
    print(f"{'role':<22}{'files':>7}{'physical':>10}{'code':>10}{'comment':>9}{'blank':>8}")
    for role, bucket in sorted(lines.items(), key=lambda kv: -kv[1]["physical"]):
        print(
            f"{role:<22}{bucket['files']:>7}{bucket['physical']:>10}{bucket['code']:>10}"
            f"{bucket['comment']:>9}{bucket['blank']:>8}"
        )
    shape = result["python_shape"]
    print(
        f"\n== Python（server/app）== 模块 {shape['modules']}，函数 {shape['functions']}，"
        f">100 行函数 {shape['functions_over_100_lines']} 个"
        f"（共 {shape['lines_in_functions_over_100']} 行），"
        f">200 行 {shape['functions_over_200_lines']} 个",
        flush=True,
    )
    dead = result["dead_candidates"]
    print(
        f"\n== 服务端零引用候选 == app 内零引用 {dead['zero_reference_in_app']} 个 / "
        f"{dead['zero_reference_in_app_lines']} 行；其中仅测试或脚本引用 "
        f"{dead['referenced_only_from_tests_or_scripts']} 个 / "
        f"{dead['referenced_only_from_tests_or_scripts_lines']} 行；哪里都不引用 "
        f"{dead['referenced_nowhere']} 个 / {dead['referenced_nowhere_lines']} 行",
        flush=True,
    )
    residue = result["sqlite_residue"]
    print("\n== SQLite 双真源残留 ==", flush=True)
    for key, item in residue.items():
        print(f"  {key:<36} {item['total']:>5} 处 / {item['files']} 个文件")
    exports = result["client_exports"]
    print(
        f"\n== 前端导出符号 == 共 {exports['exported_symbols']} 个，非测试代码里再未出现 "
        f"{exports['never_referenced_again']} 个"
        f"（其中 {exports['of_which_used_by_tests']} 个被测试引用）",
        flush=True,
    )
    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(
            json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    main()
