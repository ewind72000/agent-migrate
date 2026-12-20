#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""阶段 60 · 验收

**验收不是"脚本说成功"，是"数字对得上"。**

本阶段做四件事：
  1. 三态自检（数据库）
  2. 目标侧会话落盘核对（数量 + 可解析性）
  3. 内容量核对（**必须解压数行数，不能看文件大小**）
  4. 输出一份可以贴进报告的验收表
"""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from adapters import get as get_adapter                 # noqa: E402
from lib import paths, sessionlog, tristate, ui         # noqa: E402


def check_db(root: Path) -> dict | None:
    cands = list(root.glob("*.db"))
    if not cands:
        return None
    db = cands[0]
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        try:
            return tristate.counts(con)
        finally:
            con.close()
    except Exception as e:
        ui.warn(f"读库失败 {db.name}: {e}")
        return None


def main() -> int:
    ui.hr("60 · 验收")
    ans = ui.load_answers()
    over = (ans or {}).get("overrides") or {}
    rows: list[tuple[str, str, str]] = []

    # ── 1. 数据库三态 ──
    ui.hr("1/3 · 会话三态自检")
    wb = get_adapter("workbuddy")
    wb_root = wb.locate(over.get("workbuddy"))
    c = check_db(wb_root) if wb_root.is_dir() else None
    if c:
        ui.log(tristate.render(c))
        rows.append(("三态自检", "PASS" if c["ok"] else "FAIL",
                     c.get("problem") or "存活+软删+不明=总数"))
        if not c["ok"]:
            ui.fail(f"三态自检失败：{c['problem']}")
    else:
        ui.info("没找到会话库，跳过")

    # ── 2. DSH 会话落盘 ──
    ui.hr("2/3 · DSH 会话落盘")
    dsh = get_adapter("dsh")
    dsh_root = dsh.locate(over.get("dsh"))
    recs = sessionlog.scan_sessions(dsh_root / "sessions") if dsh_root.is_dir() else []
    if recs:
        total_events = sum(r["events"] for r in recs)
        empty = [r for r in recs if r["events"] <= 0]
        broken = [r for r in recs if r["events"] < 0]
        ui.log(f"  会话数      {len(recs):,}")
        ui.log(f"  事件总数    {total_events:,}")
        ui.log(f"  不可解析    {len(broken):,}")
        if broken:
            ui.warn(f"  {len(broken)} 个会话解压/解析失败（DSH 会静默丢弃它们）")
            for r in broken[:5]:
                ui.log(f"     · {r['sid']}")
        if empty:
            ui.info(f"  {len(empty)} 个会话只有 header、没有事件（新会话或空会话）")
        rows.append(("DSH 会话数", f"{len(recs):,}", "落盘可读"))
        rows.append(("DSH 事件总数", f"{total_events:,}", "解压后统计"))
        if broken:
            rows.append(("DSH 不可解析", f"{len(broken):,}", "需要处理"))
    else:
        ui.info("DSH 下没有会话（或未安装），跳过")

    # ── 3. 内容量抽样 ──
    ui.hr("3/3 · 内容量抽样（证明能读出来）")
    if recs:
        sample = sorted(recs, key=lambda r: -r["events"])[:3]
        for r in sample:
            ui.log(f"  {r['sid'][:44]}  事件 {r['events']:>7,}  "
                   f"大小 {paths.human(r['size'])}")
        ui.log("")
        ui.info("「事件」是解压后数出来的行数，「大小」是压缩文件字节数。")
        ui.info("两者不成比例是正常的 —— 不要用大小判断内容量。")

    # ── 汇总 ──
    ui.hr("验收表")
    w = max(len(a) for a, _, _ in rows) + 2 if rows else 10
    for a, b, c_ in rows:
        ui.log(f"  {a:<{w}}{b:<14}{c_}")
    ui.log("")
    ui.ok("验收完成。上面每一项都要能对上预期，才算迁移成功。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
