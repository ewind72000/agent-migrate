#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""agent-migrate · 会话日志读取（多帧压缩流）

**这个文件存在的唯一原因，是一次会毁数据的误读。**

## 背景：为什么会话文件是多帧的

DSH（DeepSeek Harness）把会话存成「流式 zstd 多帧」的 JSONL：

    帧 0：恰好一行 session header
    帧 1..N：事件行

这是**写端的硬约束**：读取方 `isHeaderLine` 只解第一帧，要求解压结果恰好是
一行 header，多一个字节就判定整个日志 corrupt 并**静默丢弃会话**。

## 坑：读端必须跨帧聚合

一个很自然的写法是：

    raw = zstd.ZstdDecompressor().decompressobj().decompress(file_bytes)

它**只返回第一段**。对多帧文件，拿到的就是那 263 字节的 header 行 ——
后面的 34 MB 事件全部没读出来。于是：

  · 9,657,903 B 的会话被读成「只有 1 行」
  · 据此判断「这是个空壳，可以覆盖」
  · 覆盖 = 真的删掉 7,431 条事件的历史

这个误判**不会报错**，也不会有任何警告。它是一个"看起来完全正常"的错误答案。

## 正确做法

`stream_reader()` 会解到流的结束，自动跨帧聚合。本模块所有读取都走它。

## 顺带一条：不要用文件大小推断内容量

同样是 46 KB，可能是 89 条事件，也可能是 1 条 —— zstd 对重复的零填充
压缩率极高，文件大小和内容量没有稳定关系。要判断"有没有内容"，只能解压后
数行数。
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Iterator

try:
    import zstandard as zstd
except ImportError:  # pragma: no cover
    zstd = None


def _require_zstd():
    if zstd is None:
        raise RuntimeError(
            "缺依赖 zstandard。安装：pip install zstandard"
        )


def read_all(path: str | Path) -> bytes:
    """读出解压后的**全部**字节（跨所有帧）。"""
    _require_zstd()
    with open(path, "rb") as f:
        dctx = zstd.ZstdDecompressor()
        with dctx.stream_reader(f) as r:
            return r.read()


def read_header(path: str | Path) -> dict | None:
    """只读 header（第一行）。读不懂返回 None。"""
    try:
        raw = read_all(path)
    except Exception:
        return None
    for line in raw.decode("utf-8", "replace").splitlines():
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except Exception:
            return None
        if obj.get("type") == "session":
            return obj
        return None
    return None


def count_events(path: str | Path) -> int:
    """事件行数（不含 header）。

    🔴 想判断"会话是不是空的"，只能用这个函数，不能用 `stat().st_size`。
    """
    try:
        raw = read_all(path)
    except Exception:
        return -1
    n = 0
    for line in raw.decode("utf-8", "replace").splitlines():
        if not line.strip():
            continue
        n += 1
    if n and n > 0:
        # 第一行是 header，不计入事件
        try:
            first = json.loads(raw.decode("utf-8", "replace").splitlines()[0])
            if first.get("type") == "session":
                n -= 1
        except Exception:
            pass
    return max(n, 0)


def iter_events(path: str | Path) -> Iterator[dict]:
    """逐条产出事件（跳过 header 与坏行）。"""
    raw = read_all(path)
    for line in raw.decode("utf-8", "replace").splitlines():
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except Exception:
            continue
        if obj.get("type") == "session":
            continue
        yield obj


def scan_sessions(sessions_root: str | Path) -> list[dict]:
    """扫一个 sessions 根目录，返回 [{sid, workspace_dir, path, size, events}]。

    结构假定：`<root>/<编码后的 cwd>/<session-id>/session.v4.jsonl.zstd`
    这是 DSH 的组织方式；其他 Agent 如有不同层级，用 adapters 里的适配器。
    """
    root = Path(sessions_root)
    out: list[dict] = []
    if not root.is_dir():
        return out
    for ws in root.iterdir():
        if not ws.is_dir():
            continue
        for sd in ws.iterdir():
            if not sd.is_dir():
                continue
            f = sd / "session.v4.jsonl.zstd"
            if not f.is_file():
                continue
            try:
                size = f.stat().st_size
            except OSError:
                size = -1
            out.append({
                "sid": sd.name,
                "workspace_dir": ws.name,
                "path": f,
                "size": size,
                "events": count_events(f),
            })
    return out
