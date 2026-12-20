#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""agent-migrate · 人工确认闸门

三段式确认的设计目标：**让"上次的确认"不能给"这次"用。**

## 为什么需要它

最初的实现只记录四个布尔量（"我确认了源文件 757 个"……），不绑任何具体对象。
后果：跑过一次迁移、若干天后重跑，`state/confirm.json` 还在，`--apply` 直接
放行 —— 而这次要覆盖的可能是**另一批**目标数据。

## 做法

确认记录里必须写入**指纹**：

  · `plan_fingerprint` —— 规划内容的哈希（源路径、目标路径、文件数、总字节）
  · `workspace_root`   —— 本次落点

`require()` 时逐项比对，任何一项不匹配都拒跑。

## 还有一层

`confirmed_by` 必须是 `interactive-tty`。这防止 Agent 用脚本伪造一份确认文件
（它当然会写得"很像"，但拿不到 tty）。
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from datetime import datetime, timezone

from . import ui
from .paths import norm

CONFIRM = ui.STATE / "confirm.json"
DSH_CONFIRM = ui.STATE / "dsh_confirm.json"


def fingerprint(obj) -> str:
    """对规划内容取指纹。键排序后序列化，保证同内容同指纹。"""
    blob = json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:32]


def _require_tty_origin(rec: dict, what: str) -> None:
    if rec.get("confirmed_by") != "interactive-tty":
        ui.fail(f"{what} 确认记录不是由交互式终端产生的，拒绝执行。\n"
                f"         请在真实终端里重新执行确认脚本。")


def write(path: Path, *, payload: dict, ws_root: str | Path | None = None,
          extra: dict | None = None) -> None:
    """写入确认记录。**只有交互式终端能调用成功。**"""
    if not ui.is_tty():
        ui.fail("当前 stdin 不是终端，不能产生确认记录。\n"
                "         请在 SSH / 本地交互式终端里执行。")
    rec = {
        "confirmed_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "confirmed_by": "interactive-tty",
        "fingerprint": fingerprint(payload),
    }
    if ws_root is not None:
        rec["workspace_root"] = norm(ws_root)
    if extra:
        rec.update(extra)
    ui.save_json(path.name, rec)


def require(path: Path, *, payload: dict, ws_root: str | Path | None = None,
            label: str = "写入") -> dict:
    """校验确认记录。不符即 fail。"""
    p = ui.STATE / path.name
    if not p.is_file():
        ui.fail(f"没有{label}确认记录：{p}\n"
                f"         请先跑对应的 confirm 脚本（必须人在终端执行）。")
    try:
        rec = json.loads(p.read_text(encoding="utf-8"))
    except Exception as e:
        ui.fail(f"{label}确认记录读不出来：{p}（{e}）")

    _require_tty_origin(rec, label)

    want = fingerprint(payload)
    got = rec.get("fingerprint")
    if got != want:
        ui.fail(f"""{label}确认的规划与当前不一致，拒绝执行！
         确认时的指纹：{got}
         当前的指纹  ：{want}
         说明：源、目标或文件清单已经变了。请重新跑规划与确认。""")

    if ws_root is not None:
        w = norm(ws_root)
        g = rec.get("workspace_root")
        if not g:
            ui.fail(f"{label}确认记录缺少 workspace_root（旧版格式）。\n"
                    f"         删除 {p} 后重新确认。")
        if norm(g) != w:
            ui.fail(f"""{label}确认绑定的工作区与本次不一致，拒绝执行！
         确认时：{norm(g)}
         本次  ：{w}""")
    return rec
