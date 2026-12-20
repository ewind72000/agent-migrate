#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""回归测试 · 安全闸

守 P4（isatty 说谎）、P5（确认记录没绑对象）、P2（id 归一化）。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest                                    # noqa: E402

ROOT = Path(__file__).resolve().parent.parent

# 🔴 P9 · 子进程输出必须**显式**按 UTF-8 解码
#
# `subprocess.run(..., text=True)` 用的是**父进程的 locale 编码**：
# 中文 Windows 是 gbk，英文是 cp1252，CI 也是 cp1252。而被测脚本
# 现在固定输出 UTF-8（lib/ui.py 的 utf8_stdio），于是父进程解码直接失败
# → `r.stdout` 变成 **None** → 下一行 `r.stdout + r.stderr` 抛
#   TypeError: unsupported operand type(s) for +: 'NoneType' and 'str'
#
# 这个坑的狡猾之处：报错看起来像"断言写法有问题"，实际是编码不匹配；
# 而且它只在"非 UTF-8 locale"下出现，开发机是 UTF-8 就永远看不见。
#
# 所以统一走这个 helper：encoding + errors 都显式钉死，绝不依赖 locale。
_SUBPROC = dict(capture_output=True, encoding="utf-8", errors="replace")


def run_py(args, **kw) -> subprocess.CompletedProcess:
    """跑 Python 子进程，输出一律按 UTF-8 解。"""
    opts = {**_SUBPROC, "timeout": 60, "cwd": str(ROOT)}
    opts.update(kw)
    return subprocess.run([sys.executable, *args], **opts)


# ── P4 · isatty 探针 ─────────────────────────────────────────
@pytest.mark.parametrize("shell_cmd", [
    ["python", "-c", "import sys; print('x')"],
])
def test_is_tty_rejects_dev_null(shell_cmd):
    """`< /dev/null` 必须被判定为非交互。

    这是 Git Bash 下 `sys.stdin.isatty()` 会返回 True 的场景。
    """
    code = (
        "import sys; sys.path.insert(0, r'%s');\n"
        "from lib.ui import is_tty\n"
        "print('TTY' if is_tty() else 'NOTTY')\n" % ROOT
    )
    r = run_py(["-c", code], stdin=subprocess.DEVNULL, timeout=30)
    assert "NOTTY" in (r.stdout or ""), f"stdin=/dev/null 应判为非 TTY，实际：{r.stdout!r}"


def test_is_tty_rejects_pipe():
    """`echo YES | python` 也必须被判定为非交互。"""
    code = (
        "import sys; sys.path.insert(0, r'%s');\n"
        "from lib.ui import is_tty\n"
        "print('TTY' if is_tty() else 'NOTTY')\n" % ROOT
    )
    r = run_py(["-c", code], input="YES\n", timeout=30)
    assert "NOTTY" in (r.stdout or ""), f"管道输入应判为非 TTY，实际：{r.stdout!r}"


def test_confirm_script_refuses_non_tty():
    """30_confirm.py 在非交互环境下必须 FAIL 退出。"""
    r = run_py(["stages/30_confirm.py"], stdin=subprocess.DEVNULL)
    assert r.returncode != 0
    assert "不是终端" in (r.stdout or "") + (r.stderr or "")


# ── P8 · 输出编码不得让安全提示静默消失 ────────────────────────
def test_refusal_message_survives_non_utf8_codepage():
    """非 UTF-8 代码页下，「不是终端」也必须真的打印出来。

    🔴 这是 P8 的回归锁：
       Windows 非交互进程默认跟随 ANSI 代码页（西文机器 cp1252）。
       修复前，`ui.fail("...不是终端...")` 会抛 UnicodeEncodeError，
       **那一行根本没被打印**，进程带 129 退出，调用方只看到半截横线，
       既不知道被拦住了，也不知道为什么。

       注意断言用 **bytes 层面的 utf-8 解码**，因为要验证的正是
       "子进程输出的字节是合法 UTF-8" 这件事本身，
       而不是父进程有没有帮忙兜底。
    """
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "cp1252"
    # 这里**故意不用 run_py**：要验证的正是"子进程吐出的字节是不是合法 UTF-8"，
    # 所以必须拿到裸 bytes，不能先让父进程帮忙解码（那会把问题掩盖掉）。
    r = subprocess.run([sys.executable, str(ROOT / "stages" / "30_confirm.py")],
                       stdin=subprocess.DEVNULL,
                       capture_output=True, timeout=60,
                       cwd=str(ROOT), env=env)
    assert r.returncode != 0
    raw = (r.stdout or b"") + (r.stderr or b"")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as e:
        pytest.fail(f"子进程输出不是合法 UTF-8（P8 复发）：{e}\nraw={raw[-300:]!r}")
    assert "不是终端" in text, f"拒绝理由被吞掉了，实际输出：{text[-300:]!r}"


# ── P5 · 确认记录绑定 ────────────────────────────────────────
def test_confirm_fingerprint_mismatch(tmp_path, monkeypatch):
    from lib import confirm, ui

    monkeypatch.setattr(ui, "STATE", tmp_path)
    monkeypatch.setattr(ui, "LOG_PATH", tmp_path / "run.log")
    monkeypatch.setattr(confirm, "CONFIRM", tmp_path / "confirm.json")

    payload = {"source": "/a", "files": 10}
    confirm.write(Path("confirm.json"), payload=payload, ws_root="/target",
                  ) if False else None

    # 手写一份确认记录（模拟"人工已确认"）
    rec = {"confirmed_by": "interactive-tty",
           "fingerprint": confirm.fingerprint(payload),
           "workspace_root": "/target"}
    (tmp_path / "confirm.json").write_text(json.dumps(rec), encoding="utf-8")

    # 正确 payload → 通过
    out = confirm.require(Path("confirm.json"), payload=payload, ws_root="/target")
    assert out["workspace_root"] == "/target"

    # payload 变了 → 拒
    with pytest.raises(SystemExit):
        confirm.require(Path("confirm.json"), payload={"source": "/a", "files": 11},
                        ws_root="/target")

    # 落点变了 → 拒
    with pytest.raises(SystemExit):
        confirm.require(Path("confirm.json"), payload=payload, ws_root="/other")


def test_confirm_rejects_non_tty_origin(tmp_path, monkeypatch):
    from lib import confirm, ui
    monkeypatch.setattr(ui, "STATE", tmp_path)
    monkeypatch.setattr(ui, "LOG_PATH", tmp_path / "run.log")

    payload = {"x": 1}
    rec = {"confirmed_by": "agent",           # 伪造来源
           "fingerprint": confirm.fingerprint(payload)}
    (tmp_path / "confirm.json").write_text(json.dumps(rec), encoding="utf-8")

    with pytest.raises(SystemExit):
        confirm.require(Path("confirm.json"), payload=payload)


# ── P2 · id 归一化 ───────────────────────────────────────────
def test_id_prefix_must_match_target():
    """源裸 uuid + 目标带前缀 → 补前缀后必须能对上。"""
    from adapters import get
    from lib.collide import to_dsh_id

    wb = get("workbuddy")
    assert wb.session.id_prefix == "session-", \
        "WorkBuddy 源 sessionId 是裸 uuid，适配器必须声明 session- 前缀"

    bare = "9ae18c24-6414-4098-bcb2-b438b6afedfb"
    assert to_dsh_id(bare) == f"session-{bare}"
    # 幂等：已经是带前缀的不能变成 session-session-
    both = f"session-{bare}"
    assert to_dsh_id(both) == both, "重复补前缀会产生 session-session-"


def test_collide_detects_real_overlap():
    from lib import collide
    from tests.conftest import make_dsh_session, tmpdir

    root = tmpdir()
    make_dsh_session(root, "session-1111", 10)
    make_dsh_session(root, "session-2222", 20)

    r = collide.check(source_ids={"session-1111", "session-3333"}, target_root=root)
    assert r["target_total"] == 2
    assert r["collisions"] == ["session-1111"]
    assert not r["ok"]


# ── 三态 ─────────────────────────────────────────────────────
def test_tristate_selfcheck_catches_overlap():
    from lib import tristate

    ok = {"total": 794, "live": 459, "soft": 312, "unknown": 23, "other": 0}
    assert tristate.selfcheck(ok) is None

    # P7 那个真实错误：LIVE 把 -1 也算进去了，导致虚高
    bad = {"total": 794, "live": 482, "soft": 312, "unknown": 24, "other": 0}
    msg = tristate.selfcheck(bad)
    assert msg is not None
    assert "818" in msg and "794" in msg
