#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""撞车诊断（只读）

回答一个问题：**这次迁移会不会盖掉目标机上已有的会话？**

不写任何东西，可以随时跑。
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from adapters import get as get_adapter                 # noqa: E402
from lib import collide, sessionlog, ui                 # noqa: E402


def main() -> int:
    ui.hr("撞车诊断（只读）")

    src_key, tgt_key = "workbuddy", "dsh"
    for i, a in enumerate(sys.argv):
        if a == "--source" and i + 1 < len(sys.argv):
            src_key = sys.argv[i + 1]
        if a == "--target" and i + 1 < len(sys.argv):
            tgt_key = sys.argv[i + 1]

    ans = ui.load_answers()
    over = (ans or {}).get("overrides") or {}

    src = get_adapter(src_key)
    tgt = get_adapter(tgt_key)
    src_root = src.locate(over.get(src_key))
    tgt_root = tgt.locate(over.get(tgt_key))

    ui.log(f"  源  ：{src_root}（{src.display}）")
    ui.log(f"  目标：{tgt_root}（{tgt.display}）")

    # 源 id
    if src_key == "workbuddy":
        from adapters.workbuddy import source_session_ids
        src_ids = source_session_ids(src_root)
    else:
        from adapters.dsh import target_session_ids
        src_ids = target_session_ids(src_root)

    ui.hr("源")
    ui.log(f"  会话 id  {len(src_ids):,}")

    ui.hr("目标现状")
    recs = sessionlog.scan_sessions(tgt_root / "sessions")
    ui.log(f"  已有会话 {len(recs):,}")
    if recs:
        ui.log("")
        ui.log(f"  {'会话 id':<46}{'事件':>8}{'大小':>12}  workspace")
        ui.log("  " + "-" * 100)
        for r in sorted(recs, key=lambda x: -x["events"])[:30]:
            ui.log(f"  {r['sid']:<46}{r['events']:>8,}{r['size']:>11,}B  "
                   f"{r['workspace_dir'][:36]}")
        if len(recs) > 30:
            ui.log(f"  … 其余 {len(recs)-30} 个略")

    res = collide.check(source_ids=src_ids, target_root=tgt_root / "sessions")

    ui.hr("结论")
    if res["ok"]:
        ui.ok(f"撞车 0 个 —— 不会覆盖目标机上任何已有会话")
        ui.log("")
        ui.log("  目标机原有会话全部保留，迁移只新增。")
        return 0

    ui.warn(f"撞车 {len(res['collisions'])} 个 —— 写入会覆盖")
    ui.log("")
    for sid in res["collisions"][:40]:
        s = res["sample"][sid]
        ui.log(f"  · {sid}")
        ui.log(f"      workspace={s['workspace_dir']}  "
               f"事件={s['events']:,}  大小={s['size']:,}B")
    ui.log("")
    ui.log("  ⚠️ 注意：撞车的会话**可能不是空的**。")
    ui.log("     判断有没有内容只能看「事件」列（解压后数行），")
    ui.log("     不能用「大小」列 —— 压缩率不稳定，几十 KB 也可能只有 1 行。")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
