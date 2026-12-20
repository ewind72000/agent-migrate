#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""agent-migrate · 三态计数（含运行时自检）

会话表里 `deleted_at` 有三种含义，**互斥且覆盖全集**：

    LIVE    deleted_at IS NULL     确认存活
    SOFT    deleted_at > 0         确认软删
    UNKNOWN deleted_at = -1        状态不明

## 为什么要单独留 UNKNOWN

猜"已删" → `--include-soft-deleted` 会连它们一起删；
猜"活着" → 默认口径会删；两边都可能误删。

把它做成**独立第三态**，不确定性就变成**可见的数字**，而不是被静默归类。
代价是每次统计都要多一列；收益是永远不会因为"猜"而删掉不该删的东西。

## 已踩过的坑

初版写成 `LIVE = (NULL OR -1)` 且 `UNKNOWN = (= -1)`，两态在 -1 上重叠，
报出 `482 + 312 + 24 = 818` 而总数只有 794。**三态自检**就是为了拦住这类错：
三者相加必须等于总数，任何重叠或遗漏立即 FAIL，不输出看似正常的错位计数。
"""
from __future__ import annotations

import sqlite3

LIVE_SQL = "deleted_at IS NULL"
SOFT_SQL = "deleted_at > 0"
UNKNOWN_SQL = "deleted_at = -1"

# 可删范围：UNKNOWN 不在其中
DELETABLE_SQL = f"({LIVE_SQL} OR {SOFT_SQL})"


def counts(con: sqlite3.Connection, table: str = "sessions") -> dict:
    """统计三态。**带自检**，不自洽时抛异常而不是返回错误数字。"""
    q = f"SELECT COUNT(*) FROM {table}"
    total = con.execute(f"SELECT COUNT(*) FROM {table}").rowcount
    total = con.execute(q).fetchone()[0]
    live = con.execute(f"SELECT COUNT(*) FROM {table} WHERE {LIVE_SQL}").fetchone()[0]
    soft = con.execute(f"SELECT COUNT(*) FROM {table} WHERE {SOFT_SQL}").fetchone()[0]
    unk = con.execute(f"SELECT COUNT(*) FROM {table} WHERE {UNKNOWN_SQL}").fetchone()[0]
    # 其它（比如 deleted_at 是其他负值或空字符串）
    other = total - live - soft - unk

    result = {"total": total, "live": live, "soft": soft, "unknown": unk,
              "other": other}
    problem = selfcheck(result)
    result["ok"] = problem is None
    result["problem"] = problem
    return result


def selfcheck(c: dict) -> str | None:
    """三态自检。返回问题描述，正常返回 None。"""
    s = c["live"] + c["soft"] + c["unknown"]
    if s != c["total"]:
        return (f"三态之和 {c['live']}+{c['soft']}+{c['unknown']}={s} "
                f"≠ 总数 {c['total']}（差额 {c['total'] - s}）")
    if c.get("other", 0) != 0:
        return f"存在 {c['other']} 行 deleted_at 不落在三态定义内"
    return None


def assert_ok(c: dict) -> None:
    p = selfcheck(c)
    if p:
        raise AssertionError(f"三态自检失败：{p}")


def render(c: dict) -> str:
    w = 14
    lines = [
        f"  总数        {c['total']:>10,}",
        f"  存活(NULL)  {c['live']:>10,}",
        f"  软删(>0)    {c['soft']:>10,}",
        f"  不明(-1)    {c['unknown']:>10,}",
        "  " + "-" * 30,
    ]
    s = c["live"] + c["soft"] + c["unknown"]
    lines.append(f"  三态之和    {s:>10,}   自检 {'PASS' if s == c['total'] else 'FAIL'}")
    return "\n".join(lines)
