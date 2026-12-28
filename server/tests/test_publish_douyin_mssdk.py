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
    """同一类错误不允许在包内其他模块重演：兄弟模块只能相对导入。

    以文件名判定兄弟模块；若将来出现同名的标准库/第三方依赖，在这里加精确豁免，
    而不是放松守卫。``import x`` 与 ``from x import y`` 两种形式都要查。
    """
    offenders: list[str] = []
    for path in sorted(_PACKAGE_DIR.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                roots = [alias.name.split(".")[0] for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and not node.level:
                roots = [(node.module or "").split(".")[0]]
            else:
                continue
            for root in roots:
                if root in _SIBLING_MODULES:
                    offenders.append(f"{path.name}:{node.lineno} {root} import（必须相对导入）")
    assert not offenders, "包内模块必须相对导入：\n" + "\n".join(offenders)
