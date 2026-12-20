#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""阶段 40 · 导入（通用驱动）

本阶段是**编排者**，不自己实现产品特有的写入逻辑：
  1. 校验确认记录（指纹 + 落点）
  2. 重新复算源，与 plan 比对（防止规划之后源又变了）
  3. 调用产品的 import 实现（由适配器提供或由用户指定）
  4. 默认 dry-run，--apply 才真写

## 为什么要"复算源"

规划 → 人确认 → 执行，中间可能隔几小时。期间源可能被新增会话、
被别的进程写入。不复算就等于拿旧账当新账。
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from adapters import get as get_adapter                # noqa: E402
from lib import confirm, ui                            # noqa: E402


def main() -> int:
    apply_mode = "--apply" in sys.argv
    ui.hr(f"40 · 导入（{'正式写入' if apply_mode else 'dry-run'}）")

    plan = ui.load_json("plan.json")
    if not plan:
        ui.fail("没有 plan.json。先跑 stages/20_plan.py")

    if apply_mode:
        # 确认闸：指纹 + 落点
        ws = plan.get("target_root") or plan.get("source_root")
        confirm.require(Path(confirm.CONFIRM.name), payload=plan, ws_root=ws,
                        label="导入")

        # 源是否变了
        adapter = get_adapter(plan["adapter"])
        root = Path(plan["source_root"])
        files = sorted(root.glob(adapter.session.pattern))
        n, b = len(files), sum(f.stat().st_size for f in files if f.exists())
        if n != plan["source"]["files"] or b != plan["source"]["bytes"]:
            ui.fail(f"""源在规划之后发生了变化，拒绝执行！
         规划时：{plan['source']['files']:,} 个文件 / {plan['source']['bytes']:,} 字节
         现在  ：{n:,} 个文件 / {b:,} 字节
         请重新跑 20_plan.py 与 30_confirm.sh。""")
        ui.ok("源未变化，与规划一致")

    ui.hr("说明")
    ui.log("  本项目的定位是**编排 + 安全闸**，产品特有的写入实现由适配器提供。")
    ui.log("  对 WorkBuddy / Claude-Code 结构，请使用产品自带或社区提供的 import 工具；")
    ui.log("  对 DSH，请使用 stages/50_dsh.py（内置转换器）。")
    ui.log("")
    ui.log("  本阶段不会自行猜测如何写数据库 —— 猜错的代价是不可逆的。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
