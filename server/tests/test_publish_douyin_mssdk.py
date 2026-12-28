"""抖音 publisher 的包内导入合同与 mssdk 换票回归；不访问网络、不启动 Node。"""

from __future__ import annotations

import ast
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app.publishers.vendor.douyin_publisher import http_client, sign_params

_PACKAGE_DIR = Path(sign_params.__file__).resolve().parent
_SIBLING_MODULES = {path.stem for path in _PACKAGE_DIR.glob("*.py")}


def test_fetch_ms_token_from_mssdk_resolves_http_post_inside_package(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """mssdk 换票必须经包内相对导入取到 http_post。

    生产上这一行曾写成 ``from http_client import http_post``：包是按
    ``app.publishers.vendor.douyin_publisher`` 导入的，顶层没有 http_client，
    换票直接抛 ModuleNotFoundError，抖音登录态校验与发布全线失败。
    """
    calls: list[str] = []

    def fake_http_post(url: str, **_kwargs: Any) -> SimpleNamespace:
        calls.append(url)
        return SimpleNamespace(headers={"x-ms-token": "t" * 64}, cookies={})

    monkeypatch.setattr(sign_params, "harvest_mssdk_strdata", lambda: {"a": 1})
    monkeypatch.setattr(http_client, "http_post", fake_http_post)

    token = sign_params.fetch_ms_token_from_mssdk(auto_harvest=True)

    assert token == "t" * 64
    assert calls == [sign_params.MSSDK_TOKEN_URL]


def test_vendor_package_never_imports_siblings_by_absolute_name() -> None:
    """同一类错误不允许在包内其他模块重演：兄弟模块只能相对导入。"""
    offenders: list[str] = []
    for path in sorted(_PACKAGE_DIR.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.ImportFrom) or node.level:
                continue
            root = (node.module or "").split(".")[0]
            if root in _SIBLING_MODULES:
                offenders.append(f"{path.name}:{node.lineno} from {node.module} import …")
    assert not offenders, "包内模块必须相对导入：\n" + "\n".join(offenders)
