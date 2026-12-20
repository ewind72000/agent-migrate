#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""agent-migrate · 适配器注册表

新增一个产品：在本目录写 `xxx.py`，在里面构造一个 `Adapter` 并调用
`registry.register(adapter)`，然后在本文件底部 import 它即可。
"""
from __future__ import annotations

from .base import Adapter, SessionSpec

_REGISTRY: dict[str, Adapter] = {}


def register(a: Adapter) -> Adapter:
    _REGISTRY[a.key] = a
    return a


def get(key: str) -> Adapter:
    if key not in _REGISTRY:
        raise KeyError(f"未知适配器：{key}（可用：{', '.join(sorted(_REGISTRY))}）")
    return _REGISTRY[key]


def all_adapters() -> dict[str, Adapter]:
    return dict(_REGISTRY)


def detect_all(overrides: dict[str, str] | None = None) -> dict[str, bool]:
    overrides = overrides or {}
    return {k: a.exists(overrides.get(k)) for k, a in _REGISTRY.items()}


# ── 内置适配器 ───────────────────────────────────────────────────
# 放在文件末尾 import，是因为适配器模块要 `from . import register`，
# 先定义 register 再导入它们，避免循环依赖。
from . import workbuddy as _wb   # noqa: E402,F401
from . import dsh as _dsh        # noqa: E402,F401
