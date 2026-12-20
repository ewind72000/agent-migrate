#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""阶段 50 · DSH 迁移（体检 → 确认 → 写入）

这个阶段把踩过的所有坑都变成了前置检查。顺序不能改：

    撞车预检  →  WorkBuddy 完全退出  →  确认闸  →  体检  →  写入

## 为什么"WorkBuddy 必须退出"放在这么靠前

DSH 迁移要从 `~/.workbuddy/projects/*.jsonl` 读文件。WorkBuddy 运行时会写这些
文件，读到的是"正在被改写的中间状态" —— 不报错，但内容不完整。这类错误
在验收时才暴露，而且看起来像转换器有 bug。
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from adapters import get as get_adapter                 # noqa: E402
from lib import collide, confirm, ui                    # noqa: E402

DSH_ADAPTER = "dsh"
CONVERTER = Path(__file__).resolve().parent.parent / "lib" / "wb2dsh.py"


def wb_running() -> str | None:
    """检查源产品是否在运行。"""
    for name in ("workbuddy", "WorkBuddy", "Electron"):
        try:
            rc = subprocess.run(["pgrep", "-af", name],
                                capture_output=True, text=True, timeout=5).returncode
            if rc == 0:
                return name
        except Exception:
            continue
    return None


def main() -> int:
    apply_mode = "--apply" in sys.argv
    force = "--force-overwrite" in sys.argv
    ui.hr(f"50 · DSH 迁移（{'正式写入' if apply_mode else '只读体检'}）")

    ans = ui.load_answers()
    over = (ans or {}).get("overrides") or {}

    # 源 = WorkBuddy，目标 = DSH
    wb = get_adapter("workbuddy")
    dsh = get_adapter(DSH_ADAPTER)
    wb_root = wb.locate(over.get("workbuddy"))
    dsh_root = dsh.locate(over.get("dsh"))

    ui.log(f"  源  ：{wb_root}")
    ui.log(f"  目标：{dsh_root}")

    if not (wb_root / "projects").is_dir():
        ui.fail(f"源里没有 projects：{wb_root}")
    if not dsh_root.is_dir():
        ui.fail(f"找不到 DSH 根目录：{dsh_root}")

    # ── 闸 1：撞车预检（**任何模式都做**）──────────────
    ui.hr("闸 1 · 撞车预检")
    from adapters.workbuddy import source_session_ids
    src_ids = source_session_ids(wb_root)
    res = collide.check(source_ids=src_ids, target_root=dsh_root / "sessions")
    ui.log(f"  源会话 id   {len(src_ids):,}")
    ui.log(f"  目标已有    {res['target_total']:,}")
    for n in res["notes"]:
        ui.warn(n)

    if res["collisions"]:
        ui.warn(f"  撞车        {len(res['collisions']):,} 个 —— 写入会覆盖它们")
        for sid in res["collisions"][:10]:
            s = res["sample"][sid]
            ui.log(f"     · {sid}  ({s['workspace_dir']}, {s['size']:,} B)")
        if len(res["collisions"]) > 10:
            ui.log(f"     … 其余 {len(res['collisions']) - 10} 个略")
        if apply_mode and not force:
            ui.fail(f"""目标机 DSH 上已有 {len(res['collisions'])} 个同名会话。
         继续 --apply 会**直接覆盖**它们（写入是 wb 模式、无备份）。

         想覆盖就要显式表态，并且先备份：
           cp -a {dsh_root}/sessions {dsh_root}/sessions.bak.$(date +%s)
           python3 stages/50_dsh.py --apply --force-overwrite

         不想覆盖 → 停手，先查清这些会话是谁的。""")
        if force:
            ui.warn("  --force-overwrite 已给，将继续（请确认已备份）")
    else:
        ui.ok("  撞车 0 个 —— 不会覆盖任何已有会话")

    # ── 闸 2：WorkBuddy 必须退出 ──────────────────────
    if apply_mode:
        ui.hr("闸 2 · 源产品是否在运行")
        r = wb_running()
        if r:
            ui.fail(f"检测到 {r} 还在运行。\n"
                    f"         先完全退出（不是关窗口），否则会读到写了一半的会话。")
        ui.ok("源产品已退出")

        ui.hr("闸 3 · 确认记录")
        plan = ui.load_json("plan.json")
        if not plan:
            ui.fail("没有 plan.json。先跑 stages/20_plan.py")
        confirm.require(Path(confirm.DSH_CONFIRM.name), payload=plan,
                        ws_root=dsh_root, label="DSH 写入")
        ui.ok("确认记录有效")

    # ── 转换器 ────────────────────────────────────────
    ui.hr("调用转换器")
    if not CONVERTER.is_file():
        ui.fail(f"缺转换器：{CONVERTER}\n"
                f"         这是本项目的核心组件，请检查安装是否完整。")

    cmd = [sys.executable, str(CONVERTER),
           "--wb-root", str(wb_root), "--dsh-root", str(dsh_root),
           "--days", "0"]
    cmd.append("--apply" if apply_mode else "--inspect")
    ui.log("  " + " ".join(cmd))
    ui.log("")

    rc = subprocess.run(cmd).returncode
    ui.hr("结果")
    ui.log(f"  退出码 {rc}")
    if rc == 0:
        ui.ok("转换器报告成功")
    elif rc == 1:
        ui.warn("退出码 1：有会话被拒绝写入（内容不守恒）—— 这是设计行为")
        ui.log("  看上面的明细，确认可以放弃这些会话后再加 --allow-skipped")
    else:
        ui.fail(f"转换器失败，退出码 {rc}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
