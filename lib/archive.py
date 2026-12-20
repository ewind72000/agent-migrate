#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""agent-migrate · 归档工具

只做两件事：列清单、安全解压。刻意**不做**"整包解压到目标"——那会把大包
的失败变成不可诊断的黑盒。迁移的每一层都要能单独核对。
"""
from __future__ import annotations

import hashlib
import os
import zipfile
from pathlib import Path
from typing import Callable


def sha256_file(p: str | Path, chunk: int = 1 << 20) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        while True:
            b = f.read(chunk)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def zip_members(p: str | Path) -> list[zipfile.ZipInfo]:
    with zipfile.ZipFile(p) as z:
        return z.infolist()


def zip_unique_names(p: str | Path) -> tuple[list[str], int]:
    """返回 (去重后的文件名列表, 重名条目数)。

    🔴 重名不是坏包。实测过一个 workspace 包有 14,949 个重名条目（CRC 全同），
       59,568 条记录去重后是 44,619 个唯一文件。直接按条目数报"文件数"会虚高，
       验收口径就错了。这里把两个数分开返回。
    """
    names = [i.filename for i in zip_members(p)]
    uniq = sorted(set(names))
    return uniq, len(names) - len(uniq)


def safe_extract(p: str | Path, dst: str | Path,
                 on_progress: Callable[[int, int], None] | None = None,
                 every: int = 5000) -> int:
    """解压到 dst，返回写出文件数。

    顺序解压 + 定期回调心跳。大包（十几万文件）必须有心跳，否则上层无法区分
    "在慢慢跑"和"已经卡死"。

    安全：拒绝绝对路径与 `..` 穿越，避免恶意 zip 写到目录外。
    """
    dst = Path(dst)
    dst.mkdir(parents=True, exist_ok=True)
    total = len(zip_members(p))
    n = 0
    with zipfile.ZipFile(p) as z:
        for i, info in enumerate(z.infolist(), 1):
            name = info.filename
            if name.endswith("/"):
                continue
            # 目录穿越防护
            parts = Path(name.replace("\\", "/")).parts
            if name.startswith("/") or any(x == ".." for x in parts):
                continue
            out = dst.joinpath(*parts)
            out.parent.mkdir(parents=True, exist_ok=True)
            with z.open(info) as src, open(out, "wb") as fh:
                while True:
                    b = src.read(1 << 20)
                    if not b:
                        break
                    fh.write(b)
            n += 1
            if on_progress and (n % every == 0 or i == total):
                on_progress(n, total)
    return n


def iter_zip_bytes(p: str | Path, names: list[str]):
    """按名字集合读出内容（只读流式，不落盘）。"""
    with zipfile.ZipFile(p) as z:
        have = set(z.namelist())
        for nm in names:
            if nm in have:
                yield nm, z.read(nm)
