#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""阶段 00 · 探测本机环境

只读。输出 state/answers.json，后续所有阶段都从这里读配置，不再重复询问。

探测三件事：
  1. 本机装了哪些 Agent 产品（WorkBuddy / DSH / …），根目录在哪
  2. Python 依赖是否齐全（zstandard 是硬依赖）
  3. 磁盘剩余空间（迁移前应该心里有数）
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from adapters import all_adapters                    # noqa: E402
from lib import paths, ui                            # noqa: E402


def check_deps() -> list[str]:
    missing = []
    try:
        import zstandard  # noqa: F401
    except ImportError:
        missing.append("zstandard")
    return missing


def main() -> int:
    ui.hr("00 · 探测环境")
    over = {}
    for i, a in enumerate(sys.argv):
        if a == "--source" and i + 1 < len(sys.argv):
            over["source"] = sys.argv[i + 1]
        if a == "--target" and i + 1 < len(sys.argv):
            over["target"] = sys.argv[i + 1]

    ui.log(f"  Python  : {sys.version.split()[0]}")
    ui.log(f"  平台    : {sys.platform}")

    # ── 依赖 ──
    miss = check_deps()
    if miss:
        ui.fail(f"缺依赖：{', '.join(miss)}\n"
                f"         安装：pip install {' '.join(miss)}")
    ui.ok("依赖齐全")

    # ── 产品探测 ──
    ui.hr("已安装的 Agent 产品")
    found = {}
    for k, a in all_adapters().items():
        root = a.locate(over.get(k))
        if root.is_dir():
            found[k] = root
            ui.ok(f"{a.display}")
            ui.log(f"        根目录：{root}")
        else:
            ui.info(f"{a.display} 未找到（{root}）")

    if not found:
        ui.fail("没找到任何已知的 Agent 产品目录。\n"
                "         用 --source <路径> 或设置 WORKBUDDY_HOME / DSH_HOME 指定。")

    # ── 空间 ──
    ui.hr("磁盘")
    for k, root in found.items():
        g = paths.free_gb(root)
        ui.log(f"  {k:<12} {paths.human(int(g * (1024**3))) if g else '未知'} 可用"
               f"   （{root}）")

    # ── 落盘 ──
    answers = {
        "detected": {k: str(v) for k, v in found.items()},
        "overrides": over,
        "python": sys.version.split()[0],
        "platform": sys.platform,
    }
    ui.save_json("answers.json", answers)
    ui.hr()
    ui.ok(f"已写入 {ui.STATE / 'answers.json'}")
    ui.log("")
    ui.log("  下一步：python3 stages/20_plan.py --source <产品> [--target <产品>]")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
