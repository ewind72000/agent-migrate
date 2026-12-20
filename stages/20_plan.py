#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""阶段 20 · 生成迁移规划

产出 state/plan.json + state/规划表.md。

规划里的每一项后面都会被**两种方式**验证：
  · 指纹：plan 内容变了，确认就失效
  · 复算：写入前重新算一遍文件数与字节数，与 plan 比对

这一步不写任何目标数据。
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from adapters import get as get_adapter                 # noqa: E402
from lib import confirm, paths, ui                      # noqa: E402


def scan_source(adapter, root: Path) -> dict:
    """扫源：文件数、字节数、会话 id 集合。"""
    glob_pattern = adapter.session.pattern
    files = sorted(root.glob(glob_pattern))
    total_bytes = 0
    bad = 0
    for f in files:
        try:
            total_bytes += f.stat().st_size
        except OSError:
            bad += 1

    ids: set[str] = set()
    if adapter.session.id_from == "dirname":
        for f in files:
            ids.add(f.parent.name)
    else:
        import json
        for f in files:
            try:
                with f.open("r", encoding="utf-8", errors="replace") as fh:
                    sid = json.loads(fh.readline()).get("sessionId")
            except Exception:
                bad += 1
                continue
            if sid:
                s = str(sid)
                ids.add(s if s.startswith(adapter.session.id_prefix or "\0")
                        else f"{adapter.session.id_prefix}{s}")

    return {
        "files": len(files),
        "bytes": total_bytes,
        "unreadable": bad,
        "session_ids": sorted(ids),
        "pattern": glob_pattern,
    }


def main() -> int:
    ui.hr("20 · 生成迁移规划")
    ans = ui.load_answers()
    if not ans:
        ui.fail("没有 answers.json。先跑 stages/00_detect.py")

    overrides: dict[str, str] = {}
    for i, a in enumerate(sys.argv):
        if a in ("--source", "--target") and i + 1 < len(sys.argv):
            overrides[a[2:]] = sys.argv[i + 1]

    over = dict(ans.get("overrides") or {})
    # 命令行参数优先于 answers.json 里存的
    over.update(overrides)
    src_key = over.get("source")
    if not src_key:
        det = list(ans.get("detected") or {})
        # 有 workbuddy 就用它（最常见的迁移源），否则取第一个
        src_key = "workbuddy" if "workbuddy" in det else (det[0] if det else None)
    if not src_key:
        ui.fail("定位不到源产品。用 --source <key> 指定（workbuddy / dsh）")

    adapter = get_adapter(src_key)
    src_root = adapter.locate(over.get(src_key))
    if not src_root.is_dir():
        ui.fail(f"源目录不存在：{src_root}")

    ui.log(f"  源产品：{adapter.display}")
    ui.log(f"  源目录：{src_root}")

    # 🔴 挂载点拦截：在网盘挂载点上扫大目录会极慢，且断连会产生"文件在但内容不全"
    if paths.is_mountpoint(src_root):
        ui.fail(f"源目录落在网络挂载点上：{src_root}\n"
                f"         请先完整下载到本地磁盘再迁移。在挂载点上操作会因断连\n"
                f"         产生「文件存在但内容不全」的假象，而且极慢。")

    ui.hr("扫描源")
    src = scan_source(adapter, src_root)
    ui.log(f"  会话文件   {src['files']:,}")
    ui.log(f"  总字节     {paths.human(src['bytes'])}")
    ui.log(f"  会话 id    {len(src['session_ids']):,}")
    if src["unreadable"]:
        ui.warn(f"  读不出 id 的文件 {src['unreadable']:,} 个（不会进迁移）")

    if src["files"] == 0:
        ui.fail(f"源里没有匹配 {src['pattern']} 的文件。检查路径或适配器声明。")

    # ── 目标现状 ──
    ui.hr("目标现状")
    tgt_key = over.get("target")
    tgt_info = None
    if tgt_key:
        t2 = get_adapter(tgt_key)
        tgt_root = t2.locate(over.get(tgt_key))
        ui.log(f"  目标产品：{t2.display}  {tgt_root}")
        if tgt_root.is_dir():
            from lib import collide
            # 🔴 跨产品比对必须先对齐 id 形态。实测事实：
            #    源 WorkBuddy 的 sessionId 是**裸 uuid**（如 9ae18c24-...）
            #    目标 DSH 的会话目录名**一定带** `session-` 前缀
            #    → 正确口径是补前缀；不补就是恒零交集，一个看起来正常的假结论。
            #
            # 这里做**双向反证**：两种口径都算，期望结果**不同**。
            #   · 结果不同 → 说明前缀规则真的起作用了，用的是补前缀那一份
            #   · 结果相同且都 >0 → 目标目录名原来不带前缀，适配器声明错了
            #   · 结果相同且都=0  → 前缀被重复叠加（session-session-xxx），归一化坏了
            # 这三种情况的处置完全不同，所以不能只看一个数字。
            base_ids = set(src["session_ids"])
            variants = {
                "with-prefix": base_ids,
                "as-is": {s[8:] if s.startswith("session-") else s for s in base_ids},
            }
            results = {k: collide.check(source_ids=v,
                                       target_root=t2.sessions_root(tgt_root))
                       for k, v in variants.items()}
            hits = {k: len(r["collisions"]) for k, r in results.items()}
            if hits["with-prefix"] == hits["as-is"]:
                ui.fail(f"""id 归一化两种口径算出了相同结果，撞车数不可信：
         带 session- 前缀 → {hits['with-prefix']} 个
         裸 uuid        → {hits['as-is']} 个
         期望两者不同（目标目录名恒带 session- 前缀）。
         现在相同，意味着要么前缀被重复叠加（session-session-xxx），
         要么目标目录名本身不带前缀（适配器 id_prefix 声明错了）。
         两种情况都请人工核验后再继续。""")
            c = results["with-prefix"]
            tgt_info = {
                "product": tgt_key,
                "root": str(tgt_root),
                "existing_sessions": c["target_total"],
                "collisions": len(c["collisions"]),
                "collision_sample": c["collisions"][:20],
            }
            ui.log(f"  已有会话   {c['target_total']:,}")
            if c["collisions"]:
                ui.warn(f"  撞车       {len(c['collisions']):,} 个（写入会覆盖，需显式放行）")
            else:
                ui.ok("  撞车       0 个")
            for n in c["notes"]:
                ui.warn(n)
    else:
        ui.log("  未指定目标产品（--target），本规划只覆盖源侧")

    # ── 落盘 ──
    plan = {
        "adapter": adapter.key,
        "source_root": str(src_root),
        "source": src,
        "target": tgt_info,
        "rules": [{"obj": r.obj, "default": r.default,
                   "with_flag": r.with_flag, "note": r.note}
                  for r in adapter.rules],
    }
    plan["_fingerprint"] = confirm.fingerprint(plan)
    ui.save_json("plan.json", plan)

    # ── 人读的规划表 ──
    L = ["# 迁移规划表", "",
         f"> 源：`{src_root}`（{adapter.display}）",
         f"> 规划指纹：`{plan['_fingerprint']}`", "",
         "## 一、源", "",
         f"| 项 | 值 |", "|---|---|",
         f"| 会话文件 | **{src['files']:,}** |",
         f"| 总字节 | {paths.human(src['bytes'])} |",
         f"| 会话 id | {len(src['session_ids']):,} |", ""]
    if tgt_info:
        L += ["## 二、目标", "",
              f"| 项 | 值 |", "|---|---|",
              f"| 产品 | {tgt_info['product']} |",
              f"| 根目录 | `{tgt_info['root']}` |",
              f"| 已有会话 | {tgt_info['existing_sessions']:,} |",
              f"| **撞车** | **{tgt_info['collisions']:,}** |", ""]
        if tgt_info["collisions"]:
            L += ["> ⚠️ 有撞车。写入前必须显式 `--force-overwrite`，且建议先备份目标 `sessions/`。", ""]
    L += ["## 三、覆盖策略", "", "| 对象 | 默认 | 带覆盖开关 | 说明 |", "|---|---|---|---|"]
    for r in adapter.rules:
        L.append(f"| {r.obj} | `{r.default}` | `{r.with_flag}` | {r.note} |")
    (ui.STATE / "规划表.md").write_text("\n".join(L), encoding="utf-8")

    ui.hr()
    ui.ok(f"已写入 {ui.STATE / 'plan.json'}")
    ui.ok(f"已写入 {ui.STATE / '规划表.md'}")
    ui.log("")
    ui.log("  ⚠️ 请先**人工读一遍**规划表，再执行：bash stages/30_confirm.sh")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
