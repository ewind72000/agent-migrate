#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""agent-migrate · 碰撞预检

回答一个具体问题：**这次导入会不会盖掉目标机上已有的东西？**

这个模块是被一次真实事故逼出来的。当时的情况：

  · 目标机 DSH 上已有 20 个原生会话
  · 转换器的 `--on-duplicate-sid` 只管「同一批源文件内部重名」
  · 它**从不检查目标机上已经存在什么**
  · 写入是 `open(path, "wb")` —— 覆盖、无备份
  · 结论：11 个会话会被静默覆盖

更糟的是我最初给出的解释是错的：我说"撞车只可能来自以前导入过一次"，
实际那些是 DSH 自己生成的原生会话 —— 因为 DSH 的 session id 是**全局**的，
workspace 目录只是索引，同一个 id 可能出现在多个 workspace 子目录下。
所以"按目录名扫"会命中，而"按 workspace 过滤扫"会漏。

## 结论：碰撞检查必须在写入前、按 id 全集做

不按 workspace 过滤、不看修改时间、不猜来历 —— 只做集合交集。
命中了就停，让人判断。
"""
from __future__ import annotations

from pathlib import Path

from . import sessionlog


def scan_target_sessions(target_root: str | Path) -> dict[str, dict]:
    """目标机已有会话：{sid: {workspace_dir, path, size, events}}。

    刻意**不**按 workspace 过滤：DSH 的 sid 全局唯一，同一 sid 可能被登记在
    多个 workspace 目录下。只认一个就会漏判。
    """
    out: dict[str, dict] = {}
    for rec in sessionlog.scan_sessions(target_root):
        out[rec["sid"]] = rec
    return out


def to_dsh_id(sid: str) -> str:
    """源 id → DSH 会话 id。

    转换器的规则是：不以 `session-` 开头就加上。
    ⚠️ 这条规则必须与转换器**完全一致**，否则碰撞检查会算空 —— 那不是"没撞车"，
       是"用错钥匙开的锁"。
    """
    s = str(sid)
    return s if s.startswith("session-") else f"session-{s}"


def warn_on_id_mismatch(source_ids: set[str], target_ids: set[str],
                        sample_rule) -> str | None:
    """给一个"口径对不上"的提示。

    如果两边都非空但交集为空，值得警惕：可能是 id 归一化规则不一致。
    返回提示文本，没有异常返回 None。
    """
    if source_ids and target_ids and not (source_ids & target_ids):
        return (f"源 {len(source_ids)} 个 id 与目标 {len(target_ids)} 个 id 零交集。"
                f"这不一定是好事 —— 若两边都用了 `{sample_rule}` 规则，"
                f"零交集也可能是归一化没对齐。请人工抽查 1 个源 id 在目标里搜一遍。")
    return None


def check(*, source_ids: set[str], target_root: str | Path) -> dict:
    """执行碰撞检查。

    返回：
        {"target_total": int, "collisions": [sid...], "notes": [str...], "ok": bool}
    """
    have = scan_target_sessions(target_root)
    hit = sorted(source_ids & set(have))
    notes: list[str] = []
    msg = warn_on_id_mismatch(source_ids, set(have), "session- 前缀")
    if msg:
        notes.append(msg)
    return {
        "target_total": len(have),
        "source_total": len(source_ids),
        "collisions": hit,
        "sample": {s: have[s] for s in hit[:20]},
        "notes": notes,
        "ok": not hit,
    }
