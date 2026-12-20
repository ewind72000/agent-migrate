#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""agent-migrate · 覆盖策略矩阵

迁移工具最危险的从来不是"导入失败"，而是"导入成功但覆盖了什么"。
失败会报错，覆盖不会。

本模块把每个对象的默认行为**显式登记**，供：
  · 预检阶段打印给人看
  · 写入阶段断言实际行为与登记一致
  · 文档与代码共用同一份事实（避免文档说"不覆盖"、代码在覆盖）

## 已实测的两个反例（都是真实踩过的）

1. WorkBuddy 侧 `MEMORY.md` 是 **append**（追加），不是覆盖也不是跳过。
   用户以为"我的记忆不会被改"，实际是被追加了一段。
2. DSH 侧会话文件是 `open(path, "wb")` —— **裸覆盖，无备份、无询问**。
   而同一套迁移里 WorkBuddy 侧会话文件是 skip-if-exists。
   **同一个概念在两个阶段行为完全相反**，只读其中一个阶段的代码会得出错误结论。
"""
from __future__ import annotations

from dataclasses import dataclass, field


# ── 策略枚举（字符串常量，方便打印与比对）──────────────────────
SKIP_IF_EXISTS = "skip-if-exists"        # 目标有就不动
OVERWRITE = "overwrite"                  # 直接覆盖（危险）
OVERWRITE_BACKUP = "overwrite+backup"    # 覆盖前先备份
MERGE_IGNORE = "merge-ignore"            # 行级合并，冲突保留目标
MERGE_REPLACE = "merge-replace"          # 行级合并，冲突用源替换
APPEND = "append"                        # 追加到目标末尾
RENAME_IMPORTED = "rename-imported"      # 另存为新名字，不动原件
TARGET_WINS = "target-wins"              # 键级合并，同名键保留目标


@dataclass
class Rule:
    obj: str                 # 对象名（人读）
    pattern: str             # 匹配描述（glob 或说明）
    default: str             # 默认策略
    with_flag: str           # 带覆盖开关时的策略
    note: str = ""

    def as_row(self) -> tuple[str, str, str]:
        return (self.obj, self.default, self.with_flag)


@dataclass
class Matrix:
    name: str
    rules: list[Rule] = field(default_factory=list)
    flag: str = "--overwrite"

    def add(self, *a, **kw) -> None:
        self.rules.append(Rule(*a, **kw))

    def table(self) -> str:
        w1 = max([len("对象")] + [len(r.obj) for r in self.rules]) + 2
        w2 = max([len("默认")] + [len(r.default) for r in self.rules]) + 2
        w3 = max([len(self.flag)] + [len(r.with_flag) for r in self.rules]) + 2
        lines = [f"{'对象':<{w1}}{'默认':<{w2}}{self.flag:<{w3}}说明"]
        lines.append("-" * (w1 + w2 + w3 + 40))
        for r in self.rules:
            lines.append(f"{r.obj:<{w1}}{r.default:<{w2}}{r.with_flag:<{w3}}{r.note}")
        return "\n".join(lines)

    def get(self, obj: str) -> Rule | None:
        for r in self.rules:
            if r.obj == obj:
                return r
        return None


# ── 预置矩阵 ─────────────────────────────────────────────────────
def workbuddy_matrix() -> Matrix:
    """WorkBuddy / Claude-Code 风格（DB + 文件树 + 人格文件）的合并矩阵。

    依据：实测 import.py / db.py / fs.py 的行为。
    """
    m = Matrix("workbuddy", flag="--overwrite")
    m.add("会话文件", "projects/*/*.jsonl", SKIP_IF_EXISTS, OVERWRITE,
          "同路径已存在就跳过")
    m.add("会话元数据表", "sessions", MERGE_IGNORE, MERGE_REPLACE,
          "INSERT OR IGNORE / REPLACE")
    m.add("软删状态", "sessions.deleted_at", "snapshot+restore", "snapshot+restore",
          "覆盖模式下先快照再回填，避免软删被洗白")
    m.add("长期记忆", "MEMORY.md", APPEND, APPEND,
          "⚠️ 追加，不是跳过 —— 目标内容在前，分隔符后接源内容")
    m.add("人格文件", "SOUL/USER/IDENTITY.md", RENAME_IMPORTED, RENAME_IMPORTED,
          "写成 X.imported.md，重名递增；不动原件")
    m.add("技能目录", "skills/", SKIP_IF_EXISTS, SKIP_IF_EXISTS,
          "整目录级跳过")
    m.add("设置文件", "settings.json", TARGET_WINS, TARGET_WINS,
          "键级合并，同名键保留目标")
    m.add("MCP 配置", "mcp.json", "by-name", "by-name",
          "按 server 名合并，同名保留目标")
    m.add("定时任务", "automations", MERGE_IGNORE, MERGE_REPLACE,
          "同 id 的任务")
    return m


def dsh_matrix() -> Matrix:
    """DSH（多帧 zstd 会话文件 + workspace.json）的矩阵。

    依据：实测 wb2dsh_migrate.py 的写入路径。
    """
    m = Matrix("dsh", flag="--force-overwrite")
    m.add("会话文件", "sessions/*/*/session.v4.jsonl.zstd", OVERWRITE, OVERWRITE,
          "🔴 裸 wb 覆盖，无备份无询问；需前置撞车闸")
    m.add("投影缓存", "storages/session_projcache/sessions/*.json", OVERWRITE, OVERWRITE,
          "派生缓存，可从会话文件重建")
    m.add("工作区注册表", "storages/workspace.json", "merge-append", "merge-append",
          "追加 sessionIds，不删原有条目；含自愈逻辑")
    return m


def render_all() -> str:
    return "\n\n".join(
        f"## {m.name}\n\n```\n{m.table()}\n```" for m in (workbuddy_matrix(), dsh_matrix())
    )
