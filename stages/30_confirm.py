#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""阶段 30 · 人工确认（**必须人在终端**）

写 state/confirm.json。记录里绑两样东西：
  · 规划指纹 —— 规划变了就失效
  · 落点路径 —— 换目录就失效

🔴 这个脚本拒绝在非交互环境运行。Agent 拿不到 tty，所以它伪造不出确认记录。
   这不是"防君子"——是有意的能力边界。
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from lib import confirm, ui                            # noqa: E402


def main() -> int:
    ui.hr("30 · 人工确认")
    if not ui.is_tty():
        ui.fail("当前 stdin 不是终端。\n"
                "         这一步只能由人在 SSH / 本地交互式终端里执行，\n"
                "         Agent 无法代替 —— 这是设计上就要挡住的。")

    plan = ui.load_json("plan.json")
    if not plan:
        ui.fail("没有 plan.json。先跑 stages/20_plan.py")

    src = plan["source"]
    tgt = plan.get("target")

    ui.log(" 请核对以下事实：")
    ui.log("")
    ui.log(f"   源      {plan['source_root']}")
    ui.log(f"   会话数  {src['files']:,}   共 {src['bytes']:,} 字节")
    if tgt:
        ui.log(f"   目标    {tgt['root']}（{tgt['product']}）")
        ui.log(f"   撞车    {tgt['collisions']:,} 个")
    ui.log("")
    ui.log(" 覆盖策略（默认，不带覆盖开关时）：")
    for r in plan["rules"]:
        ui.log(f"   · {r['obj']:<12} {r['default']:<18} {r['note']}")
    ui.log("")

    if tgt and tgt["collisions"]:
        ui.warn("目标机已有同名会话。写入会覆盖它们。")
        ui.log("   如果这就是你想要的，确认后仍需显式加 --force-overwrite。")

    ui.log("")
    sys.stdout.write(" 输入 YES（大写）确认：")
    sys.stdout.flush()
    ans = ui.read_input("").strip()
    if ans != "YES":
        ui.log("")
        ui.info("已取消，未写任何确认记录。")
        return 1

    ws_root = plan.get("target_root") or plan.get("source_root")
    confirm.write(Path(confirm.CONFIRM.name), payload=plan, ws_root=ws_root)

    ui.hr()
    ui.ok(f"已写入 {ui.STATE / 'confirm.json'}")
    ui.log("")
    ui.log("  下一步：python3 stages/40_import.py --apply")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
