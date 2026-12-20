#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""agent-migrate · 路径工具

跨平台（Windows / Linux / macOS / fnOS）的路径归一化与 POSIX 拼接。

🔴 这里手写 `posix_join` 而不是用 `pathlib`，是因为踩过一次：
   在 Windows 上 `Path("/vol1/ws") / "a"` 得到 `\\vol1\\ws\\a` —— pathlib 会因为
   当前平台是 Windows 而把它当 Windows 路径。迁移目标路径（NAS / 远端）必须
   保持 POSIX 风格，不能被本机平台污染。
"""
from __future__ import annotations

import os
import shutil
from pathlib import Path


def posix_join(base: str, *parts: str) -> str:
    """把若干段拼成 POSIX 风格路径（恒用 `/`，不跟随本机平台）。"""
    out = str(base).replace("\\", "/").rstrip("/")
    for p in parts:
        if not p:
            continue
        s = str(p).replace("\\", "/").strip("/")
        if s:
            out = out + "/" + s
    return out


def norm(p: str | Path) -> str:
    """归一化用于比较：反斜杠转正斜杠、去尾部斜杠、展开 ~。"""
    return os.path.expanduser(str(p)).replace("\\", "/").rstrip("/")


def same(a: str | Path, b: str | Path) -> bool:
    return norm(a).lower() == norm(b).lower() if os.name == "nt" else norm(a) == norm(b)


def expand(p: str | Path) -> Path:
    return Path(os.path.expanduser(str(p)))


def free_gb(p: str | Path) -> float | None:
    """剩余空间（GB）。路径不存在返回 None。

    🔴 不要写成 `Path(p).exists()` 后直接 `disk_usage`：在 Linux 上探测
       `/vol1` 之类的目标盘时，如果还没挂载，`exists()` 为 False 却也不该报错；
       而目标盘其实存在但盘符写法不同时，`exists()` 又会误判。
       这里先试路径本身，失败再沿父目录上溯。
    """
    cur = expand(p)
    for _ in range(12):
        try:
            if os.path.isdir(str(cur)):
                return shutil.disk_usage(str(cur)).free / (1024 ** 3)
        except OSError:
            return None
        if cur.parent == cur:
            break
        cur = cur.parent
    return None


def is_mountpoint(p: str | Path) -> bool:
    """是否落在网络挂载点上（网盘 / NFS / FUSE）。

    在挂载点直接解压或校验大包会非常慢，且中途断连会产生"文件存在但内容
    不全"的假象。所有校验步骤都应先拦这一条。
    """
    cur = expand(p)
    try:
        if not cur.exists():
            return False
        if os.name == "nt":
            # Windows 盘符路径：用 UNC 前缀近似判断
            drive = os.path.splitdrive(str(cur))[0]
            return drive.startswith("\\\\")
        return os.path.ismount(str(cur))
    except OSError:
        return False


def human(n: int | float) -> str:
    """字节数 → 人类可读。"""
    x = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(x) < 1024 or unit == "TB":
            return f"{x:,.1f} {unit}" if unit != "B" else f"{int(x):,} B"
        x /= 1024
    return f"{x:,.1f} TB"
