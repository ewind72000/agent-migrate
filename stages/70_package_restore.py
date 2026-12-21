#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""阶段 70 · WorkBuddy 迁移包恢复到本机 DSH / 本机 WorkBuddy

与 20_plan/40_import/50_dsh 的区别：
  · 输入不是“正在运行的另一个产品目录”，而是 WorkBuddy 迁移助手导出的 zip；
  · 目标只有一个：本机的 DSH 或本机的 WorkBuddy；
  · DSH 侧调用 lib/wb2dsh.py；WorkBuddy 侧调用外部迁移助手 import.py；
  · 工作区与 Claw 大包由本阶段安全解压（不交给 importer 裸解压）。

用法：
  python3 stages/70_package_restore.py plan --product dsh \
      --package wb.zip --workspace-package wb-workspaces.zip \
      --workspace-destination <dir> --workspace-path <dsh-workspace>
  python3 stages/70_package_restore.py confirm
  python3 stages/70_package_restore.py apply
  python3 stages/70_package_restore.py verify
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from adapters import get as get_adapter                 # noqa: E402
from lib import pkg, pkg_restore as pr, ui               # noqa: E402


def _target(ns) -> str:
    if ns.target:
        return ns.target
    return str(get_adapter(ns.product).locate())


def cmd_plan(ns) -> int:
    ui.hr("70 · 迁移包恢复规划（只读）")
    try:
        plan = pr.build_plan(
            ns.product, ns.package, _target(ns),
            workspace_package=ns.workspace_package,
            workspace_destination=ns.workspace_destination,
            claw_package=ns.claw_package,
            claw_destination=ns.claw_destination,
            workspace_path=ns.workspace_path,
            importer=ns.importer,
            with_skills=ns.with_skills,
            include_credentials=ns.include_credentials,
            auto_map=not ns.no_auto_map,
            path_maps=ns.path_map,
            allow_skipped=ns.allow_skipped,
        )
    except (pr.RestoreError, pkg.PackageError) as e:
        ui.fail(str(e))
    pr.write_plan(plan)
    for line in pr.render_plan(plan):
        ui.log(line)
    ui.log("")
    if plan["blockers"]:
        ui.fail(f"计划有 {len(plan['blockers'])} 个拦截项；修正后重新运行 plan。")
    ui.ok("计划已写入 state/package_plan.json（不含任何目标写入）")
    ui.log("  下一步：在真实终端执行 `python3 stages/70_package_restore.py confirm`")
    return 0


def cmd_confirm() -> int:
    try:
        pr.confirm_plan(pr.load_plan())
    except (pr.RestoreError, pkg.PackageError) as e:
        ui.fail(str(e))
    return 0


def cmd_apply() -> int:
    ui.hr("70 · 迁移包恢复写入")
    try:
        plan = pr.load_plan()
        res = pr.apply_plan(plan)
    except (pr.RestoreError, pkg.PackageError) as e:
        ui.fail(str(e))
    ui.hr("验收")
    try:
        rows = pr.verify_applied()
    except (pr.RestoreError, pkg.PackageError) as e:
        ui.fail(str(e))
    for a, b, c in rows:
        ui.log(f"  {a:<22} {b:<18} {c}")
    ui.ok(f"恢复完成；结果写入 {ui.STATE / pr.PKG_APPLY}")
    return 0


def cmd_verify() -> int:
    ui.hr("70 · 迁移包恢复验收")
    try:
        rows = pr.verify_applied()
    except pr.RestoreError as e:
        ui.fail(str(e))
    for a, b, c in rows:
        ui.log(f"  {a:<22} {b:<18} {c}")
    if any(b == "FAIL" for _, b, _ in rows):
        ui.fail("验收存在失败项")
    ui.ok("验收通过")
    return 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="70_package_restore.py")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("plan", help="只读体检并生成计划")
    p.add_argument("--product", choices=("dsh", "workbuddy"), required=True)
    p.add_argument("--package", required=True, help="迁移主包 zip / 目录")
    p.add_argument("--target", help="目标根目录（默认按适配器：~/.dsh 或 ~/.workbuddy）")
    p.add_argument("--workspace-package", help="<main>-workspaces.zip")
    p.add_argument("--workspace-destination", help="工作区包解压根目录（必须为空/不存在）")
    p.add_argument("--claw-package", help="claw-workspaces.zip")
    p.add_argument("--claw-destination", help="Claw 包解压根目录（必须为空/不存在）")
    p.add_argument("--workspace-path", help="DSH 目标工作区目录（DSH 必填）")
    p.add_argument("--importer", help="WorkBuddy 迁移助手 scripts/import.py")
    p.add_argument("--with-skills", action="store_true", help="DSH 侧同时导入 skills")
    p.add_argument("--include-credentials", action="store_true",
                   help="不传 --no-credentials（默认不迁移凭据）")
    p.add_argument("--no-auto-map", action="store_true",
                   help="WorkBuddy 侧不自动映射跨平台路径")
    p.add_argument("--path-map", action="append", default=[],
                   help="额外 SRC=DST 路径映射（可重复）")
    p.add_argument("--allow-skipped", action="store_true",
                   help="DSH 转换器有损坏会话时仍写入（默认拦截）")

    sub.add_parser("confirm", help="交互式确认（必须在真实终端）")
    sub.add_parser("apply", help="按已确认计划写入")
    sub.add_parser("verify", help="验收已写入结果")
    return ap


def main() -> int:
    ns = build_parser().parse_args()
    if ns.cmd == "plan":
        if ns.product == "dsh" and not ns.workspace_path:
            ui.fail("DSH 恢复必须指定 --workspace-path")
        return cmd_plan(ns)
    if ns.cmd == "confirm":
        return cmd_confirm()
    if ns.cmd == "apply":
        return cmd_apply()
    if ns.cmd == "verify":
        return cmd_verify()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
