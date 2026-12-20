#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""DSH（DeepSeek Harness）适配器

依据：对 `~/.dsh` 的实际逆向与 `wb2dsh_migrate.py` 的写入行为实测。

## 结构

    ~/.dsh/
      sessions/<编码后的cwd>/session-<uuid>/session.v4.jsonl.zstd
      storages/workspace.json          ← 工作区注册表
      storages/session_projcache/sessions/<sid>.json   ← 派生投影缓存
      attachments/ profiles/ bot/ dsh-market/ ...

## 三个必须知道的硬约束

1. **帧切分**：zstd 第一帧必须恰好只装一行 header。多一个字节，
   DSH 的 `isHeaderLine` 就判整条会话 corrupt 并**静默丢弃**。
2. **跨帧读取**：读的时候必须 `stream_reader()` 聚合全部帧。
   用 `decompressobj().decompress()` 只拿到第一帧 = 只能看到 header。
   （这个坑真的害过一次，见 lib/sessionlog.py 的文档）
3. **sid 是全局的**：同一个 session id 可能被登记在多个 workspace 子目录下。
   碰撞检查必须扫全部子目录，不能按 workspace 过滤。

## 文件大小不可信

同一个产品里，46 KB 可能是 89 条事件也可能是 1 条 —— zstd 对重复零填充
压缩率极高。**判断"有没有内容"只能解压数行数。**
"""
from __future__ import annotations

from lib.overwrite import OVERWRITE, Rule
from . import register
from .base import Adapter, SessionSpec

DSH = register(Adapter(
    key="dsh",
    display="DSH / DeepSeek Harness",
    env_var="DSH_HOME",
    default_rel=".dsh",
    session=SessionSpec(
        pattern="sessions/*/*/session.v4.jsonl.zstd",
        id_from="dirname",
        id_prefix="session-",
        compressed="zstd-frames",
        first_frame_is_header=True,
        size_hint_unreliable=True,
    ),
    rules=[
        Rule("会话文件", "sessions/*/*/session.v4.jsonl.zstd", OVERWRITE, OVERWRITE,
             "🔴 裸 wb 覆盖，无备份无询问 —— 必须前置碰撞闸"),
        Rule("投影缓存", "storages/session_projcache/sessions/*.json", OVERWRITE, OVERWRITE,
             "派生缓存，可从会话文件重建，覆盖无害"),
        Rule("工作区注册表", "storages/workspace.json", "merge-append", "merge-append",
             "追加 sessionIds，不删原有条目"),
    ],
    lock_paths=["sessions/", "storages/workspace.json"],
    notes=[
        "会话是流式 zstd 多帧，第一帧只有一行 header",
        "读必须用 stream_reader() 跨帧聚合，否则只能读到 header",
        "会话 id 全局唯一，可能被登记在多个 workspace 目录下",
        "文件大小不能用来判断内容量",
    ],
))


def target_session_ids(root):
    """扫目标机已有会话 id（全部 workspace 子目录，不按 workspace 过滤）。"""
    from pathlib import Path

    from lib import sessionlog
    return {r["sid"] for r in sessionlog.scan_sessions(Path(root) / "sessions")}
