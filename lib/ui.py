#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""agent-migrate · 通用输出层（日志 / 状态 / 交互闸门）

一切都为了一个目标：**Agent 跑脚本时，人还能看得懂发生了什么；人误操作时，
脚本还能拦得住。**

设计取舍（都是踩过坑之后定下来的，不要"优化"掉）：

1. 日志同时写到 stdout 和 state/run.log。Agent 只能看到 stdout 的尾部，
   完整审计必须落盘 —— 否则事后无法回答"它到底干了什么"。
2. `is_tty()` **不信任** `sys.stdin.isatty()`。Git Bash 下 `< /dev/null` 时它
   返回 True，安全闸会形同虚设。必须探针实测（真的调一次 input）。
3. `fail()` 一律 SystemExit(1)，并打印日志路径。让 Agent 看到"停在哪"比
   看到"为什么停"更重要 —— 人可以从日志补前者。
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

# ── 路径 ─────────────────────────────────────────────────────────
HERE = Path(__file__).resolve().parent.parent   # 项目根
STATE = HERE / "state"
STATE.mkdir(parents=True, exist_ok=True)
LOG_PATH = STATE / "run.log"


# ── 输出编码兜底 ─────────────────────────────────────────────────
def _force_utf8_stream(stream) -> None:
    """把 stdout/stderr 钉死在 UTF-8，编不出来的字符替换掉而不是抛异常。

    🔴 为什么必须这么做（P8）：
       Windows 非交互进程的 stdout 默认跟随 ANSI 代码页（西文机器是 cp1252，
       中文机器是 cp936）。本项目所有面向人的提示都是中文，一旦 `print`
       撞上非 UTF-8 代码页就会抛 `UnicodeEncodeError` ——

       结果不是"显示成乱码"，而是**那一行根本没打出来**，进程带着
       129 退出码死掉。这时调用方（包括 CI 和 Agent）既看不到「不是终端」
       这类关键结论，也看不到任何原因，只能看到半截横线。

       踩坑现场：Windows 上 `python -m pytest` 全绿，GitHub Actions 的
       windows-latest 三个 job 全红 —— 差别只在后者默认代码页是 cp1252。

       注意：`reconfigure` 改的是 Python 侧的 TextIOWrapper，对 Python 自己的
       `print` 已经足够；但 C 层（如 `_emit` 里 `print(flush=True)` 之外的
       原生库输出）仍走控制台代码页。本项目没有这类原生输出，故不额外
       `os.dup2`，避免在 Windows 上引入新的句柄泄漏风险。
    """
    try:
        if stream is not None and hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


def utf8_stdio() -> None:
    """入口统一调用一次：让本进程与后续 print 永远不因编码而崩。"""
    _force_utf8_stream(getattr(sys, "stdout", None))
    _force_utf8_stream(getattr(sys, "stderr", None))


utf8_stdio()

# ── 颜色（非 TTY 自动关闭）──────────────────────────────────────
try:
    _USE_COLOR = sys.stdout.isatty() and os.environ.get("NO_COLOR") is None
except Exception:
    _USE_COLOR = False


def _c(code: str, s: str) -> str:
    return f"\033[{code}m{s}\033[0m" if _USE_COLOR else s


_TTY_CACHE: bool | None = None
_TTY_PREFETCH: list[str] = []


def is_tty() -> bool:
    """判断 stdin 是不是真终端。

    🔴 为什么不能直接用 `sys.stdin.isatty()`：
       在 Git Bash（MSYS）里执行 `python x.py < /dev/null`，`sys.stdin.isatty()`
       和 `os.isatty(0)` **都返回 True**。基于它的"安全闸"等于没有。
       实测过，三种绕过方式（`< /dev/null`、`echo y |`、Agent 的管道调用）
       用 isatty 全部失效。

    所以这里做**探针**：真调一次 `input("")`。
      · 抛 EOFError        → 没有输入源，判定非交互
      · 读到内容           → 是真终端（内容缓存起来供后续 read 消费，不浪费输入）
    """
    global _TTY_CACHE, _TTY_PREFETCH
    if _TTY_CACHE is not None:
        return _TTY_CACHE
    try:
        if not sys.stdin.isatty():
            _TTY_CACHE = False
            return False
    except Exception:
        _TTY_CACHE = False
        return False
    try:
        _TTY_PREFETCH.append(input(""))
        _TTY_CACHE = True
        return True
    except EOFError:
        _TTY_CACHE = False
        return False


def read_input(prompt: str = "") -> str:
    """读一行。优先消费探针缓存，避免用户的内容被吃掉。"""
    if _TTY_PREFETCH:
        v = _TTY_PREFETCH.pop(0)
        if prompt:
            print(prompt + v)
        return v
    return input(prompt)


# ── 日志 ─────────────────────────────────────────────────────────
def _ts() -> str:
    return datetime.now(timezone.utc).strftime("[+%H:%M:%S]")


def _emit(line: str) -> None:
    print(line, flush=True)
    try:
        with LOG_PATH.open("a", encoding="utf-8") as f:
            f.write(f"{datetime.now().isoformat(timespec='seconds')} {line}\n")
    except OSError:
        pass


def log(msg: str = "") -> None:
    _emit(msg)


def hr(title: str = "") -> None:
    _emit("")
    _emit("=" * 68)
    if title:
        _emit(f" {title}")
        _emit("=" * 68)


def ok(msg: str) -> None:
    _emit(f"  {_c('32', '[OK]')}   {msg}")


def info(msg: str) -> None:
    _emit(f"  {_c('36', '[INFO]')} {msg}")


def warn(msg: str) -> None:
    _emit(f"  {_c('33', '[WARN]')} {msg}")


def fail(msg: str) -> None:
    """致命错误：打日志、给路径、退出。"""
    _emit("")
    _emit(f"  {_c('31', '[FAIL]')} {msg}")
    _emit("")
    _emit(f"  >>> 已停止。完整日志：{LOG_PATH}")
    raise SystemExit(1)


# ── 状态读写 ─────────────────────────────────────────────────────
def load_json(name: str, default=None):
    p = STATE / name
    if not p.is_file():
        return default
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return default


def save_json(name: str, obj) -> None:
    STATE.mkdir(parents=True, exist_ok=True)
    p = STATE / name
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, p)


def load_answers() -> dict:
    return load_json("answers.json", {}) or {}
