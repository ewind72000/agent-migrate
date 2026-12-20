#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""WorkBuddy / Claude-Code 风格适配器

依据：对 `~/.workbuddy` 的实际结构与 `import.py` 写入行为的实测。

会话文件是**明文 JSONL**（一行一条记录），不是压缩的 —— 与 DSH 相反。
这点很重要：不要因为"另一个产品是 zstd"就以为这个也是。
"""
from __future__ import annotations

from lib.overwrite import (
    APPEND, MERGE_IGNORE, MERGE_REPLACE, OVERWRITE, RENAME_IMPORTED,
    SKIP_IF_EXISTS, TARGET_WINS, Rule,
)
from . import register
from .base import Adapter, SessionSpec

WB = register(Adapter(
    key="workbuddy",
    display="WorkBuddy / Claude-Code 兼容结构",
    env_var="WORKBUDDY_HOME",
    default_rel=".workbuddy",
    session=SessionSpec(
        pattern="projects/*/*.jsonl",
        id_from="header",        # 首行 JSON 的 sessionId 字段
        # 🔴 实测事实：源文件里的 sessionId 是**裸 uuid**
        #    （例 '9ae18c24-6414-4098-bcb2-b438b6afedfb'），
        #    而 DSH 的会话目录名**一定带** `session-` 前缀。
        #    所以跨产品比对时必须补前缀，否则永远是"撞车 0 个"的假结论。
        id_prefix="session-",
        compressed="plain",
        first_frame_is_header=False,
        size_hint_unreliable=False,   # 明文，大小≈内容量
    ),
    rules=[
        Rule("会话文件", "projects/*/*.jsonl", SKIP_IF_EXISTS, OVERWRITE,
             "同路径已存在就跳过"),
        Rule("会话元数据表", "sessions", MERGE_IGNORE, MERGE_REPLACE,
             "INSERT OR IGNORE / REPLACE"),
        Rule("软删状态", "sessions.deleted_at", "snapshot+restore", "snapshot+restore",
             "覆盖前快照、合并后回填"),
        Rule("长期记忆", "MEMORY.md", APPEND, APPEND,
             "⚠️ 追加而非跳过：目标在前 + 分隔符 + 源内容"),
        Rule("人格文件", "SOUL/USER/IDENTITY.md", RENAME_IMPORTED, RENAME_IMPORTED,
             "写成 X.imported.md，重名递增；不动原件"),
        Rule("技能目录", "skills/", SKIP_IF_EXISTS, SKIP_IF_EXISTS, "整目录级跳过"),
        Rule("设置文件", "settings.json", TARGET_WINS, TARGET_WINS, "键级合并，目标优先"),
        Rule("MCP 配置", "mcp.json", "by-name", "by-name", "按 server 名合并，目标优先"),
        Rule("定时任务", "automations", MERGE_IGNORE, MERGE_REPLACE, "同 id 任务"),
    ],
    lock_paths=[
        "workbuddy.db", "workbuddy.db-wal", "workbuddy.db-shm",
        "projects/", "sessions/",
    ],
    notes=[
        "会话是明文 JSONL，可直接 grep；不需要解压",
        "projects 下的目录名 = 编码后的 cwd，不是产品名",
        "subagents/ 目录通常是子代理会话，迁移时一般不该计入主会话数",
    ],
))


def source_session_ids(root):
    """读出源里所有会话 id（明文 JSONL 首行）。"""
    import json
    from pathlib import Path

    out = set()
    root = Path(root)
    for f in sorted((root / "projects").glob("*/*.jsonl")):
        try:
            with f.open("r", encoding="utf-8", errors="replace") as fh:
                sid = json.loads(fh.readline()).get("sessionId")
        except Exception:
            continue
        if sid:
            s = str(sid)
            out.add(s if s.startswith("session-") else f"session-{s}")
    return out
