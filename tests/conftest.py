#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""测试公共夹具：造可重复的假数据目录

所有测试都在临时目录里跑，**绝不碰真实用户数据**。
"""
from __future__ import annotations

import json
import tempfile
from pathlib import Path

try:
    import zstandard as zstd
except ImportError:
    zstd = None


def need_zstd() -> None:
    """缺 zstandard 时**显式跳过并说明原因**，不是默默失败。

    🔴 为什么不是直接 assert 失败：
       缺依赖和"逻辑写错了"是两种完全不同的红。混在一起会让人
       对着 9 条红色测试查代码，实际原因是 pip 没装上。
       CI 里 `Install deps` 那一步会先 hard fail，测试侧再兜一层
       skip，保证本地缺依赖时也不会误判成代码 bug。
    """
    if zstd is None:
        import pytest
        pytest.skip("需要 zstandard（本项目必需依赖）：pip install zstandard")


def tmpdir(prefix: str = "amtest_") -> Path:
    return Path(tempfile.mkdtemp(prefix=prefix))


def make_workbuddy(root: Path, sessions: list[tuple[str, int]]) -> Path:
    """造一个 WorkBuddy 结构的源目录。

    sessions: [(session_id, 记录条数), ...]  session_id 用**裸 uuid**，与真实一致。
    """
    proj = root / "projects" / "c-Users-alice-workspace"
    proj.mkdir(parents=True, exist_ok=True)
    for sid, n in sessions:
        lines = []
        for i in range(n):
            rec = {
                "type": "message",
                "sessionId": sid,
                "timestamp": 1700000000000 + i,
                "message": {"role": "user", "content": f"msg {i}"},
            }
            lines.append(json.dumps(rec, ensure_ascii=False))
        (proj / f"{sid}.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return root


def make_dsh_session(sessions_root: Path, sid: str, events: int,
                     workspace_dir: str = "enc-ws") -> Path:
    """造一个 DSH 多帧压缩会话。**帧 0 只有 header**，与真实一致。"""
    if zstd is None:
        raise RuntimeError("需要 zstandard")
    d = sessions_root / workspace_dir / sid
    d.mkdir(parents=True, exist_ok=True)
    out = d / "session.v4.jsonl.zstd"
    header = {"type": "session", "version": 4, "id": sid,
              "createdAt": 1700000000000, "cwd": "/tmp/ws"}
    body = "".join(
        json.dumps({"type": "user/message", "seq": i, "time": 1700000000000 + i,
                    "data": {"text": f"e{i}"}}, ensure_ascii=False) + "\n"
        for i in range(events)
    )
    cctx = zstd.ZstdCompressor(level=10, write_checksum=True)
    with open(out, "wb") as f:
        w = cctx.stream_writer(f)
        w.write((json.dumps(header, ensure_ascii=False) + "\n").encode())
        w.flush(zstd.FLUSH_FRAME)          # ← 帧 0 只有 header
        if body:
            w.write(body.encode())
            w.flush(zstd.FLUSH_FRAME)
        w.close()
    return out
