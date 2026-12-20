#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""回归测试 · 多帧压缩流读取

**这是本项目最重要的一组测试**，因为它守的是 P1 那个会毁数据的坑：
用 `decompressobj().decompress()` 读多帧流，会把完整会话读成空壳。
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest                                    # noqa: E402

from lib import sessionlog                       # noqa: E402
from tests.conftest import make_dsh_session, tmpdir, need_zstd   # noqa: E402


def setup_module(module):
    """整个模块都依赖 zstandard：缺了就 skip，别伪装成逻辑错误。"""
    need_zstd()


@pytest.mark.parametrize("events", [0, 1, 19, 500, 7431])
def test_count_events_across_frames(events):
    """N 条事件就要数出 N 条 —— 不管 N 是多少、不管是不是多帧。"""
    need_zstd()
    root = tmpdir()
    sid = "session-aaaaaaaa-0000-0000-0000-000000000000"
    p = make_dsh_session(root, sid, events)
    assert sessionlog.count_events(p) == events


def test_first_frame_is_header_only():
    """帧 0 必须恰好只装一行 header（这是写端硬约束）。"""
    need_zstd()
    root = tmpdir()
    p = make_dsh_session(root, "session-bbbb", 100)
    raw = p.read_bytes()

    import zstandard as zstd
    o = zstd.ZstdDecompressor().decompressobj()
    first = o.decompress(raw)               # 只解第一段
    lines = [l for l in first.decode().splitlines() if l.strip()]
    assert len(lines) == 1, "帧 0 应该只有一行 header"
    assert '"type": "session"' in lines[0]

    # 而跨帧读必须拿到全部
    full = sessionlog.read_all(p)
    assert len(full) > len(first) * 10


def test_decompressobj_would_be_wrong():
    """反证：错误读法确实只能拿到 header。

    这条测试的意义是证明 P1 的根因分析是对的 —— 如果哪天
    `decompressobj().decompress()` 开始跨帧了，这条会挂，
    提醒我们回去重读 pitfalls.md。
    """
    need_zstd()
    import zstandard as zstd
    root = tmpdir()
    p = make_dsh_session(root, "session-cccc", 200)
    raw = p.read_bytes()

    wrong = zstd.ZstdDecompressor().decompressobj().decompress(raw)
    right = sessionlog.read_all(p)

    assert len(wrong) < 1000, "错误读法应该只拿到很短的 header"
    assert len(right) > len(wrong) * 20, "正确读法应该拿到多得多的内容"


def test_size_is_not_event_count():
    """文件大小与事件数不成比例 —— 这正是不能用大小判断内容量的原因。"""
    need_zstd()
    root = tmpdir()
    small = make_dsh_session(root / "a", "session-dddd", 19)
    big = make_dsh_session(root / "b", "session-eeee", 7431)

    assert small.stat().st_size < big.stat().st_size
    assert sessionlog.count_events(small) == 19
    assert sessionlog.count_events(big) == 7431
    # 大小差 50 倍，事件数差 390 倍 —— 不成比例
    ratio_size = big.stat().st_size / small.stat().st_size
    ratio_events = 7431 / 19
    assert ratio_events > ratio_size


def test_read_header():
    root = tmpdir()
    p = make_dsh_session(root, "session-ffff", 5)
    h = sessionlog.read_header(p)
    assert h is not None
    assert h["type"] == "session"
    assert h["id"] == "session-ffff"
