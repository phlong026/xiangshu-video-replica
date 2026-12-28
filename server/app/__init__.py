"""Video replica API package."""

import sys

# GHSA-rr9w-vmjp-9cg9 尚无修复版。业务仅需图像编解码和尺寸读取，
# 在 API 与 Worker 首次加载应用时禁用可选算术模块，升级后随回归一起移除。
for _module in ("PIL.ImageMath", "PIL._imagingmath"):
    if sys.modules.get(_module) is not None:
        raise RuntimeError(f"Unsupported Pillow module already loaded: {_module}")
    sys.modules[_module] = None  # type: ignore[assignment]
