#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""agent-migrate · 适配器基类

一个"Agent 产品"要能被本工具迁移，需要回答四个问题：

   1. 你的根目录在哪？                          → locate()
   2. 你的会话文件长什么样？                     → session_spec()
   3. 迁移时必须合并/跳过的对象有哪些？           → rules()
   4. 你运行中时，哪些路径不能写？               → lock_paths()

适配器**不做 IO**，只做"声明"。真正的读写由 stages 统一执行。
好处：加一个新目标产品 = 写一个适配器文件，不用改流水线。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class SessionSpec:
    """会话文件的组织方式声明。"""
    pattern: str               # 相对根目录的 glob，例：sessions/*/*/session.v4.jsonl.zstd
    id_from: str               # "dirname" = 取父目录名；"header" = 解压读首行
    id_prefix: str = ""        # 需要补的前缀，例 "session-"
    compressed: str = "zstd-frames"   # "zstd-frames" | "plain" | "none"
    first_frame_is_header: bool = False

    # 常见坑的显式标注（写进生成的诊断报告，避免下一个人重踩）
    size_hint_unreliable: bool = True


@dataclass
class Adapter:
    key: str
    display: str
    env_var: str                       # 例 WORKBUDDY_HOME
    default_rel: str                   # 例 ".workbuddy"
    session: SessionSpec
    rules: list = field(default_factory=list)      # list[Rule]（来自 lib.overwrite）
    lock_paths: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    # ── 定位 ─────────────────────────────────────────────────
    def locate(self, override: str | None = None) -> Path:
        import os
        if override:
            return Path(os.path.expanduser(override))
        env = os.environ.get(self.env_var)
        if env:
            return Path(os.path.expanduser(env))
        return Path(os.path.expanduser("~")) / self.default_rel

    def exists(self, override: str | None = None) -> bool:
        return self.locate(override).is_dir()

    # ── 会话 ─────────────────────────────────────────────────
    def sessions_root(self, root: Path) -> Path:
        p = self.session.pattern
        head = p.split("/")[0]
        return root / head

    def describe(self) -> str:
        lines = [f"{self.display}  ({self.key})",
                 f"  环境变量 : {self.env_var}",
                 f"  默认位置 : ~/{self.default_rel}",
                 f"  会话文件 : {self.session.pattern}",
                 f"  id 来源  : {self.session.id_from}"]
        if self.session.size_hint_unreliable:
            lines.append("  ⚠️ 文件大小不可用于推断内容量（压缩率不稳定）")
        if self.notes:
            lines.append("  注意 :")
            for n in self.notes:
                lines.append(f"    · {n}")
        return "\n".join(lines)
