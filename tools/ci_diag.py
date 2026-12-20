#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""CI 诊断工具：把"为什么红"变成可读的事实，而不是靠猜。

用法（在仓库根目录）：
    python tools/ci_diag.py            # 打印环境 + junit 摘要 + 失败明细
    python tools/ci_diag.py --out DIR  # 同时把结果写成文件

这个脚本存在的唯一理由：GitHub Actions 的日志在未登录/无 admin 权限时
拿不到（`actions/jobs/{id}/logs` 返回 403）。而"下载 artifact"同样需要认证。
于是 CI 失败时，排查者面前只剩一团红，只能靠猜 —— 那正是我们踩坑的地方。

所以在 CI 里跑这个脚本，把 stdout 结果 commit 回仓库：诊断结果就变成
一个可以 curl 的公开文件，不依赖任何认证。
"""
from __future__ import annotations

import argparse
import glob
import os
import platform
import locale
import sys
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path


def env_report() -> list[str]:
    lines = [
        f"python      = {sys.version.split()[0]} ({sys.version.split()[2]})",
        f"exe         = {sys.executable}",
        f"platform    = {platform.platform()}",
        f"fs_encoding = {sys.getfilesystemencoding()}",
        f"preferred   = {locale.getpreferredencoding(False)}",
        f"stdout_enc  = {getattr(sys.stdout, 'encoding', None)}",
        f"PYTHONUTF8  = {os.environ.get('PYTHONUTF8')}",
        f"PYTHONIOENC = {os.environ.get('PYTHONIOENCODING')}",
        f"tmpdir      = {tempfile.gettempdir()}",
        f"cwd         = {os.getcwd()}",
        f"zstandard   = {_ver('zstandard')}",
        f"pytest      = {_ver('pytest')}",
    ]
    return lines


def _ver(name: str) -> str:
    try:
        mod = __import__(name)
        return getattr(mod, "__version__", "(no __version__)")
    except Exception as e:
        return f"NOT AVAILABLE ({type(e).__name__})"


def parse_junit(path: str) -> tuple[list[str], int]:
    """返回 (输出行, 失败数)。解析失败也要把原文吐出来。"""
    out: list[str] = []
    try:
        root = ET.parse(path).getroot()
    except Exception as e:
        out.append(f"!! 解析 junit 失败: {type(e).__name__}: {e}")
        try:
            out.append("---- 原文前 3000 字 ----")
            out.append(Path(path).read_text(encoding="utf-8", errors="replace")[:3000])
        except Exception as e2:
            out.append(f"!! 连原文都读不出来: {e2}")
        return out, -1

    suite = root if root.tag == "testsuite" else root.find("testsuite")
    if suite is None:
        out.append("!! junit 里没有 testsuite 节点")
        return out, -1

    def g(k: str) -> str:
        return suite.get(k) or "0"

    out.append(
        f"tests={g('tests')} failures={g('failures')} "
        f"errors={g('errors')} skipped={g('skipped')} time={g('time')}s"
    )

    fails = 0
    for tc in root.iter("testcase"):
        for tag in ("failure", "error"):
            node = tc.find(tag)
            if node is None:
                continue
            fails += 1
            out.append("")
            out.append(f"[{tag}] {tc.get('classname')} :: {tc.get('name')}")
            msg = (node.get("message") or "").strip()
            if msg:
                out.append(f"  message: {msg[:500]}")
            body = (node.text or "").strip()
            if body:
                out.append("  traceback:")
                for line in body.splitlines()[:40]:
                    out.append(f"    {line}")
    return out, fails


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="")
    ap.add_argument("--junit", default="junit.xml")
    args = ap.parse_args()

    blocks: list[str] = ["===== 环境 ====="]
    blocks += env_report()

    blocks.append("")
    blocks.append(f"===== junit ({args.junit}) =====")
    files = glob.glob(args.junit)
    if not files:
        blocks.append("(找不到 junit.xml —— 说明 pytest 可能根本没跑起来)")
    else:
        lines, fails = parse_junit(files[0])
        blocks += lines
        blocks.append("")
        blocks.append(f"===== 失败用例数: {fails} =====")

    text = "\n".join(blocks)
    print(text)

    if args.out:
        d = Path(args.out)
        d.mkdir(parents=True, exist_ok=True)
        tag = f"py{sys.version_info.major}{sys.version_info.minor}-{platform.system()}"
        (d / f"diag-{tag}.txt").write_text(text + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
