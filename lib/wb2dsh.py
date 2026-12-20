#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
wb2dsh_migrate.py — WorkBuddy 资产迁移到 DeepSeek Harness（DSH）

场景：新电脑只装 DSH，不装 WorkBuddy。把旧机 ~/.workbuddy/ 的资产迁到 ~/.dsh/。

已实测确认的 DSH 数据结构（2026-12-19 验证）：
  ~/.dsh/
  ├── sessions/<编码cwd>/session-<uuid>/session.v4.jsonl.zstd   ← zstd 压缩的 JSONL
  ├── storages/workspace.json                                    ← 工作区注册表
  ├── attachments/  profiles/  bot/  dsh-market/ ...

编码规则（已逆向验证）：
  路径 → 目录名：'\\' 和 '/' → '-'，':' 丢弃，非 ASCII → ~XXXX（4位大写十六进制），首尾加 '--'
  例：C:\\Users\\alice\\Documents\\ws → --C-Users-~5510~7FFC~6587-Documents-ws--

DSH 会话事件模型（v4）：
  首行 {"type":"session","version":4,"id":...,"cwd":...}  无 seq/time
  后续 {"type":<事件名>,"seq":N,"time":ms,"data":{...}}
  核心事件：turn/start, user/message, step/start, assistant/message,
            step/end, turn/end, session/title, permission/preset, sandbox/mode, approval/policy

不可迁移的资产（DSH 无对应概念）：
  - 定时任务 automations（DSH 无调度器）
  - MCP 连接器状态与凭证（DSH 用自己的连接器体系）
  - WorkBuddy 技能包 skills/（DSH 有自己的技能/插件体系，格式不同）
  - 记忆/身份文件（需人工改写为 DSH 的 system prompt 或 context）

可迁移：
  - 会话历史（正文可转，工具调用明细降级为文本）
  - 工作区文件（直接从产物包解压）

用法：
    # ① 体检：看能迁多少
    python wb2dsh_migrate.py --inspect

    # ② 转换全部会话到 DSH（自动登记 workspace.json）
    python wb2dsh_migrate.py --apply --dsh-root ~/.dsh --workspace-path "C:/Users/xxx/dsh-work"

    # ③ 只转指定任务最近 7 天（配合裁剪脚本先裁好）
    python wb2dsh_migrate.py --apply --days 7

    # ④ 只转单个文件
    python wb2dsh_migrate.py --single <wb.jsonl> --apply

────────────────────────────────────────────────────────────────────────
v2.14 内容守恒总账（本版核心，对应 DSH v2.13 复核报告 P0×2 / P1×1 / P2×3）
────────────────────────────────────────────────────────────────────────
真实语料 757 源文件 / 752 可转换，四类数字各归其位，互相可验算：

  1. schema 未通过        0        结构不合法（v4 合约）
  2. 内容丢失             5 会话   结构合法但源内容没一一落地（v2.14 新门槛）
                                    · 3 条尾部挂起 reasoning（236/2932/9382 字符）
                                    · 2 条结果先于调用、到收尾仍未等到调用行
                                    （672 字符 Shell 输出 / 3575 字符脚本正文）
  3. 重复上报            13 条     同一 callId 下**同文**重复，源数据自身问题
  4. 源不可编码           1 字符    lone surrogate（GBK 半字），自动按 U+FFFD 落盘

字符级独立复算（不经本脚本记账，直接比源与输出）：
  结果      源 128,099 条 → 输出 128,328 条
  reasoning 源 56,340 块 / 75,487,092 字符 → 输出 56,337 块 / 74,474,542 字符
  差额 12,550 字符，与上面「内容丢失」的 3 条尾部 reasoning 完全对得上。

本版修的六件事：
  P0-1  `_res_dup` 从「第 N+1 条即重复」改「按文本判重复」；孤立结果全部进
        content_loss；`--inspect` 接入同一守恒门槛并返回非零
  P0-2  reasoning 从单槽覆盖改队列，尾部挂起 flush 记账
        （字符差 622,549 → 12,550，受影响会话 13 → 3）
  P1-1  `<system-reminder>` 剥除比例异常时记账，不再无声吞正文
  P2-1  inspect 输出拆项，不再把内容丢失混进「丢弃非消息行」
  P2-2  apply 汇总把「schema 未通过」与「内容守恒拦截」分开列
  P2-3  回归改为断言文本/字符守恒，不再只数调用个数
  另修两处实跑才暴露的产物缺陷（DSH 报告未覆盖）：
        · `_replace_placeholder` 返回 False 时结果被静默吞掉
        · 源含 U+0085/U+2028/U+2029 时 JSONL 被切成多行（产物损坏）
        · 源含 lone surrogate 时 `--apply` 在 encode 处直接崩溃
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import shutil
import sys
import time
import uuid
from pathlib import Path

try:
    import zstandard as zstd
except ImportError:
    print("[FAIL] 需要 zstandard 库：python -m pip install zstandard")
    sys.exit(2)


# WorkBuddy 中无 DSH 对应概念、直接丢弃的行类型
DROP_TYPES = {
    "file-history-snapshot",
    "reasoning",
    "ai-title",
    "resend-fork-notice",
    "session-meta",
}


def human(n: float) -> str:
    for u in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or u == "TB":
            return f"{n:.1f} {u}" if u != "B" else f"{int(n)} B"
        n /= 1024.0
    return f"{n:.1f} TB"


def norm_path(p: str) -> str:
    """路径归一化：反斜杠→正斜杠，折叠重复分隔符，去尾斜杠。用于比较与编码。"""
    q = p.replace("\\", "/")
    while "//" in q:
        q = q.replace("//", "/")
    if len(q) > 1:
        q = q.rstrip("/")
    return q


def win_path(p: str) -> str:
    """写进 header.cwd 的形式：与真实 DSH 一致用反斜杠（Windows）。"""
    q = norm_path(p)
    return q.replace("/", "\\") if len(q) > 2 and q[1] == ":" else q


def encode_cwd(path: str) -> str:
    """工作目录编码 —— 对齐 DSH 原生 projectKey。

    规则（用本机 DSH 真实生成的目录名反向验证通过）：
      1. 把 / \\ : 的连续段折叠成一个 '-'
      2. 其它不属于 [A-Za-z0-9._-] 的字符编码为 '~' + 4 位大写十六进制
      3. 剥掉开头的连续 '-'
      4. 截断到 251 字符
      5. 首尾各包 '--'

    验证样本：
      C:\\Users\\alice\\.dsh\\bot\\workspace
        -> --C-Users-~5510~7FFC~6587-.dsh-bot-workspace--   （与 DSH 实际目录名一致）
      /vol1/@apphome/trim/data/home/.dsh
        -> --vol1-~0040apphome-trim-data-home-.dsh--        （'@' 编码为 ~0040）
      /home/even/.dsh-work
        -> --home-even-.dsh-work--                          （不是三连横杠）
    """
    s = path.replace("\\", "/")
    s = re.sub(r"[/\\:]+", "-", s)          # 分隔符与冒号连续段 -> 单个 '-'
    out = []
    for ch in s:
        if re.match(r"[A-Za-z0-9._\-]", ch):
            out.append(ch)
        else:
            out.append("~%04X" % ord(ch))   # 非 ASCII 与 @ 等特殊字符统一编码
    r = "".join(out).lstrip("-")[:251]     # 剥前导 '-' 并截断
    return "--" + r + "--"


def _usage_of(rec) -> dict:
    """从 WorkBuddy 记录的 providerData.rawUsage 提取 token 用量。

    DSH 原生 assistant/message.data 带 usage 字段：
      {"inputTokens": N, "outputTokens": N, "totalTokens": N}
    缺失该字段可能影响渲染/统计，统一补上（取不到就给 0）。
    """
    u = {}
    pd = rec.get("providerData") or {}
    if isinstance(pd, dict):
        ru = pd.get("rawUsage") or {}
        if isinstance(ru, dict):
            u = ru
    inp = u.get("prompt_tokens") or u.get("inputTokens") or 0
    outp = u.get("completion_tokens") or u.get("outputTokens") or 0
    tot = u.get("total_tokens") or u.get("totalTokens")
    if tot is None:
        tot = (inp or 0) + (outp or 0)
    return {"inputTokens": inp, "outputTokens": outp, "totalTokens": tot}


def text_of(content) -> str:
    """WorkBuddy content 数组 → 纯文本。

    只处理真正的文本块。tool_use / tool_result 在 WorkBuddy 源里是**独立的
    function_call / function_call_result 记录**，不嵌在 content 里，因此这里
    **不做任何截断**，也**不再拼 [tool_use] 假文本**——它们由 convert() 映射成
    结构化的 tool/call 与 tool/result 事件。
    """
    if isinstance(content, str):
        return content
    parts = []
    if isinstance(content, list):
        for c in content:
            if not isinstance(c, dict):
                continue
            t = c.get("type")
            if t in ("input_text", "output_text", "text"):
                parts.append(c.get("text", "") or "")
            elif t in ("tool_result", "tool_use"):
                # 兼容老格式：极少数历史记录把工具内容嵌在 content 里。
                # 保留为文本兜底，不截断。
                v = c.get("content") if t == "tool_result" else c.get("input")
                s = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)
                parts.append(f"[{t} {c.get('name', '')}] {s}")
    return "\n".join(p for p in parts if p)


def real_user_text(content) -> str:
    """取真实用户文本，跳过被 <system-reminder>/<user_query> 包裹的注入块。

    WorkBuddy 的 user 消息里常混入 <system-reminder data-role="user-context"> 等
    上下文注入，以及 <user_query>…</user_query> 任务包裹。整条都是包裹块时要继续
    往下找。返回空串表示本条无有效用户文本。

    ⚠️ 已知边界（DSH v2.13 复核报告 P1-1）：
      本函数按**任意位置**剥除 `<system-reminder>` 块。如果用户正文本身就是在
      引用/讨论这个标签（例如让 AI 分析一段含有该标签的日志），正文会被一并剥掉。
      实测 757 会话真实语料：剥除后剩 <=10 字符而原文超 200 字符的「高危误伤」
      **为 0 条**，纯注入块占绝大多数（6505 条剥除中无一例外都是 data-role
      注入），所以这条规则在当前语料上安全。
      但不把它当成"永不发生"：调用方用 `real_user_text_diag()` 拿到剥除前的
      长度，剥除比例异常时会记进 content_loss，而不是默默吞掉。
    """
    return real_user_text_diag(content)[0]


def real_user_text_diag(content):
    """返回 (清洗后文本, 原文长度, 剥除掉的字符数)。

    用于把「剥除」这件事变成可判读的数字，而不是无声处理。
    """
    raw = text_of(content)
    if not raw:
        return "", 0, 0
    s = raw.strip()
    # 整条被 system-reminder 包裹 → 无有效用户文本
    if s.startswith("<system-reminder") and s.rstrip().endswith("</system-reminder>"):
        return "", len(s), len(s)
    # <user_query> 只剥标签、保留内容
    s = re.sub(r"</?user_query>", "", s)
    # 混合情况：剥掉所有 system-reminder 块后取剩余
    out = []
    depth = 0
    i = 0
    while i < len(s):
        if s.startswith("<system-reminder", i):
            j = s.find(">", i)
            if j < 0:
                break
            depth += 1
            i = j + 1
            continue
        if s.startswith("</system-reminder>", i) and depth > 0:
            depth -= 1
            i += len("</system-reminder>")
            continue
        if depth == 0:
            out.append(s[i])
        i += 1
    cleaned = "".join(out).strip()
    return cleaned or "", len(raw), max(0, len(raw) - len(cleaned))


def pick_title(recs) -> str:
    """会话标题：优先 ai-title，其次第一条真实用户文本。"""
    for r in recs:
        if r.get("type") == "ai-title" and r.get("aiTitle"):
            return str(r["aiTitle"])[:80]
    for r in recs:
        if r.get("type") == "message" and r.get("role") == "user":
            t = real_user_text(r.get("content"))
            if t:
                return t.replace("\n", " ")[:40]
    return ""


def load_wb(path: Path):
    recs = []
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                recs.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return recs


# 🔴 v2.14（本条为本轮实跑 --apply 时发现的新缺陷，DSH v2.13 报告未覆盖）
#
# `open(..., errors="replace")` 并不能消掉所有非法字节：当源文件里存在被截断的
# 多字节序列（真实语料 `c8ae6d08` 记录的 [245] 号结果里就有一处 GBK 半字），
# Python 会解出 **lone surrogate**（U+DC80–U+DCFF）。这类码位在 str 里合法，
# `json.dumps` 也不报错，但 `str.encode("utf-8")` 会抛
#     UnicodeEncodeError: surrogates not allowed
# 结果就是 `--apply` 跑到一半**直接崩溃**，会话文件写不出来。
# 更隐蔽的是：`--inspect` 只做校验不写盘，所以体检阶段**发现不了**这个问题——
# 又一次「体检全绿、执行崩掉」。实测 757 会话里有 1 个（c8ae6d08）。
#
# 对策分两步，都不改变正常内容：
#   1. 写出前对整条事件流做一次清洗（sanitize），把 lone surrogate 换成 U+FFFD，
#      与 `errors="replace"` 的语义一致，且保证可编码。
#   2. `--inspect` 阶段同样执行清洗并统计命中数，让这类源损坏在体检时就可见。
_SURROGATE_RE = re.compile(r"[\ud800-\udfff]")


def _scrub(s: str) -> str:
    """把 lone surrogate 替换成 U+FFFD。正常字符串原样返回。"""
    if not isinstance(s, str):
        return s
    try:
        s.encode("utf-8")
        return s
    except UnicodeEncodeError:
        return _SURROGATE_RE.sub("\ufffd", s)


def sanitize_jsonable(obj, counter=None):
    """递归清洗一个 JSON 可序列化对象里的 lone surrogate。

    counter 传一个 list 时，每替换一个字符就 counter[0] += 1，
    调用方可据此判断"这条会话的源数据存在损坏"。
    """
    if isinstance(obj, str):
        if counter is None:
            return _scrub(obj)
        try:
            obj.encode("utf-8")
            return obj
        except UnicodeEncodeError:
            counter[0] += len(_SURROGATE_RE.findall(obj))
            return _SURROGATE_RE.sub("\ufffd", obj)
    if isinstance(obj, dict):
        return {k: sanitize_jsonable(v, counter) for k, v in obj.items()}
    if isinstance(obj, list):
        return [sanitize_jsonable(v, counter) for v in obj]
    return obj


# 斜杠命令的本地回声：WorkBuddy 把 `<command-name>…`、`<command-args>…`、
# `<local-command-stdout>…`、`<local-command-stderr>…` 存成 role=user 的 message。
# 它们不是用户回合，不能触发 turn 边界（否则会截断还开着的工具调用）。
_SLASH_ECHO_RE = re.compile(
    r"^</?(command-name|command-args|command-message|local-command-stdout"
    r"|local-command-stderr|local-command-caveat)\b")


def convert(recs, cwd: str, title: str | None = None):
    """WorkBuddy 记录 → DSH (header, events, stat)。"""
    if not recs:
        return None, [], {"turns": 0, "dropped": 0, "skipped": True}

    sid = recs[0].get("sessionId") or str(uuid.uuid4())
    dsh_sid = sid if sid.startswith("session-") else f"session-{sid}"
    t0 = recs[0].get("timestamp") or int(time.time() * 1000)

    header = {
        "type": "session", "version": 4, "id": dsh_sid,
        "createdAt": t0, "cwd": win_path(cwd),
        "isSeeded": False, "delegationDepth": 0, "agentPreset": "standard",
    }

    events = []
    seq = [0]

    def emit(etype, data, ts=None):
        events.append({"type": etype, "seq": seq[0],
                       "time": ts or t0, "data": data})
        seq[0] += 1

    # ── 【callId 确定性重映射】源数据里的 callId 不唯一 ──────────────
    #
    # 实测（v2.11 复核）：756 个源会话里有 5 个的 callId 在同一会话内重复，
    # 最严重的一个（90a28fc0）3003 次调用里有 232 个重复键，单键最多出现 3 次。
    # 原因是 WorkBuddy 用 "functions.<Tool>:<索引>" 当键，而索引在
    # 重试 / 分叉 / 多步流水线里会被重用，同一会话于是撞键。
    #
    # 直接沿用源 callId 会让 DSH 判「重复声明 tool-call」并拒绝整条会话，
    # 而转换器只是静默跳过 → 这几个会话根本没被迁移（v2.11 的 P0-1）。
    #
    # 修法：给每个「调用」分配一个事件级唯一 id，结果侧**沿用它所配对的
    # 那个调用**的 id。
    #
    # 关键点（第一版写错过，这里记下来）：
    #   ✗ 错法：让调用和结果各自按「第几次出现」独立编号。
    #     源里 30 条函数里调用的 key 是 "functions.Read:88"，但结果的 key
    #     是 "call_xxx"（WorkBuddy 两种 key 混用），两侧命中次数不同 →
    #     调用拿到 "X"，结果拿到 "X#1"，全体 3003 条结果全部配不上，
    #     退化成「回退到最近未结算调用」的启发式，sourceEventSeqs 也全丢。
    #   ✓ 对法：只对**调用侧**做去除重复（occurrence 编号），
    #     结果侧按源里的先后顺序 FIFO 认领同名调用。这样：
    #       · 事件级 id 天然唯一（同一会话内不会重复声明）；
    #       · 结果与调用精确配对，不依赖启发式；
    #       · name/arguments 校验来自同一条源记录，必然一致。
    # 分配只依赖源记录顺序，是纯函数式的，重跑结果一致。
    #
    # 【两条不变量，缺一不可】
    #   ① 事件级 callId 在一个会话内唯一 → 否则 DSH 判「重复声明 tool-call」
    #   ② 结果必须挂到它自己那次调用的 id 上 → 否则真实结果丢失/错配
    # 只满足①（每个调用都加后缀）会破坏②：结果侧无法反推该用哪个后缀。
    # 只满足②（都挂首个同名调用）会破坏① 并让第 2 次调用的结果顶替第 1 次。
    # 做法：调用侧按「同名调用第几次出现」编号，结果侧按源顺序依次消费
    # 同名调用的编号列表——两侧用同一套编号，天然既唯一又对得上。
    # 【结果先于调用】URL 场景里源数据确实存在乱序：结果行排在调用行前面。
    # 处理办法是两遍扫描——先用「该键一共会有几次调用」把编号定死，再正式
    # 分配 id。这样编号与谁先出现无关，两侧必然对得上，也不出现 "A#1" 这种
    # 本该是 "A" 的错位命名。
    _call_total = {}
    for _r in recs:
        if _r.get("type") == "function_call":
            _k = _r.get("callId") or _r.get("id") or ""
            if _k:
                _call_total[_k] = _call_total.get(_k, 0) + 1

    _call_no = {}          # 源 callId → 已分配的调用序号
    call_pending = {}      # 源 callId → 尚未被结果认领的「占位槽」列表
    callid_remap = {}      # 源记录下标 → 事件级 callId（调用与配对结果共用）

    # ── 统一 ID 分配器（v2.13，对应 DSH v2.12 复核报告 §2.3）───────────
    # 旧实现的缺陷：源键与生成键（`A#n` / `orphan-N`）**共用命名空间却没有冲突
    # 检查**。源里本来就存在 `A#1` 时，第二个 `A` 仍会生成 `A#1`（schema 能拦住，
    # 但合法输入无法转换）；源真实 ID 恰好叫 `orphan-4` 时，缺 ID 的调用会抢走
    # 这个名字，导致真实结果被挂错、自己那条静默丢失（schema=0，看不出来）。
    # 现在：先把**全部真实源键**登记进 used_ids 占位，生成键必须避开它们。
    _used_ids: set[str] = set()
    for _r0 in recs:
        if _r0.get("type") == "function_call":
            _k = _r0.get("callId") or _r0.get("id") or ""
            if _k:
                _used_ids.add(_k)
        elif _r0.get("type") == "function_call_result":
            _k = _r0.get("callId") or ""
            if _k:
                _used_ids.add(_k)

    # 缺 callId 的调用/结果共用同一个配对域（对应复核报告 §2.2）：
    # 旧实现在调用侧用 `orphan-{调用下标}`、结果侧用 `orphan-{结果下标}`，
    # 两套下标不同 → 永远配不上 → 真实结果进 early_results 后被静默 clear()，
    # 调用再被 repair_unresolved 补成 interrupted 占位，schema 却是 0。
    _noid_slots: list[dict] = []   # 缺 ID 的调用槽：{"cid","waiting","taken"}

    def _new_generated_id(prefix: str, n: int) -> str:
        """生成一个不与任何真实源键、且不与已分配生成键冲突的 ID。"""
        cid = f"{prefix}{n}"
        while cid in _used_ids:
            n += 1
            cid = f"{prefix}{n}"
        _used_ids.add(cid)
        return cid

    def _reg_call(idx, raw_cid):
        if not raw_cid:
            # 缺 ID 的调用：同样按「最早尚未被认领的无 ID 槽」规则
            for s in _noid_slots:
                if s.get("waiting"):
                    s["waiting"] = False
                    callid_remap[idx] = s["cid"]
                    return
            cid = _new_generated_id("orphan-", len(_noid_slots) + 1)
            callid_remap[idx] = cid
            _noid_slots.append({"cid": cid, "waiting": False})
            return
        slot = call_pending.setdefault(raw_cid, [])
        # 若该键已有「结果先到」留下的占位槽，直接认领最早那个，
        # 这样调用与它的结果共用同一个 id（不会出现 A#1 错位）。
        for si, s in enumerate(slot):
            if s.get("waiting"):
                s["waiting"] = False
                callid_remap[idx] = s["cid"]
                return
        n = _call_no.get(raw_cid, 0)
        _call_no[raw_cid] = n + 1
        if n == 0:
            # 首次出现：直接用源键（源键已登记在 _used_ids，不会与生成键冲突）
            cid = raw_cid
        else:
            cid = _new_generated_id(f"{raw_cid}#", n)
        callid_remap[idx] = cid
        slot.append({"cid": cid, "waiting": False})

    def _take_result(idx, raw_cid):
        """把一次结果认领到最早那个尚未被认领的同名调用上。"""
        if not raw_cid:
            # 缺 ID 的结果：优先认领「调用已出现、结果还没来」的无 ID 槽
            for s in _noid_slots:
                if not s["waiting"] and not s.get("taken"):
                    s["taken"] = True
                    callid_remap[idx] = s["cid"]
                    return
            # 该无 ID 调用还没出现（乱序）：先建"等调用"的占位槽
            # v2.13：必须能容纳**多个**等待中的无 ID 结果（报告 §2.2 的
            # 「两对缺 ID 且结果先于调用」用例）。旧版只复用一个 waiting 槽，
            # 第二个结果会另建新槽，导致槽数与调用数错位。
            _waiting = [s for s in _noid_slots if s["waiting"] and not s.get("taken")]
            if _waiting:
                s = _waiting[0]
                s["taken"] = True
                callid_remap[idx] = s["cid"]
                return
            cid = _new_generated_id("orphan-", len(_noid_slots) + 1)
            callid_remap[idx] = cid
            _noid_slots.append({"cid": cid, "waiting": True, "taken": True})
            return
        slot = call_pending.setdefault(raw_cid, [])
        # 1) 优先认领「调用已出现、结果还没来」的槽
        for s in slot:
            if not s["waiting"] and not s.get("taken"):
                s["taken"] = True
                callid_remap[idx] = s["cid"]
                return
        # 2) 该键的调用还没出现（乱序）：先建一个"等调用"的占位槽
        if _call_no.get(raw_cid, 0) < _call_total.get(raw_cid, 0) \
                or not any(s["waiting"] for s in slot):
            n = _call_no.get(raw_cid, 0)
            if n < _call_total.get(raw_cid, 0):
                cid = raw_cid if n == 0 else _new_generated_id(f"{raw_cid}#", n)
                _call_no[raw_cid] = n + 1
                slot.append({"cid": cid, "waiting": True, "taken": True})
                callid_remap[idx] = cid
                return
        # 3) 调用数已用尽 → 重复上报的结果，交回去重逻辑丢弃
        callid_remap[idx] = None

    for _i, _r in enumerate(recs):
        _t = _r.get("type")
        if _t == "function_call":
            _reg_call(_i, _r.get("callId") or _r.get("id") or "")
        elif _t == "function_call_result":
            _take_result(_i, _r.get("callId") or "")

    # 【结果去重】同一 callId 的结果可能重复上报，而调用只有一次。
    # 实测 90a28fc0 idx=224/225/226 三条调用之后，227-229 与 230-232 是
    # **同一批结果的第二次上报**（文本都是 "Interrupted by user"）。
    # DSH 的 tool/call 只能结算一次，重复的 tool/result 无处安放：
    #   · 若都发出去，第二条会挂到"已结算"的调用上并被 relationships 判违规；
    #   · 若走 fallback 挂到别的调用，会污染另一条调用的真实结果。
    # 因此：每个事件级 callId 只认第一条结果，其余丢弃并计入 dropped。
    #
    # 🔴 v2.13 修正（对应 DSH v2.12 复核报告 §2.1）：
    # 旧版这里 `if _cid is None: continue`，把「映射为 None 的多余结果」**跳过了去重**，
    # 于是它落到主循环里配不上任何未结算调用，再被 fallback 挂到最近一条别的调用上。
    # 现在改成：按**源 raw callId** 分组去重，与 `callid_remap` 是否给出 None 无关。
    # 这样「A 重复上报 3 条、调用只有 1 条」的第 2、3 条会被正确识别为重复上报
    # 并静默丢弃（这是源数据自身的问题，不算内容丢失），而不是跑去污染 B。
    # 🔴 v2.14 重写（对应 DSH v2.13 复核报告 P0-1）
    #
    # v2.13 的写法是「该 raw 键第 N+1 条起就一定是重复上报」，然后主循环直接
    # `dropped += 1; continue`——**不记 content_loss**。这条判据是错的：
    # 「结果条数 > 调用条数」不等于「多出来的就是重复」。真实数据实测：
    #   757 会话里有 13 条结果落在「超出调用数」区间，
    #   其中 11 条确是同文 `Interrupted by user`（可视为重复上报），
    #   **2 条是不同文本的真实输出**（672 字符 Shell 输出、3575 字符脚本正文），
    #   它们被静默丢弃，而 content_loss 全为 0、inspect exit 0。
    #
    # 新判据：**按调用额度 + 出现次序**，不按文本、也不只看条数。
    #
    # 🔴 v2.15 重写（对应 DSH v2.14 复核报告 P0-A）
    #
    # v2.14 写的是「同一 raw 键下同一文本第二次出现 → 判重复上报」。这条判据
    # 同样错了，而且错得更隐蔽：**文本不是结果的唯一身份**。
    # 同一个 raw 键被调用多次时，不同次调用完全可能返回**同一个合法文本**：
    #   · 两次 Read 各自读一个不存在的文件 → 都返回 53 字符 `File does not exist`
    #   · 两次 Glob 各用不同 pattern 搜不到东西 → 都返回 14 字符 `No files found`
    # 这两条都是**真实结果**，却被按文本判成重复而静默丢弃。
    # 真实语料 90a28fc0 已发生（functions.Read:1 第 6 条、functions.Glob:3 第 3 条）。
    #
    # v2.15 判据（本次）：
    #   设某 raw 键下调用次数为 C、结果条数为 R。
    #   · 若 R <= C：**全部保留**——有几次调用就有几个坑，不存在超额。
    #     （同文也保留，这正是 v2.14 误杀的场景）
    #   · 若 R > C：先按出现次序配对前 C 条，**全部保留**；
    #     第 C+1 条起才是超额，逐条判定：
    #         - 与前面某条已保留结果**文本相同** → 记为 dup（可解释的重复上报）
    #         - 文本不同 → **必须进 content_loss**，绝不静默丢
    #
    # 这样「合法同文」不会被误杀，「超额异文」也不会被洗成重复。
    _res_seen_by_raw = {}      # raw cid -> 已保留结果的文本列表（保持次序）
    _res_dup = set()           # 判定为「同文重复上报」的记录下标
    _res_seq_by_raw = {}       # raw cid -> 已出现结果条数（用于调用额度配对）
    # 先统计每个 raw 键的调用次数（调用可能出现在结果之后，故先扫一遍）
    _call_n_by_raw = {}
    for _r in recs:
        if _r.get("type") == "function_call":
            _c = _r.get("callId") or ""
            if _c:
                _call_n_by_raw[_c] = _call_n_by_raw.get(_c, 0) + 1

    for _i, _r in enumerate(recs):
        if _r.get("type") != "function_call_result":
            continue
        _raw = _r.get("callId") or ""
        if not _raw:
            # 缺 ID 的结果无法按 raw 键去重；它走 _noid_slots 配对，不在此判重复
            continue
        _out = _r.get("output") or {}
        if isinstance(_out, dict):
            _t = _out.get("text")
            _t = _t if _t is not None else json.dumps(_out, ensure_ascii=False)
        else:
            _t = str(_out)

        _accepted = _res_seen_by_raw.setdefault(_raw, [])
        _quota = _call_n_by_raw.get(_raw, 0)
        _idx = _res_seq_by_raw.get(_raw, 0)      # 这是第几条结果（0 起）
        _res_seq_by_raw[_raw] = _idx + 1

        if _idx < _quota:
            # 调用额度内 → 无论文本是否与前面相同，都是独立坑位，必须保留
            _accepted.append(_t)
            continue

        # 超额结果：只有「与已保留结果同文」才算可解释的重复上报
        if _t in _accepted:
            _res_dup.add(_i)
        # 不同文的超额结果**不在这里处理**——留给主循环，配不上就进 content_loss

    # 【时间单调】三条初始化事件的时间必须早于其后所有事件。
    # t0 取的是 recs[0] 的时间戳，但 recs[0] 常是 session-meta，而 session-meta
    # 的时间可能**晚于**第一条真实消息（实测 960169c8：session-meta 比首条
    # message 晚 2272ms），导致 turn/start 的 time 反而比初始化事件更小，
    # 出现时间倒退。真实 DSH 会话的 time 严格单调，这里取全量最小值再减 1ms。
    _ts_all = [r.get("timestamp") for r in recs
               if isinstance(r.get("timestamp"), int)]
    t_init = (min(_ts_all) - 1) if _ts_all else t0
    emit("permission/preset", {"preset": "workspace-write"}, t_init)
    emit("sandbox/mode", {"mode": "workspace-write"}, t_init)
    emit("approval/policy", {"policy": "ask"}, t_init)
    dropped = 0
    title_emitted = [False]     # session/title 只能出现一次，且须引用已存在的 user/message
    # 🔴 v2.14：reasoning 从「单个暂存槽」改为「队列」（对应 DSH v2.13 复核报告 P0-2）。
    #
    # 旧实现 `pending_reason[0] = txt` 是**覆盖**语义：连续两条 reasoning 记录时，
    # 前一条被后一条顶掉，且不计任何丢失。真实数据实测（757 会话只读扫描）：
    #   非空源 reasoning 56,340 条 / 75,487,092 字符
    #   输出 reasoning block 56,322 个 / 74,864,543 字符
    #   差 18 条 / 622,549 字符，涉及 13 个会话
    # 其中 15 条被下一条覆盖、3 条在会话结束时仍挂起从未消费。
    # 最典型的 `fed1faca`：连续两条 reasoning 分别 243,050 / 275,648 字符，
    # 前一条整段消失，而 schema 0、content_loss 0、inspect exit 0——全绿。
    #
    # 现在改成 list：遇到就 append，assistant/function_call 消费时**全部按序输出**。
    # 消费不是清空而是整体取走，保证「源里有几条、输出就有几个 block」。
    pending_reason = []         # reasoning 队列，按源顺序
    stat_turns = [0]            # 实际写出的 turn 数（供 stat 使用）

    # ── 主循环：把 WorkBuddy 的独立记录映射为结构化 DSH 事件 ──────────
    #
    # WorkBuddy 源记录类型（实测 f7d73f85 会话）：
    #   message(user)              → user/message
    #   message(assistant)         → assistant/message
    #   function_call              → tool/call      （带 callId / name / arguments）
    #   function_call_result       → tool/result    （带 callId / name / output.text）
    #   reasoning                  → assistant/message 里的 reasoning 块
    #   file-history-snapshot      → 丢弃（不进对话）
    #   session-meta / ai-title    → 丢弃（标题另取）
    #
    # DSH 的 step 语义：一个 step = 一次 assistant 思考 + 它发出的全部工具调用
    # 及其结果。工具调用和结果都属于当前未闭合的 step，直到遇到新的
    # assistant/message（开始下一个 step）。
    cur = {"turn": 0, "step": 0, "open": False}
    call_seq_index = {}   # callId → 该 tool/call 事件的 seq
    unresolved = {}       # callId → (tool_name, 是否有 result)——本轮未结算的调用
    # 🔴 v2.15（对应 DSH v2.14 复核报告 P0-B）：
    # 这里原来是 `early_results = {}`，赋值语义是**覆盖**。同一个 callId 若有多条
    # 结果先于调用到达，后到的会把先到的顶掉，前者**静默消失**——而 content_loss
    # 为空、schema 为 0，--apply 照常返回 0。合成复现 `early_extra_distinct`：
    # 结果 FIRST、SECOND 都早于调用，输出只剩 SECOND。
    # 现在改为 callId → list[(text, is_err)]，按到达次序排队，一条不丢。
    early_results = {}    # callId → [(text, is_err), ...]：先于调用到达的结果队列
    early_kept_texts = {}  # callId → [已补发过的结果文本]：判断排队结果是否同文重复
    # 内容守恒违规记账（v2.13，对应 DSH v2.12 复核报告 §2.1/§2.2/§2.5-4）：
    # 任何「源里有这条结果，输出里却没有对应 tool/result」的情况都记一条。
    # 换算成会话级 invalid，让 --inspect / --apply 默认 exit 1，不再静默成功。
    content_loss: list[dict] = []
    repairs = {"n": 0}    # 被补成 interrupted 占位的调用数（供守恒统计判读）
    # v2.14：reasoning 守恒记账。`n`=入队条数、`chars`=入队字符数、
    # `emitted`=真正写进输出 block 的条数。三者与输出侧字符数应能对上，
    # 对不上就是丢失（尾部挂起就是 emitted < n）。
    reason_kept = {"n": 0, "chars": 0, "emitted": 0}
    # v2.14：重复上报单独计数（与 content_loss 区分）。
    # 「源里同文出现两次」是源数据自身的问题，不是迁移丢失；
    # 但必须**可见**，不能混进 dropped 让人以为是 session-meta 之类的无害丢弃。
    dup_results = {"n": 0, "chars": 0}
    # 已结算的 callId 全集（v2.13）：用于区分「延迟但合法」与「真正孤立」的结果。
    # unresolved 会在 close_step 时被 repair_unresolved 清空，不能当作
    # "该调用还没有结果"的判据——这正是 v2.12 fallback 误挂的深层原因。
    resolved: set[str] = set()
    late = {"n": 0}       # 延迟到达并成功补发的真实结果数

    def _emit_result(text, is_err, cid, ts):
        """发一条 tool/result。cid 必须是已存在的 tool/call。"""
        msg = {"role": "tool",
               "source": {"kind": "tool", "callId": cid},
               "toolCallId": cid,
               "content": [{"type": "text", "text": text}],
               "isError": is_err,
               "id": str(uuid.uuid4())}
        ev = {"type": "tool/result", "seq": seq[0], "time": ts,
              "data": {"turn": cur["turn"], "step": cur["step"],
                       "message": msg},
              "surfaceOp": "append"}
        # sourceEventSeqs 必须非空、唯一、且全部小于自身 seq
        src_seq = call_seq_index.get(cid)
        if isinstance(src_seq, int) and 0 <= src_seq < seq[0]:
            ev["sourceEventSeqs"] = [src_seq]
        events.append(ev)
        unresolved.pop(cid, None)
        resolved.add(cid)
        seq[0] += 1

    def _replace_placeholder(cid, text, is_err, ts):
        """把已发出的 interrupted 占位**替换**成真实结果（v2.13）。

        场景：WorkBuddy 的子代理结果常在若干个 step 之后才回来。
        close_step() 已经先补了一条 notStartedRepair 占位（否则 step/end 会被
        DSH 判「leaves unresolved tool call」）。真实结果随后到达时，正确的做法是
        **就地替换那条占位的内容**——而不是再发第二条 tool/result（同一 callId
        出现两条结果会被 relationships 判违规），也不是丢真实结果（旧版会退到
        最近一个未结算调用上，把结果挂给别的调用）。

        替换后 message.isError / content 改成真实值，并去掉 data.error
        （那对字段是"未开始就被中断"专用的，真实结果不该带）。
        """
        for e in events:
            if e.get("type") != "tool/result":
                continue
            msg = (e.get("data") or {}).get("message") or {}
            if msg.get("toolCallId") != cid:
                continue
            if not str(msg.get("id") or "").startswith("interrupted-tool-result-"):
                # 已被真实结果占用（真重复上报），交给上面的 _res_dup 逻辑处理
                return False
            msg["content"] = [{"type": "text", "text": text}]
            msg["isError"] = is_err
            msg["id"] = str(uuid.uuid4())
            (e.get("data") or {}).pop("error", None)
            late["n"] += 1
            return True
        return False

    def repair_unresolved(ts):
        """为"发出但没等到结果"的调用补一条 DSH 官方认可的中断修复结果。

        DSH 的 relationships 校验在 step/end 时执行 closeTools()：
          "step/end leaves unresolved tool call <id>"
        真实场景：用户在看到工具调用后中断（WorkBuddy 里表现为
        "Interrupted by user"），源头就没有 function_call_result 记录。

        DSH 认可的修复格式（notStartedRepair）：
          message.id   = f"interrupted-tool-result-{callId}-{n}"
          message.isError = true
          message.content = [{type:"text", text:"The tool call was interrupted
                             before the Harness recorded it as started.
                             Retry it if it is still needed."}]
          data.error   = {name:"ToolNotStartedError", code:"TOOL_NOT_STARTED"}
          且不能带 sourceEventSeqs
        """
        for cid, (tname, _) in list(unresolved.items()):
            if cid not in call_seq_index:
                continue
            d = cur
            events.append({
                "type": "tool/result", "seq": seq[0], "time": ts,
                "data": {
                    "turn": d["turn"], "step": d["step"],
                    "message": {
                        "role": "tool",
                        "source": {"kind": "tool", "callId": cid},
                        "toolCallId": cid,
                        "content": [{"type": "text",
                                     "text": "The tool call was interrupted before the "
                                             "Harness recorded it as started. "
                                             "Retry it if it is still needed."}],
                        "isError": True,
                        "id": f"interrupted-tool-result-{cid}-0",
                    },
                    "error": {"name": "ToolNotStartedError",
                              "code": "TOOL_NOT_STARTED"},
                },
                "surfaceOp": "append",
            })
            seq[0] += 1
            repairs["n"] += 1
            resolved.add(cid)
        unresolved.clear()

    def open_turn(ts):
        cur["turn"] += 1
        cur["step"] = 0
        cur["open"] = False
        emit("turn/start", {"turn": cur["turn"]}, ts)

    def open_step(ts):
        cur["step"] += 1
        cur["open"] = True
        emit("step/start", {"turn": cur["turn"], "step": cur["step"]}, ts)

    def close_step(ts):
        if cur["open"]:
            repair_unresolved(ts)   # 先补悬空调用，否则 step/end 会被 DSH 判为违规
            emit("step/end", {"turn": cur["turn"], "step": cur["step"]}, ts)
            cur["open"] = False

    def close_turn(ts):
        close_step(ts)
        if cur["turn"] > 0:
            emit("turn/end", {"turn": cur["turn"],
                              "reason": {"kind": "completed"}}, ts)
            stat_turns[0] = cur["turn"]

    model_name = "migrated"
    for _rec_i, r in enumerate(recs):
        rtype = r.get("type")
        ts = r.get("timestamp") or t0
        pd = r.get("providerData") or {}
        if isinstance(pd, dict) and pd.get("model"):
            model_name = str(pd["model"])

        # ── 用户消息：开启新 turn ──────────────────────────────
        if rtype == "message" and r.get("role") == "user":
            # 【不能用 `A or B` 兜底】real_user_text() 返回空串的语义就是
            # 「本条只有注入块、没有真实用户文本」。写成
            #     real_user_text(...) or text_of(...)
            # 时，空串为假 → 又回退到 text_of() 把整段 <system-reminder>
            # 原文取回来，于是注入块被当成真实用户回合（实测 d0ff78d2
            # idx=872/873 的 command-caveat 就是这么混进来的，顺带把还开着
            # 的 functions.Skill:0 判成未结算、丢掉真实结果）。
            # 正确做法：先剥注入块；只在「本条压根不是注入块」时才看原始文本。
            body, _raw_len, _cut = real_user_text_diag(r.get("content"))
            # 🔴 v2.14（DSH v2.13 报告 P1-1）：剥除 `<system-reminder>` 是按任意
            # 位置做的，用户正文若引用该标签会被一并吃掉，且此前**不计任何丢失**。
            # 真实语料里这类高危误伤为 0（见 real_user_text 文档），但「当前没
            # 发生」不等于「结构上不会发生」。判据：剥掉超过 90% 且原文超过 200
            # 字符，又不是纯注入块开头 —— 这更像是误伤，记账而不是静默认。
            if (body and _raw_len >= 200 and _cut >= _raw_len * 0.9):
                _raw_s = text_of(r.get("content")).strip()
                if not _raw_s.startswith("<system-reminder"):
                    content_loss.append({
                        "cid": "<user-text>",
                        "text": (_raw_s or "")[:80],
                        "reason": f"用户正文被 system-reminder 剥除规则吃掉 "
                                  f"{_cut}/{_raw_len} 字符（剩 {len(body)}），"
                                  f"疑似正文引用该标签 —— 请人工确认",
                    })
            if not body:
                raw_body = text_of(r.get("content")).strip()
                # 整条就是注入块 → 不算用户回合，也不开关 turn。
                if not raw_body or raw_body.startswith("<system-reminder"):
                    dropped += 1
                    continue
                body = raw_body
            # 【斜杠命令回声不算用户回合】
            # WorkBuddy 把斜杠命令及其本地输出也存成 role=user 的 message，
            # 且 real_user_text() 会把它**原样返回（非空）**，所以必须单独拦：
            #   <command-name>/config</command-name><command-args>list</command-args>
            #   <local-command-stdout>Current settings: …</local-command-stdout>
            # 它们常紧跟在工具调用之后出现（实测 d0ff78d2：871 调用 Skill
            # → 872-876 五条回声 → 877 真实结果）。若当成用户回合，
            # close_turn() 会把还开着的调用判成未结算、补 notStarted 修复件
            # 并清空 unresolved，真正的结果随后被丢弃。
            if _SLASH_ECHO_RE.match(body.lstrip()):
                dropped += 1
                continue
            close_turn(ts)                      # 上一轮收尾
            open_turn(ts)
            open_step(ts)
            user_seq = seq[0]
            events.append({"type": "user/message", "seq": seq[0], "time": ts,
                           "data": {"role": "user",
                                    "id": r.get("id") or str(uuid.uuid4()),
                                    "source": {"kind": "user"},
                                    "content": [{"type": "text", "text": body}]},
                           "surfaceOp": "append"})
            seq[0] += 1
            # 标题必须引用已存在的 user/message，且只能出现一次
            if not title_emitted[0] and title:
                emit("session/title", {"title": title[:120],
                                       "messageSeqs": [user_seq],
                                       "source": {"kind": "fallback"}}, ts)
                title_emitted[0] = True
            continue

        # ── 助手消息：开新 step，写入正文 + 推理 ──────────────────
        if rtype == "message" and r.get("role") == "assistant":
            if cur["turn"] == 0:
                open_turn(ts)
            close_step(ts)
            open_step(ts)
            body = text_of(r.get("content"))
            # 推理作为独立 content 块保留，不丢（reasoning 事件在源里是独立记录）
            # v2.14：队列里**全部**按序输出，不再只取一条
            blocks = []
            if pending_reason:
                for _rt in pending_reason:
                    blocks.append({"type": "reasoning", "text": _rt})
                    reason_kept["emitted"] += 1
                pending_reason.clear()
            if body:
                blocks.append({"type": "text", "text": body})
            if not blocks:
                dropped += 1
                continue
            events.append({"type": "assistant/message", "seq": seq[0], "time": ts,
                           "data": {"turn": cur["turn"], "step": cur["step"],
                                    "message": {"role": "assistant",
                                                "content": blocks,
                                                "source": {"kind": "model",
                                                           "provider": "migrated",
                                                           "model": model_name},
                                                "id": r.get("id") or str(uuid.uuid4())},
                                    "usage": _usage_of(r),
                                    "stream": []},
                           "surfaceOp": "append"})
            seq[0] += 1
            continue

        # ── 推理：入队，附到下一条 assistant/message 前（v2.14：队列，覆盖会丢内容） ──
        if rtype == "reasoning":
            txt = ""
            for rc in (r.get("rawContent") or []):
                if isinstance(rc, dict) and rc.get("type") == "reasoning_text":
                    txt += rc.get("text", "") or ""
            if txt.strip():
                pending_reason.append(txt)     # ← 不再覆盖
                reason_kept["n"] += 1
                reason_kept["chars"] += len(txt)
            else:
                # 空 reasoning 不算丢失：源里就没有可迁移的文本
                dropped += 1
            continue

        # ── 工具调用：**两条**都要产出，缺一不可
        #
        # 【实测 DSH 原生会话，417 次工具调用逐一核对】
        #   ① assistant/message —— 内嵌 tool-call content block，声明"模型要调什么"
        #        content = [{"type": "tool-call", "id": "call_xx", "name": "skill",
        #                    "arguments": "{\"name\":\"dsh-doc\"}"}]   ← JSON 字符串
        #   ② tool/call          —— 独立事件，携带本次调用的执行记录
        #        data = {"turn":1, "step":1, "callId":"call_xx",
        #                "name":"skill", "arguments":"{\"name\":\"dsh-doc\"}"}
        #        注意：tool/call **不带 surfaceOp、不带 sourceEventSeqs**
        #        （SURFACE_TYPES 只有 system/message、user/message、
        #          assistant/message、tool/result 四类）
        #
        # 之前只产出了 ① 而漏掉 ②，这是会话在 DSH 里打不开的根因之一：
        # tool/result 的 sourceEventSeqs 必须指回 tool/call 的 seq，
        # 没有 tool/call 就没有合法的回指目标。
        if rtype == "function_call":
            if cur["turn"] == 0:
                open_turn(ts)
            if not cur["open"]:
                open_step(ts)
            # 事件级唯一 id（见上方 callId 重映射）。源键撞车时这里已经是
            # "X#1"、"X#2"，所以同一会话内绝不会重复声明 tool-call。
            cid = callid_remap.get(_rec_i) or r.get("callId") or r.get("id") \
                or str(uuid.uuid4())
            tool_name = r.get("name") or "unknown"
            raw_args = r.get("arguments")
            if not isinstance(raw_args, str):
                raw_args = json.dumps(raw_args or {}, ensure_ascii=False)

            # ① assistant/message（surface 事件，必须 append）
            # v2.14：推理队列全部按序输出（见上方 pending_reason 说明）
            blocks = []
            if pending_reason:
                for _rt in pending_reason:
                    blocks.append({"type": "reasoning", "text": _rt})
                    reason_kept["emitted"] += 1
                pending_reason.clear()
            blocks.append({"type": "tool-call", "id": cid,
                           "name": tool_name,
                           "arguments": raw_args})
            events.append({"type": "assistant/message", "seq": seq[0], "time": ts,
                           "data": {"turn": cur["turn"], "step": cur["step"],
                                    "message": {"role": "assistant",
                                                "content": blocks,
                                                "source": {"kind": "model",
                                                           "provider": "migrated",
                                                           "model": model_name},
                                                "id": str(uuid.uuid4())},
                                    "usage": _usage_of(r),
                                    "stream": []},
                           "surfaceOp": "append"})
            seq[0] += 1

            # ② tool/call（非 surface 事件，不能带 surfaceOp）
            events.append({"type": "tool/call", "seq": seq[0], "time": ts,
                           "data": {"turn": cur["turn"], "step": cur["step"],
                                    "callId": cid,
                                    "name": tool_name,
                                    "arguments": raw_args}})
            call_seq_index[cid] = seq[0]
            unresolved[cid] = (tool_name, False)
            seq[0] += 1

            # 【乱序容忍】若这条调用的结果先到并被挂起，现在补发结果事件。
            # v2.15：队列语义——排队的每条都要处理，不能只取一条。
            #   · 第 1 条：正常补发（它就是这个调用的真实结果）
            #   · 第 2 条起：这个 cid 的调用额度已经用完，**无处安放**。
            #     同文的记为 dup（可解释的重复上报），异文的必须进 content_loss。
            #     v2.15 之前这里是静默丢弃 —— B 用例的 SECOND 就是这样消失的。
            early = early_results.pop(cid, None)
            if early:
                _t0, _e0 = early[0]
                _emit_result(_t0, _e0, cid, ts)
                for _t, _e in early[1:]:
                    if _t in early_kept_texts.setdefault(cid, []):
                        dup_results["n"] += 1
                        dup_results["chars"] += len(_t or "")
                    else:
                        content_loss.append({
                            "turn": cur["turn"],
                            "cid": cid,
                            "text": (_t or "")[:80],
                            "reason": "结果先于调用到达且超出调用额度，文本与已保留结果不同，"
                                      "该调用只能结算一次，无处安放",
                        })
                        dropped += 1
                early_kept_texts.setdefault(cid, []).append(_t0)
            continue

        # ── 工具结果：tool/result，内容放在 data.message 里 ─────────
        #
        # 真实结构（实测 417/417 字段组合完全一致）：
        #   data = {
        #     "turn": 1, "step": 1,
        #     "message": {
        #       "role": "tool",
        #       "source": {"kind": "tool", "callId": "call_xx"},
        #       "toolCallId": "call_xx",
        #       "content": [{"type": "text", "text": "..."}],
        #       "isError": false,
        #       "id": "02a99622-..."        ← **必须有！**
        #     },
        #     "meta": {"cwd": "..."}        ← 可选
        #   },
        #   "sourceEventSeqs": [30],        ← 回指 tool/call 的 seq
        #   "surfaceOp": "append"
        #
        # 【致命坑】message.id 缺失时 DSH 直接判 "requires a first-class
        # message with a string id" 并拒绝整条会话。之前全部 118 条都漏了它。
        if rtype == "function_call_result":
            # 同一调用的**同文**重复上报只认第一条（见上方 _res_dup）
            # v2.14：只有「文本完全相同」才算重复；不同文本一律往下走，
            # 能不能配对由后面的逻辑判定——绝不在这里静默吞掉。
            if _rec_i in _res_dup:
                dup_results["n"] += 1
                dup_results["chars"] += len(str((r.get("output") or {}).get("text") or ""))
                dropped += 1
                continue
            if cur["turn"] == 0:
                open_turn(ts)
            if not cur["open"]:
                open_step(ts)
            # 结果侧与调用侧共用同一张 callid_remap 表：第 n 个同名结果
            # 对上第 n 个同名调用。这样即使源里 callId 撞车，也能精确配对，
            # 不必退回「最近一个未结算调用」的启发式（那会把结果挂错调用）。
            cid = callid_remap.get(_rec_i) or r.get("callId") or ""
            out = r.get("output") or {}
            is_err = False
            if isinstance(out, dict):
                text = out.get("text")
                if text is None:
                    text = json.dumps(out, ensure_ascii=False)
                if out.get("type") == "error" or out.get("isError") is True:
                    is_err = True
            else:
                text = str(out)

            # 【WorkBuddy 源数据错配修复】
            # 个别会话里 WorkBuddy 自己把 callId 或写入顺序弄坏了：
            #   a) 发出的调用是 A，返回结果的 callId 却是 B（B 在源文件里根本
            #      不存在，A 则永远等不到结果）；
            #   b) 结果行排在调用行**前面**（同一 callId，顺序颠倒）。
            # 直接照搬会让 DSH 判 tool/result "未开始"，整条会话作废。
            # 对策：
            #   - 该 callId 的调用还没出现 → 暂存，等调用到了再补发；
            #   - 其余全部计为内容守恒违规（v2.13 见下方说明）。
            #
            # 🔴 v2.13 修正（对应 DSH v2.12 复核报告 §2.1）：
            # 旧实现在这里还有一句
            #     fallback = next((k for k in reversed(list(unresolved))), None)
            # 把「配不上的结果」挂到**最近一个尚未结算的调用**上。这行代码
            # 直接推翻了上面的注释（"不必退回启发式，那会挂错调用"），而且后果是
            # **静默的**：
            #     源 calls  A, B      源 results  A:RA-first, A:RA-extra, B:RB-real
            #     输出     A:RA-first, B:RA-extra      ← B 的真实结果被 A 的重复
            #                                            上报顶掉，RB-real 丢失
            # 此时 schema 错误数是 0，--apply 照常 exit 0。**结构合法不等于内容守恒。**
            # 现在：配不上就记账，绝不换主人。
            if cid not in unresolved:
                if cid and cid not in call_seq_index:
                    # 调用行还没来（乱序），先入队；到收尾仍未等到则记丢失
                    # v2.15：append 而非赋值，避免后到结果顶掉先到结果（P0-B）
                    early_results.setdefault(cid, []).append((text, is_err))
                    continue
                # ── 已结算但属于「延迟结果」：真实数据里非常普遍 ─────────────
                # WorkBuddy 里子代理任务的 tool/result 常在**后面若干个 step**
                # 才回来，而 close_step() 已经把它补成 interrupted 占位并清空了
                # unresolved。实测 32649309 会话：call 在 recs[102..107]，
                # result 在 recs[111..117]，中间隔着 assistant 消息 → 触发
                # close_step → 6 条真实结果全部对不上 unresolved。
                # 但输出回读显示这些 cid 都是 1 call + 1 result，**结果没丢**——
                # 它们是由 repair_unresolved 的 interrupted 占位"占坑"了，
                # 随后真实结果必须**替换掉**那个占位，而不是被丢掉、也不是
                # 退到别的调用上（旧版 fallback 就是后者，会把结果挂错）。
                if cid and cid in call_seq_index:
                    # 🔴 v2.14（DSH v2.13 报告 P0-1 的同类漏洞）：
                    # `_replace_placeholder` 找不到 interrupted 占位时返回 False
                    # ——意思是「该调用已经被真实结果结算过了，这条也无处安放」。
                    # v2.13 把返回值丢了，`continue` 一走了之：
                    #   源  call A → res "AAA" → res "BBB"（不同文本！）
                    #   输出 A:"AAA" 一条，"BBB" 凭空消失
                    # 而 dup=0、content_loss=0、inspect exit 0，全绿。
                    # 现在：替换成功才 continue，替换不了就必须记账。
                    if _replace_placeholder(cid, text, is_err, ts):
                        continue
                    content_loss.append({
                        "seq_hint": cur["turn"],
                        "cid": cid,
                        "text": (text or "")[:80],
                        "reason": "同一 callId 的第 2+ 条结果（文本不同），"
                                  "该调用已被前一条结果结算，无处安放",
                    })
                    dropped += 1
                    continue
                # 真正的孤立结果：callId 在源里根本没有对应的 tool/call
                content_loss.append({
                    "seq_hint": cur["turn"],
                    "cid": cid or "<空>",
                    "text": (text or "")[:80],
                    "reason": "结果无对应调用（源里不存在同 callId 的 tool/call）",
                })
                dropped += 1
                continue

            _emit_result(text, is_err, cid, ts)
            continue

        # ── 其余（file-history-snapshot / session-meta / ai-title）丢弃 ──
        dropped += 1

    close_turn(recs[-1].get("timestamp") or t0 if recs else t0)

    # ── 收尾：session/end-seed ──────────────────────────────────
    # 真实 DSH 会话在末尾必有一条 session/end-seed，data 为空对象。
    # 它是"本段日志已正常收束"的标记：restore 时用它对齐 isSeeded 的
    # inheritedEventCount。我们写 isSeeded=false，所以这里不能带
    # inherited:true，只写一条空 data 的收束标记。
    # 收尾前把始终没等到调用行的暂存结果丢弃，避免留下无主事件
    # 🔴 v2.13：丢弃必须记账（对应复核报告 §2.2）。旧版只 dropped += n，
    # 而 dropped 里混着"非消息行"等正常丢弃，从输出上看不出"真实结果丢了"。
    if early_results:
        _early_n = 0
        for _c, _q in early_results.items():
            for _txt, _iserr in _q:
                content_loss.append({
                    "cid": _c,
                    "text": (_txt or "")[:80],
                    "reason": "结果先于调用到达，但到收尾仍未等到调用行",
                })
                _early_n += 1
        dropped += _early_n
        early_results.clear()

    # 源里有真实推理、但到收尾都没等到可附着的 assistant/function_call
    # 时，不能默默丢掉——它是真实内容。三个真实会话（`d38adba3` 等）就是这样
    # 各丢一段 12,550 字符的推理，而此前全绿。
    if pending_reason:
        _lost_chars = sum(len(t) for t in pending_reason)
        content_loss.append({
            "cid": "<reasoning>",
            "text": pending_reason[0][:80],
            "reason": f"尾部挂起 reasoning {len(pending_reason)} 条 / {_lost_chars} 字符，"
                      f"会话结束时没有 assistant/function_call 可附着",
        })
        dropped += len(pending_reason)
        pending_reason.clear()

    events.append({"type": "session/end-seed", "seq": seq[0],
                   "time": recs[-1].get("timestamp") or t0 if recs else t0,
                   "data": {}})
    seq[0] += 1

    # 【时间单调钳制】真实 DSH 会话的事件 time 单调不减。WorkBuddy 源数据里
    # 偶有同一批次记录的毫秒级倒挂（实测 -8ms），虽然 DSH 目前能容忍，但为了
    # 与原生产物完全同构，这里统一向后钳制，保证 time 沿 seq 不减。
    last_t = None
    for e in events:
        t = e.get("time")
        if not isinstance(t, int):
            continue
        if last_t is not None and t < last_t:
            e["time"] = last_t
        else:
            last_t = t

    # 【内容守恒统计】v2.13：把「源结果是否都落地」变成可判读的数字。
    # 复核报告的判据很到位——schema 通过只证明结构合法，不证明内容一一对应。
    # 这里额外统计一个 repair 计数：被 repair_unresolved 补成 interrupted
    # 占位的调用数。它本身合法（DSH 官方认可的中断修复），但若某会话的
    # repair 数异常高，说明源里有大量结果没被正确配对。
    return header, events, {
        "turns": stat_turns[0],
        "dropped": dropped,
        "dsh_session_id": dsh_sid,
        "skipped": False,
        "content_loss": content_loss,
        "repairs": repairs["n"],
        # 延迟结果就地替换计数（v2.13）：把「interrupted 占位被真实结果顶替」
        # 这件事变成可判读的数字。它不为 0 说明这条路径确实在真实数据上生效；
        # 恒为 0 则说明 repair_unresolved 的触发时机让结果总能走正常路径。
        "late_replace": late["n"],
        # v2.14：内容守恒的可判读分解。
        #   dup_results —— 同文重复上报（源数据自身问题，不算丢失）
        #   reason      —— reasoning 入队/产出统计，emitted < n 说明有尾部挂起
        "dup_results": dict(dup_results),
        "reason": dict(reason_kept),
    }


def evaluate_session(recs, header, events, stat) -> dict:
    """**唯一**的会话验收判据。`--inspect` 与 `--apply` 必须都调它。

    🔴 v2.15 新增（对应 DSH v2.14 复核报告 P0-C）
    v2.14 的两条路径判据不一致：
      · `--inspect` 把 schema + content_loss + 字符级守恒(text_miss) 都当失败
      · `--apply`  只拦 schema 与 content_loss，**没有做字符级守恒**
    后果是「inspect 报 FAIL、apply 却写盘并返回 0」。合成复现 `early_extra_distinct`：
    inspect_exit=1、apply_exit=0，日志「内容丢失会话: 0」紧接着「写入会话文件: 1」。
    体检说有问题、执行却照写——这是最坏的顺序。

    现在把三件事收进一个函数：
      1. schema 校验（含清洗后复验）
      2. convert 自报的 content_loss
      3. **独立字符级守恒**：直接比源文本与输出文本，不信任 convert 的记账

    返回 dict，含 ok / reason / 各项明细，调用方各自决定如何计数与退出。
    """
    out = {
        "ok": True,
        "why": [],
        "schema_errs": [],
        "content_loss": list(stat.get("content_loss") or []),
        "text_miss": [],        # [(text, 缺的条数), ...]
        "reason_miss_chars": 0,
        "scrub_chars": 0,
        "dup_n": (stat.get("dup_results") or {}).get("n", 0),
        "src_res_n": 0,
        "out_res_n": 0,
        "reason_src_n": 0,
        "reason_out_n": 0,
    }

    # ── 1. schema ────────────────────────────────────────────────
    errs = validate_session([header] + events)
    if errs:
        out["schema_errs"] = errs
        out["ok"] = False
        out["why"].append("schema")

    # ── 不可编码字符清洗（不影响语义，但要可见 + 清洗后必须仍合法）──
    _sc_cnt = [0]
    _probe = sanitize_jsonable([header] + events, _sc_cnt)
    out["scrub_chars"] = _sc_cnt[0]
    if _sc_cnt[0]:
        _perrs = validate_session(_probe)
        if _perrs:
            out["schema_errs"] = out["schema_errs"] or ["清洗后:" + _perrs[0]]
            out["ok"] = False
            out["why"].append("schema(清洗后)")

    # ── 2. convert 自报的内容丢失 ────────────────────────────────
    if out["content_loss"]:
        out["ok"] = False
        out["why"].append("content_loss")

    # ── 3. 独立字符级守恒（不信任 convert 的记账）────────────────
    # 源侧结果文本（按出现次数计）
    _src_set = {}
    for _r in recs:
        if _r.get("type") != "function_call_result":
            continue
        _o = _r.get("output") or {}
        if isinstance(_o, dict):
            _t = _o.get("text")
            _t = _t if _t is not None else json.dumps(_o, ensure_ascii=False)
        else:
            _t = str(_o)
        _src_set[_t] = _src_set.get(_t, 0) + 1
        out["src_res_n"] += 1

    # 输出侧结果文本
    _out_txt = []
    for _e in events:
        if _e.get("type") != "tool/result":
            continue
        _m = (_e.get("data") or {}).get("message") or {}
        for _b in (_m.get("content") or []):
            if isinstance(_b, dict) and _b.get("type") == "text":
                _out_txt.append(_b.get("text") or "")
    out["out_res_n"] = len(_out_txt)

    for _x in _out_txt:
        if _src_set.get(_x, 0) > 0:
            _src_set[_x] -= 1

    # 缺口用「已认定的重复上报」额度解释掉——但**额度不得超过真实超额数**。
    # v2.15：dup 现在只在「结果条数 > 调用次数」时才会产生，且只针对同文的
    # 超额结果，所以这里的扣减是有界的，不会再把缺失洗成重复。
    _missing = []
    _dup_left = out["dup_n"]
    for _x, _c in list(_src_set.items()):
        if _c <= 0:
            continue
        _take = min(_c, _dup_left)
        if _take:
            _dup_left -= _take
            _c -= _take
        if _c > 0:
            _missing.append((_x, _c))
    out["text_miss"] = _missing
    if _missing:
        out["ok"] = False
        out["why"].append("text_miss")

    # reasoning 守恒：源比输出多出的字符
    _rsrc = {}
    for _r in recs:
        if _r.get("type") != "reasoning":
            continue
        _rt = ""
        for _rc in (_r.get("rawContent") or []):
            if isinstance(_rc, dict) and _rc.get("type") == "reasoning_text":
                _rt += _rc.get("text", "") or ""
        if _rt.strip():
            _rsrc[_rt] = _rsrc.get(_rt, 0) + 1
            out["reason_src_n"] += 1
    _out_rs = []
    for _e in events:
        if _e.get("type") != "assistant/message":
            continue
        _m = (_e.get("data") or {}).get("message") or {}
        for _b in (_m.get("content") or []):
            if isinstance(_b, dict) and _b.get("type") == "reasoning":
                _out_rs.append(_b.get("text") or "")
    out["reason_out_n"] = len([x for x in _out_rs if x.strip()])
    for _x in _out_rs:
        if _rsrc.get(_x, 0) > 0:
            _rsrc[_x] -= 1
    _r_miss = 0
    for _x, _c in _rsrc.items():
        if _c > 0:
            _r_miss += len(_x) * _c
    out["reason_miss_chars"] = _r_miss
    if _r_miss:
        out["ok"] = False
        out["why"].append("reason_miss")

    return out


def validate_session(objs) -> list:
    """按 DSH v4 **真实准入规则**校验一条会话的行数组。返回错误列表（空=通过）。

    ⚠️ 这个函数是照着 DSH 自己的校验代码逐条移植的，不是"自己认为对就算对"：
      来源 DSH 安装目录 resources/app.asar 内：
        @deepseek-ai/dsh-session-persistence-jsonl/src/format.ts
            isHeaderLine / parseHeaderRecord / SessionLogScanner.consumeEventLine
        @deepseek-ai/dsh-session-format-v3-to-v4/src/codec.ts
            assertV4RowAdmission
        @deepseek-ai/dsh-session-format-v3-to-v4/src/tool-role.ts
            assertV4ToolResultMessage
        @deepseek-ai/dsh-session-format-v3-to-v4/src/message-sources.ts
            assertV4SourceRowAdmission
        @deepseek-ai/dsh-session-format-v3-to-v4/src/retired-syntax.ts
            assertV4RetiredSyntax
        @deepseek-ai/dsh-session-format-v3-to-v4/src/system-message.ts
            assertV4SystemMessageFields
        @deepseek-ai/dsh-session-format-v3-to-v4/src/validation.ts
            assertReleasedV4Header / restoreReleasedV4Artifact
        @deepseek-ai/dsh-session-format-v2-to-v3/src/payload.ts
            assertV3Event（envelope 键白名单 / surfaceOp / sourceEventSeqs）
    """
    errs = []
    if not objs:
        return ["空文件"]
    h = objs[0]

    # ── assertReleasedV4Header / isHeaderLine ──────────────────────
    # 注意：header 的物理落盘形态含 type="session"，但逻辑校验只认
    # version/id/createdAt/isSeeded/delegationDepth + 4 个可选键。
    PHYS = {"type", "version", "id", "createdAt", "cwd", "isSeeded",
            "delegationDepth", "parentSession", "origin", "agentPreset"}
    LOGICAL_REQ = ["version", "id", "createdAt", "isSeeded", "delegationDepth"]
    LOGICAL_OPT = {"cwd", "parentSession", "origin", "agentPreset"}
    if h.get("type") != "session":
        errs.append(f"header.type={h.get('type')!r} 应为 'session'")
    if h.get("version") != 4:
        errs.append(f"header.version={h.get('version')!r} 应为 4")
    for k in LOGICAL_REQ:
        if k not in h:
            errs.append(f"header 缺必需字段 {k}")
    for k in h:
        if k not in PHYS:
            errs.append(f"header 含 DSH 不认的字段 {k}")
    if "sandboxMode" in h or "approvalPolicy" in h:
        errs.append("header 含已退役策略字段 sandboxMode/approvalPolicy")
    if "cwd" in h and h["cwd"] is not None:
        c = h["cwd"]
        if not isinstance(c, str) or not re.match(r"^([A-Za-z]:[\\/]|[\\/])", c):
            errs.append(f"header.cwd 必须是绝对路径，实际 {c!r}")

    ev = objs[1:]

    # ── seq 必须 0..N-1 稠密（restoreReleasedV4Artifact） ──────────
    seqs = [o.get("seq") for o in ev]
    if seqs != list(range(len(ev))):
        errs.append(f"seq 非稠密连续（应为 0..{len(ev)-1}），实际前10={seqs[:10]}")

    # ── envelope 键白名单（assertV3Event） ────────────────────────
    # SURFACE_TYPES = system/message, user/message, assistant/message, tool/result
    SURFACE_TYPES = {"system/message", "user/message",
                     "assistant/message", "tool/result"}
    ALLOW_SURFACE = {"type", "seq", "time", "data",
                     "ignorable", "surfaceOp", "sourceEventSeqs"}
    ALLOW_PLAIN = {"type", "seq", "time", "data", "ignorable"}

    for o in ev:
        t = o.get("type")
        s = o.get("seq")
        allow = ALLOW_SURFACE if t in SURFACE_TYPES else ALLOW_PLAIN
        bad = [k for k in o if k not in allow]
        if bad:
            errs.append(f"seq={s} {t} 含不允许的顶层键 {bad}"
                        f"（{'surface 事件' if t in SURFACE_TYPES else '非 surface 事件'}）")

        # surface 事件必须带 surfaceOp
        if t in SURFACE_TYPES:
            op = o.get("surfaceOp")
            if op is None:
                errs.append(f"seq={s} {t} 缺 surfaceOp")
            elif op != "append":
                if not (isinstance(op, dict) and op.get("op") == "replace"
                        and "startSeq" in op and "endSeq" in op):
                    errs.append(f"seq={s} {t} surfaceOp 非法：{op!r}")
            # assistant/message 不能带 sourceEventSeqs
            if t == "assistant/message" and "sourceEventSeqs" in o:
                errs.append(f"seq={s} assistant/message 不能带 sourceEventSeqs")

        # sourceEventSeqs：非空、唯一、全部小于自身 seq
        ses = o.get("sourceEventSeqs")
        if ses is not None:
            if not isinstance(ses, list) or len(ses) == 0:
                errs.append(f"seq={s} {t} sourceEventSeqs 必须为非空数组")
            else:
                seen = set()
                for x in ses:
                    if not isinstance(x, int):
                        errs.append(f"seq={s} {t} sourceEventSeqs 成员非整数")
                    elif x >= s:
                        errs.append(f"seq={s} {t} sourceEventSeqs 成员 {x} 不小于自身 seq")
                    elif x in seen:
                        errs.append(f"seq={s} {t} sourceEventSeqs 成员 {x} 重复")
                    else:
                        seen.add(x)

        d = o.get("data")

        # ── assertV4SourceRowAdmission：source.kind 不能是 plugin ──
        msgs = []
        if t == "user/message":
            msgs = [d]
        elif t in ("system/message", "assistant/message", "tool/result"):
            msgs = [(d or {}).get("message")]
        elif t == "agent/inbox/spliced":
            msgs = (d or {}).get("inserted") or []
        elif t == "session/title-llm-request":
            msgs = (d or {}).get("messages") or []
        for m in msgs:
            if not isinstance(m, dict):
                continue
            src = m.get("source")
            if isinstance(src, dict) and src.get("kind") == "plugin":
                errs.append(f"seq={s} {t} source.kind 为已退役的 'plugin'")

        # ── assertV4RetiredSyntax：content 里不能有 tool-result 块 ──
        def _chk_blocks(content, where):
            if isinstance(content, list):
                for b in content:
                    if isinstance(b, dict) and b.get("type") == "tool-result":
                        errs.append(f"seq={s} {t} {where} 含已退役 tool-result 块")

        if t == "user/message":
            _chk_blocks((d or {}).get("content"), "content")
        elif t in ("developer/message", "assistant/message", "team/message/queued"):
            _chk_blocks(((d or {}).get("message") or {}).get("content"),
                        "message.content")
        if t == "request/header":
            hd = (d or {}).get("header")
            if not isinstance(hd, dict):
                errs.append(f"seq={s} request/header 缺 data.header 对象")
            elif "system" in hd:
                errs.append(f"seq={s} request/header 含已退役 header.system")

        # ── assertV4SystemMessageFields ──
        if t == "system/message":
            dd = d or {}
            for k in ("turn", "step"):
                v = dd.get(k)
                if not isinstance(v, int) or isinstance(v, bool) or v <= 0:
                    errs.append(f"seq={s} system/message 的 {k} 必须为正整数")
            m = dd.get("message") or {}
            if not isinstance(m, dict):
                errs.append(f"seq={s} system/message 缺 message 对象")
            else:
                if not isinstance(m.get("id"), str) or not m.get("id"):
                    errs.append(f"seq={s} system/message 的 message.id 必须非空字符串")
                if m.get("role") != "system":
                    errs.append(f"seq={s} system/message 的 role 必须为 'system'")
                if not isinstance(m.get("content"), list):
                    errs.append(f"seq={s} system/message 的 content 必须为数组")

        # ── assertV4ToolResultMessage（最严的一条） ──
        if t == "tool/result":
            if not isinstance(d, dict):
                errs.append(f"seq={s} tool/result 的 data 必须是对象")
                continue
            m = d.get("message")
            if not isinstance(m, dict):
                errs.append(f"seq={s} tool/result 的 data.message 必须是对象")
                continue
            mid = m.get("id")
            if not isinstance(mid, str) or not mid:
                errs.append(f"seq={s} tool/result 缺 message.id（DSH 要求非空字符串）")
            if m.get("role") != "tool":
                errs.append(f"seq={s} tool/result 的 role 必须为 'tool'，实际 {m.get('role')!r}")
            tcid = m.get("toolCallId")
            src = m.get("source")
            scid = src.get("callId") if isinstance(src, dict) else None
            if not isinstance(tcid, str) or not tcid:
                errs.append(f"seq={s} tool/result 的 toolCallId 必须非空字符串")
            if scid != tcid:
                errs.append(f"seq={s} tool/result 的 source.callId({scid!r}) "
                            f"必须等于 toolCallId({tcid!r})")
            if not isinstance(src, dict) or src.get("kind") != "tool":
                errs.append(f"seq={s} tool/result 的 source.kind 必须为 'tool'")
            ct = m.get("content")
            if not isinstance(ct, list):
                errs.append(f"seq={s} tool/result 的 content 必须为数组")
            elif any(isinstance(b, dict) and b.get("type") == "tool-result" for b in ct):
                errs.append(f"seq={s} tool/result 的 content 不得含 tool-result 包装块")
            ie = m.get("isError")
            if ie is not None and not isinstance(ie, bool):
                errs.append(f"seq={s} tool/result 的 isError 必须为布尔")
            if d.get("error") is not None and ie is not True:
                errs.append(f"seq={s} tool/result 带 error 但 isError 不为 true")

        # ── tool/call 必须存在，且 tool/result 要能回指 ──
        # DSH 的 relationships 校验要求 tool/result 的 sourceEventSeqs
        # 指向真实存在的 tool/call。缺 tool/call 就等于"幽灵结果"。

    # ── tool/call 与 tool/result 配对 ────────────────────────────
    call_ids = {}
    for o in ev:
        if o.get("type") == "tool/call":
            d = o.get("data") or {}
            cid = d.get("callId")
            if not isinstance(cid, str) or not cid:
                errs.append(f"seq={o.get('seq')} tool/call 的 callId 必须非空字符串")
            for k in ("turn", "step", "name", "arguments"):
                if k not in d:
                    errs.append(f"seq={o.get('seq')} tool/call 缺 data.{k}")
            if not isinstance(d.get("arguments"), str):
                errs.append(f"seq={o.get('seq')} tool/call 的 arguments 必须是 JSON 字符串")
            call_ids[cid] = o.get("seq")
    for o in ev:
        if o.get("type") != "tool/result":
            continue
        d = o.get("data") or {}
        m = d.get("message") or {}
        cid = m.get("toolCallId")
        if cid not in call_ids:
            errs.append(f"seq={o.get('seq')} tool/result 的 toolCallId={cid!r} "
                        f"找不到对应的 tool/call 事件")

    # ── tool/call 与 tool/result 配对 + DSH 的 tool 生命周期 ─────
    # DSH relationships.ts 的语义（严格照搬）：
    #   · assistant/message 里的每个 tool-call 块 = "公开声明"，登记到 tools
    #   · tool/call   必须匹配某个已声明的 (name, arguments)，并标记 started
    #   · tool/result 必须有 started（否则只能是 TOOL_NOT_STARTED 修复件）
    #   · step/end 与 turn/end 都会调用 closeTools()：
    #       "step/end leaves unresolved tool call <id>"
    #     也就是说，只要有一条 tool/call 没等到结果，整个文件就被拒。
    advertised = {}     # callId -> (name, arguments)
    started = set()
    for o in ev:
        if o.get("type") != "assistant/message":
            continue
        for b in ((o.get("data") or {}).get("message") or {}).get("content") or []:
            if isinstance(b, dict) and b.get("type") == "tool-call":
                bid = b.get("id")
                if not isinstance(bid, str) or not bid:
                    errs.append(f"seq={o.get('seq')} tool-call 块缺 id")
                elif bid in advertised:
                    errs.append(f"seq={o.get('seq')} 重复声明 tool-call {bid}")
                else:
                    advertised[bid] = (b.get("name"), b.get("arguments"))

    open_tool = {}      # callId -> name，当前 step 内未结算的调用
    for o in ev:
        t = o.get("type")
        d = o.get("data") or {}
        if t == "tool/call":
            cid = d.get("callId")
            if cid not in advertised:
                errs.append(f"seq={o.get('seq')} tool/call {cid!r} 没有对应的 "
                            f"assistant/message tool-call 声明")
            else:
                an, aa = advertised[cid]
                if an != d.get("name") or aa != d.get("arguments"):
                    errs.append(f"seq={o.get('seq')} tool/call {cid!r} 的 "
                                f"name/arguments 与声明不一致")
            started.add(cid)
            open_tool[cid] = d.get("name")
        elif t == "tool/result":
            m = d.get("message") or {}
            cid = m.get("toolCallId")
            is_repair = (isinstance(m.get("id"), str)
                         and (m["id"].startswith(f"interrupted-tool-result-{cid}-")
                              or m["id"].startswith(f"forked-tool-result-{cid}-")))
            if cid not in started and not is_repair:
                errs.append(f"seq={o.get('seq')} tool/result {cid!r} 未开始（且不是 "
                            f"TOOL_NOT_STARTED 修复件）")
            open_tool.pop(cid, None)
        elif t in ("step/end", "turn/end") and open_tool:
            errs.append(f"seq={o.get('seq')} {t} 时仍有未结算的 tool call "
                        f"{list(open_tool.items())[:3]}（DSH 会报 "
                        f"'leaves unresolved tool call'）")
            open_tool.clear()
        elif t == "turn/start":
            open_tool.clear()

    # ── 标题引用有效性 ──────────────────────────────────────────
    seq_to_obj = {o.get("seq"): o for o in ev}
    for o in ev:
        if o.get("type") == "session/title":
            for ms in (o.get("data") or {}).get("messageSeqs") or []:
                tgt = seq_to_obj.get(ms)
                if tgt is None:
                    errs.append(f"标题引用 seq={ms} 不存在")
                elif tgt.get("type") != "user/message":
                    errs.append(f"标题引用 seq={ms} 不是 user/message（是 {tgt.get('type')}）")

    # ── step 配对 + assistant/message 必须在开着的 step 里 ────────
    open_steps = set()
    for o in ev:
        d = o.get("data") or {}
        t = o.get("type")
        if t == "step/start":
            open_steps.add((d.get("turn"), d.get("step")))
        elif t == "step/end":
            open_steps.discard((d.get("turn"), d.get("step")))
        elif t in ("assistant/message", "tool/result", "system/message"):
            if (d.get("turn"), d.get("step")) not in open_steps:
                errs.append(f"seq={o.get('seq')} {t} 前缺匹配的 step/start"
                            f"（turn={d.get('turn')}, step={d.get('step')}）")
                break
        elif t == "turn/end":
            if open_steps:
                errs.append(f"turn={d.get('turn')} 结束时仍有未闭合 step: {open_steps}")
                open_steps.clear()

    return errs


def write_projcache(dsh_root: Path, header, events) -> bool:
    """写 storages/session_projcache/sessions/<sid>.json（完整 41 个投影字段）。

    **这是派生投影缓存，不是会话可见性的前提。** 事实来源始终是
    sessions/<ws>/<sid>/session.v4.jsonl.zstd；projcache 只是它的物化结果，
    用来加速列表首屏渲染。缺这份缓存时 DSH 会自行重建，会话照常出现在列表里。

    真实会话的 projcache 有 41 个字段（约 50 KB）。只写一部分字段会让
    列表渲染拿不到完整快照（titleSnapshot / turnOutline / contextTimeline /
    tokenUsage 等 30 个），首屏会显示不全，所以要写全。

    这里按真实结构把所有 41 个字段都写全，值从事件流里能推的推、推不出的用
    空结构占位（与原生"该字段尚未产生"的形态一致）。
    返回值只表示「这份缓存是否写成」，**不参与**会话写入成败判定。
    """
    cache_dir = dsh_root / "storages" / "session_projcache" / "sessions"
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        return False

    sid = header.get("id") or ""
    if not sid:
        return False

    S = events[-1]["seq"] if events else 0
    cwd = header.get("cwd") or ""

    def row(ver, val):
        return {"ver": ver, "seq": S, "val": val}

    # ── 从事件流回算各项统计 ────────────────────────────────
    title = ""
    title_seq = None
    first_prompt = None
    first_prompt_seq = None
    last_turn = 0
    last_step_start_seq = None
    last_step_end_seq = None
    step_count = 0
    turn_count = 0
    policy = "never"
    sandbox = "danger-full-access"
    assistant_ids = []
    turns_outline = []
    cur_turn_prompt = None
    cur_turn_seq = None
    total_in = 0
    total_out = 0
    total_cache_read = 0

    for e in events:
        t = e.get("type")
        d = e.get("data") or {}
        sq = e.get("seq")
        if t == "session/title":
            title = d.get("title") or title
            title_seq = sq
        elif t == "user/message":
            txt = ""
            src = d.get("source")
            for b in d.get("content") or []:
                if isinstance(b, dict) and b.get("type") == "text":
                    txt += b.get("text") or ""
            if txt and first_prompt is None and not (isinstance(src, dict)
                                                    and src.get("kind") == "inject"):
                first_prompt = txt
                first_prompt_seq = sq
            if txt and not (isinstance(src, dict) and src.get("kind") == "inject"):
                cur_turn_prompt = txt
                cur_turn_seq = sq
        elif t == "turn/start":
            turn_count += 1
            last_turn = d.get("turn") or last_turn
        elif t == "step/start":
            step_count += 1
            last_step_start_seq = sq
        elif t == "step/end":
            last_step_end_seq = sq
            if cur_turn_seq is not None:
                turns_outline.append({"turn": d.get("turn"), "seq": cur_turn_seq,
                                      "prompt": (cur_turn_prompt or "")[:300]})
                cur_turn_seq = None
                cur_turn_prompt = None
        elif t == "approval/policy":
            policy = d.get("policy") or policy
        elif t == "sandbox/mode":
            sandbox = d.get("mode") or sandbox
        elif t == "assistant/message":
            m = d.get("message") or {}
            if isinstance(m.get("id"), str):
                assistant_ids.append(m["id"])
            u = d.get("usage") or {}
            total_in += u.get("inputTokens") or 0
            total_out += u.get("outputTokens") or 0
            total_cache_read += u.get("cacheReadTokens") or u.get("cache_read_input_tokens") or 0
        elif t == "permission/preset":
            sandbox = d.get("preset") or sandbox

    if not title:
        title = (first_prompt or sid)[:120]

    # 首条 user/message 的真实 seq（标题快照要用）
    first_user_seq = None
    for e in events:
        if e.get("type") == "user/message":
            d = e.get("data") or {}
            src = d.get("source")
            if isinstance(src, dict) and src.get("kind") == "inject":
                continue
            first_user_seq = e.get("seq")
            break

    last_prompt_at = None
    for e in events:
        if e.get("type") == "user/message":
            last_prompt_at = e.get("time")

    rows = {
        "actionCards": row(4, {
            "inheritedEventCount": 0, "offers": True,
            "view": {"proposals": {}, "decisions": {}},
            "admittedTurn": None, "pendingStatus": {},
        }),
        "agentPreset": row(1, header.get("agentPreset") or "standard"),
        "agentPresetSelectable": row(1, "started"),
        "agentTeam": row(7, {
            "inheritedEventCount": 0, "id": sid,
            "tasks": [], "nextTaskNumber": 1, "enabled": True,
        }),
        "approvalState": row(1, {"policy": policy, "turnOpen": False}),
        "contextActivity": row(7, {"days": {}}),
        "contextBreakdown": row(7, {
            "systems": [], "surfaceTokens": 0,
            "breakdown": {"systemTokens": 0, "toolsTokens": 0, "messageTokens": 0},
        }),
        "contextHeaders": row(1, {"headers": []}),
        "contextPressure": row(6, {
            "surfaceTokens": 0, "contextWindow": 1000000,
            "pressureTokens": 0, "sampledSurfaceTokens": 0,
        }),
        "contextTimeline": row(51, {"surface": []}),
        "conversationContinuation": row(4, {
            "admitted": False, "failedAttempt": False, "ending": None,
        }),
        "dsBotAnchor": row(1, None),
        "goal": row(6, {"current": None, "seenGoalIds": [], "failure": None}),
        "goalToolTurn": row(1, None),
        "harnessDevLegacyPrompt": row(2, {"source": None, "web": None}),
        "imageLimits": row(1, None),
        "inbox": row(3, {
            "queues": {"next-turn": [], "next-step": []},
            "claim": {"pending": [], "interrupted": []},
        }),
        "llmRetry": row(1, {}),
        "messageFeedback": row(1, {"owner": sid, "items": [], "targets": []}),
        "modelSelection": row(3, {
            "lastUsed": {"provider": "magpie-vision",
                         "model": "raccoon/sn-deepseek-v4-1-flash-1214",
                         "reasoningEffort": "high"},
            "pending": None,
        }),
        "permissions": row(2, {
            "preset": sandbox, "sandbox": sandbox,
            "approval": policy, "seeded": True,
        }),
        "plan": row(5, {"active": False, "wanted": None,
                        "running": None, "entered": False}),
        "sandboxMode": row(1, sandbox),
        "sessionListMetadata": row(1, {"blank": False,
                                       "lastPromptAt": last_prompt_at}),
        "sessionStats": row(1, {
            "turns": turn_count, "steps": step_count,
            "llmMs": 0, "toolMs": 0, "ttftMs": 0, "ttftSteps": step_count,
            "decodeMs": 0, "decodeTokens": total_out,
            "lastTurn": last_turn, "openStep": None, "pendingCalls": {},
        }),
        "subagent": row(2, {}),
        "subagentCatalog": row(6, {"inheritedEventCount": 0}),
        "subagentTiming": row(3, {"descriptorSeen": False, "settledMs": 0}),
        "systemSections": row(4, {"sections": []}),
        "timeContext": row(3, {
            "lastMessageTime": last_prompt_at,
            "lastInjectionTime": None,
            "lastTurnInjectionTime": None,
            "browserTurn": turn_count, "browserTimeZones": [],
        }),
        "title": row(1, title[:120]),
        "titleInput": row(3, {
            "first": ({"seq": first_user_seq, "text": (first_prompt or "")[:200]}
                      if first_user_seq is not None else None),
            "count": sum(1 for e in events if e.get("type") == "user/message"),
            "lastSeq": S,
        }),
        "titleSnapshot": row(1, {
            "title": title[:120],
            "messageSeqs": ([first_user_seq] if first_user_seq is not None else []),
            "source": {"kind": "provider", "provider": "migrated"},
        }),
        "todos": row(2, None),
        "tokenMeasurement": row(2, {
            "headerSeq": None, "stepStart": None, "anchor": None,
        }),
        "tokenUsage": row(2, {
            "totals": {
                "uncachedInputTokens": total_in,
                "outputTokens": total_out,
                "cacheReadTokens": total_cache_read,
                "cacheWriteTokens": 0,
            },
        }),
        "turnBoundary": row(2, {
            "openTurnStartSeq": None,
            "lastStepStartSeq": last_step_start_seq,
            "lastStepBoundary": ({"kind": "end", "seq": last_step_end_seq}
                                 if last_step_end_seq is not None else None),
            "lastTurn": last_turn,
        }),
        "turnOutline": row(2, {"turns": turns_outline}),
        "userQuestions": row(2, {
            "inheritedEventCount": 0, "timed": False,
            "questions": {"active": [], "settled": []},
        }),
        "workingDirectory": row(3, cwd),
        "workingDirectoryHost": row(1, None),
    }

    rec = {
        "version": 7,
        "record": {
            "identity": {
                "formatVersion": 4,
                "createdAt": header.get("createdAt") or 0,
                "cwd": cwd,
                "isSeeded": bool(header.get("isSeeded", False)),
                "inheritedEventCount": 0,
            },
            "rows": rows,
        },
    }

    out = cache_dir / (sid + ".json")
    try:
        out.write_text(json.dumps(rec, ensure_ascii=False), encoding="utf-8")
    except OSError:
        return False
    return True


def verify_frames(path: Path, header) -> bool:
    """按 DSH 的 `assertZstdHeaderFrame` + `isHeaderLine` 回读自检。

    DSH 在扫描时只解第一帧，要求解压结果**恰好是一行 session header**
    （唯一换行符在末尾）。不满足即判定整个日志 corrupt 并静默丢弃会话。
    """
    try:
        raw = path.read_bytes()
    except OSError:
        return False

    dctx = zstd.ZstdDecompressor()
    o = dctx.decompressobj()
    try:
        first = o.decompress(raw)
    except Exception:
        return False

    # 1) 首帧恰好一行
    if len(first) == 0 or first.find(b"\n") != len(first) - 1:
        return False

    # 2) 这一行是合法 session header
    try:
        parsed = json.loads(first.rstrip(b"\n").decode("utf-8"))
    except Exception:
        return False
    if not isinstance(parsed, dict):
        return False
    if parsed.get("type") != "session":
        return False
    if parsed.get("id") != header.get("id"):
        return False
    if parsed.get("version") != 4:
        return False
    # 必需键齐全
    for k in ("type", "version", "id", "createdAt", "isSeeded",
              "delegationDepth"):
        if k not in parsed:
            return False
    # 不允许出现已废弃字段
    if "sandboxMode" in parsed or "approvalPolicy" in parsed:
        return False
    return True


def write_session(out_path: Path, header, events) -> int:
    """写 session.v4.jsonl.zstd。

    ⚠️⚠️ 两个必须同时满足的硬约束，缺一个 DSH 就整个会话作废：

    【约束 1｜帧切分】zstd **第一帧必须恰好只装一行 header**，不得混入任何
    事件。DSH 的 `isHeaderLine` 只解第一帧，要求解压结果恰好是「一行
    session header」，多一个字节即判定
        `corrupt Zstandard session log: header frame failed validation:
         first frame is not exactly one header line`
    然后静默丢弃该会话（`sessionPersistence.list()` 里 `scannedCount` 永远不含它，
    表现为「工作区目录在、下面没有会话」）。实测真实文件帧 0 只有 248 B。

    【约束 2｜帧头】FHD 必须为 0x04（bit5 单段=0、bit2 校验和=1），即
    **流式帧 + 内容校验和**。`ZstdCompressor().compress()` 产出 FHD=0xA0
    （单段、无校验和、带 content size），DSH 同样读不了。

    做法：用同一个 `stream_writer`，先写 header 行并 `flush(FLUSH_FRAME)`
    收束成独立帧，再写剩余事件；最后再 flush 一次保证尾部完整。
    """
    header_line = _dumps_line(header) + "\n"
    body = "".join(_dumps_line(e) + "\n" for e in events)
    # 🔴 v2.14：源里可能有 lone surrogate（见 sanitize_jsonable 文档），
    # 直接 encode 会抛 UnicodeEncodeError 让整个 --apply 崩溃。
    # 这里做最后一道兜底，语义等同 errors="replace"：坏字节变 U+FFFD，
    # 正常字符一字不动。返回被替换的字符数供调用方报告。
    body, _scrubbed = _encode_safe(body)
    header_line = _scrub(header_line)
    body_bytes = body

    out_path.parent.mkdir(parents=True, exist_ok=True)
    cctx = zstd.ZstdCompressor(level=10, write_checksum=True)
    with open(out_path, "wb") as f:
        w = cctx.stream_writer(f)
        try:
            # 第一帧：只有 header 这一行
            w.write(header_line.encode("utf-8"))
            w.flush(zstd.FLUSH_FRAME)
            # 第二帧起：事件体
            if body_bytes:
                w.write(body_bytes)
                w.flush(zstd.FLUSH_FRAME)
        finally:
            w.close()
    return len(header_line.encode("utf-8")) + len(body_bytes), _scrubbed


def _encode_safe(text: str):
    """把字符串编码成 UTF-8 字节，坏字符替换为 U+FFFD。返回 (bytes, 替换数)。"""
    try:
        return text.encode("utf-8"), 0
    except UnicodeEncodeError:
        n = len(_SURROGATE_RE.findall(text))
        return _SURROGATE_RE.sub("\ufffd", text).encode("utf-8"), n


# 🔴 v2.14（本条为回读沙箱产物时发现的新缺陷，DSH v2.13 报告未覆盖）
#
# JSONL 是「一行一个 JSON」。`json.dumps` 只转义 \n \r \t 等少数控制符，
# 但下面这几个字符**既不转义、又会被各种逐行读取器当成换行**：
#     U+0085 NEL   U+2028 LINE SEPARATOR   U+2029 PARAGRAPH SEPARATOR
# 于是 `json.dumps(...) + "\n"` 得到的一「行」在 `splitlines()` / 很多语言的
# 行读取器看来是 2 行，JSON 直接被截断。
# 实测：源里 9 个 U+0085 → 产物里 6 行无法解析（`Unterminated string`）。
# 这是**产物损坏**，DSH 读到会判会话作废，比丢一条内容更严重。
#
# 对策：写出前把这三个字符改成 `\uXXXX` 转义序列。语义完全等价
# （解码回来还是同一个字符），但保证一条事件严格落在一行里。
# 注意必须在 `json.dumps(ensure_ascii=False)` **之后**对字符串做替换，
# 否则会被 dumps 原样放行。
_LINEBREAKERS = {
    "\u0085": "\\u0085",     # NEL
    "\u2028": "\\u2028",     # LINE SEPARATOR
    "\u2029": "\\u2029",     # PARAGRAPH SEPARATOR
}


def _dumps_line(obj) -> str:
    """把对象序列化成**严格单行**的 JSON。"""
    s = json.dumps(obj, ensure_ascii=False)
    for ch, esc in _LINEBREAKERS.items():
        if ch in s:
            s = s.replace(ch, esc)
    return s


def register_in_workspace(dsh_root: Path, ws_path: str, session_id: str,
                          title: str = "") -> bool:
    """把会话登记到 storages/workspace.json。返回是否新增。"""
    ws_json = dsh_root / "storages" / "workspace.json"
    if not ws_json.is_file():
        return False

    data = json.loads(ws_json.read_text(encoding="utf-8"))
    workspaces = data.get("tables", {}).get("workspaces", {})

    # 找 path 匹配的工作区（归一化后比较，避免斜杠差异导致重复建）
    target = norm_path(ws_path)
    wsid = None
    for k, v in workspaces.items():
        if norm_path(v.get("path", "")) == target:
            wsid = k
            break

    now_iso = dt.datetime.now(dt.timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")

    if wsid is None:
        # 新建工作区条目
        # ⚠️ title 必须用**目录名**，不能用会话标题。真实工作区的 title 就是
        # 目录名（如 "DS Bot"、"default-workspace"）。早先误传会话标题会导致
        # DSH 侧显示成一个以会话标题命名的诡异目录。
        wsid = str(uuid.uuid4())
        workspaces[wsid] = {
            "path": target,
            "title": Path(ws_path).name or "migrated",
            "sessionIds": [],
            "createdAt": now_iso,
            "updatedAt": now_iso,
        }
        data.setdefault("global", {}).setdefault("workspaceIds", []).append(wsid)

    ids = workspaces[wsid].setdefault("sessionIds", [])
    if session_id in ids:
        added = False
    else:
        ids.append(session_id)
        added = True
    workspaces[wsid]["updatedAt"] = now_iso

    # 【一致性自愈】global.workspaceIds 与 tables.workspaces 必须严格一致。
    # DSH 启动时按 workspaceIds 逐个加载工作区，遇到 tables 里不存在的 ID
    # 会直接让**整个工作区列表加载失败**（表现为「工作区什么都看不到」）。
    # 删工作区时若只删了 tables 而漏了数组，就会留下这种悬空引用。
    gl = data.setdefault("global", {})
    tbl_ids = list(workspaces.keys())
    cur_ids = gl.get("workspaceIds") or []
    fixed = [w for w in cur_ids if w in workspaces]        # 去掉悬空
    for w in tbl_ids:                                       # 补齐遗漏
        if w not in fixed:
            fixed.append(w)
    gl["workspaceIds"] = fixed
    if not gl.get("defaultWorkspaceId") or gl["defaultWorkspaceId"] not in workspaces:
        gl["defaultWorkspaceId"] = wsid

    # 原子写
    tmp = ws_json.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    shutil.move(str(tmp), str(ws_json))
    return added


def main():
    ap = argparse.ArgumentParser(description="WorkBuddy → DSH 资产迁移")
    ap.add_argument("--wb-root", default=None, help="WorkBuddy 根目录，默认 ~/.workbuddy")
    ap.add_argument("--dsh-root", default=None, help="DSH 根目录，默认 ~/.dsh")
    ap.add_argument("--workspace-path", required=False,
                    help="目标工作区路径（会话落在哪个 cwd）")
    ap.add_argument("--days", type=int, default=0,
                    help="只转最近 N 天的会话（0=全部）")
    ap.add_argument("--single", help="只转指定 jsonl 文件")
    ap.add_argument("--apply", action="store_true", help="真正写入（默认只体检）")
    ap.add_argument("--inspect", action="store_true", help="只分析")
    ap.add_argument("--allow-skipped", action="store_true",
                    help="schema 或内容守恒未通过的会话跳过时不报失败（默认退出码 1）")
    # 🔴 v2.16（对应 DSH v2.15 复核报告 P0-2）
    # v2.15 遇到「同一 session_id 在源里出现两次」只打印告警，仍然后写覆盖先写，
    # 且退出码 0。那不是「可见」，那是**确定性地丢掉一份源会话快照**——日志说
    # 写入 752，磁盘只有 751，被覆盖的那份彻底没了。
    # 现在默认 **abort**：撞车即拒绝写入并 exit 1，由操作者显式选择策略。
    ap.add_argument("--on-duplicate-sid", dest="on_dup_sid", default="abort",
                    choices=["abort", "keep-longer", "keep-first", "keep-both"],
                    help="同一 session_id 在源里出现多次时如何处理："
                         "abort=拒绝写入并退出1（默认）；"
                         "keep-longer=保留记录数更多的一份；"
                         "keep-first=保留先遇到的一份；"
                         "keep-both=两份都写，后者加源路径后缀避免覆盖")
    args = ap.parse_args()

    wb = Path(os.path.expanduser(args.wb_root or "~/.workbuddy"))
    dsh = Path(os.path.expanduser(args.dsh_root or "~/.dsh"))

    if not (wb / "projects").is_dir():
        print(f"[FAIL] 找不到 {wb}/projects")
        return 2
    if not dsh.is_dir():
        print(f"[FAIL] 找不到 DSH 根目录 {dsh}")
        return 2

    # 收集源文件
    if args.single:
        files = [Path(args.single)]
    else:
        files = sorted((wb / "projects").glob("*/*.jsonl"))

    # 时间过滤
    cutoff = None
    if args.days > 0:
        cutoff = (dt.datetime.now() - dt.timedelta(days=args.days)).timestamp() * 1000
        kept = []
        for f in files:
            try:
                if f.stat().st_mtime * 1000 >= cutoff:
                    kept.append(f)
            except OSError:
                pass
        files = kept

    print(f"WorkBuddy 根: {wb}")
    print(f"DSH 根      : {dsh}")
    print(f"源会话文件  : {len(files)}")
    if cutoff:
        print(f"时间窗口    : 最近 {args.days} 天")
    print(f"模式        : {'实际写入' if args.apply else '体检'}")

    # 逐文件分析
    total_msgs = 0
    total_turns = 0
    total_dropped = 0
    total_raw = 0
    ok_files = 0
    empty_files = 0
    schema_fail = 0
    schema_err_samples = []
    # 🔴 v2.14（DSH v2.13 复核报告 P0-1）：`--inspect` 必须和 `--apply` 用**同一套**
    # 内容守恒判据。v2.13 里 apply 已经有 content_loss 门槛，但 inspect 只看
    # `validate_session`，于是「有一条真实结果没落地」的会话在体检阶段仍是
    # `757/757、schema 0、exit 0`——体检说没事，执行时才发现，正是最坏的顺序。
    # 甚至脚本自己已经记进 content_loss 的用例，inspect 也返回 0，
    # 与手册「--inspect / --apply 默认 exit 1」直接矛盾。
    content_loss_files = 0
    content_loss_items = 0
    content_loss_samples = []
    dup_files = 0
    dup_total = 0
    reason_src_n = 0
    reason_emit_n = 0
    # 逐会话的「源结果文本 vs 输出结果文本」字符级守恒（v2.14 新增，最硬的判据）
    text_miss_files = 0
    text_miss_items = 0
    text_miss_samples = []
    # 源侧独立基数（不经 convert 记账，直接数源记录）：用来交叉验证
    # convert 自己的 content_loss 有没有漏报。
    src_res_n = 0
    src_res_chars = 0
    src_reason_n = 0
    src_reason_chars = 0
    out_reason_n = 0
    out_reason_chars = 0
    out_res_n = 0
    out_res_chars = 0
    # 源含不可编码字符（lone surrogate）：--apply 会在 encode 崩溃，
    # 必须在体检阶段就报出来
    dirty_files = 0
    dirty_chars = 0
    dirty_samples = []

    for f in files:
        try:
            recs = load_wb(f)
        except OSError:
            continue
        msgs = [r for r in recs if r.get("type") == "message"]
        if not msgs:
            empty_files += 1
            continue
        total_msgs += len(msgs)
        header, events, stat = convert(recs, args.workspace_path or str(wb), pick_title(recs))
        if stat.get("skipped"):
            empty_files += 1
            continue
        # 🔴 统计基数必须与分母一致：757 个源文件里很多是空壳/会话记录，
        # convert 直接 skipped。若把它们的源记录也计进「源侧基数」，
        # 就会出现「638 个会话文本未落地」这种假阳性——分母错了。
        # 只有真正产出 events 的会话才进守恒比对。
        _converted = bool(events)
        # ── 源侧基数：不经 convert 的记账，直接数源记录 ──────────────
        _src_res = [(r.get("output") or {}) for r in recs
                    if r.get("type") == "function_call_result"]
        _src_res_txt = []
        for _o in _src_res:
            if isinstance(_o, dict):
                _t = _o.get("text")
                _src_res_txt.append(_t if _t is not None
                                    else json.dumps(_o, ensure_ascii=False))
            else:
                _src_res_txt.append(str(_o))
        src_res_n += len(_src_res_txt)
        src_res_chars += sum(len(x) for x in _src_res_txt)
        if not _converted:
            # 没有产出任何事件的会话（skipped 之外的退化情形）不进守恒比对，
            # 否则源侧有数、输出侧为 0，全部算成"未落地"——假阳性。
            continue
        for _r in recs:
            if _r.get("type") != "reasoning":
                continue
            _rt = ""
            for _rc in (_r.get("rawContent") or []):
                if isinstance(_rc, dict) and _rc.get("type") == "reasoning_text":
                    _rt += _rc.get("text", "") or ""
            if _rt.strip():
                src_reason_n += 1
                src_reason_chars += len(_rt)

        # ── 输出侧：真正落进 events 的 reasoning / 结果文本 ──────────
        # 注意事件类型是 `assistant/message`（见上方 emit），不是笼统的 `message`。
        _out_reasons = []
        _out_res_txt = []
        for _e in events:
            _et = _e.get("type")
            if _et not in ("assistant/message", "user/message", "tool/result"):
                continue
            _m = (_e.get("data") or {}).get("message") or {}
            for _b in (_m.get("content") or []):
                if not isinstance(_b, dict):
                    continue
                if _b.get("type") == "reasoning":
                    _out_reasons.append(_b.get("text") or "")
                elif _et == "tool/result" and _b.get("type") == "text":
                    _out_res_txt.append(_b.get("text") or "")
        _out_r_n = len([x for x in _out_reasons if x.strip()])
        _out_r_c = sum(len(x) for x in _out_reasons)
        out_reason_n += _out_r_n
        out_reason_chars += _out_r_c
        out_res_n += len(_out_res_txt)
        out_res_chars += sum(len(x) for x in _out_res_txt)

        # ── 统一验收（v2.15，对应 DSH v2.14 复核报告 P0-C）────────────
        # 这里原本是 inspect 自己的一套判据，与 apply 各写一遍，结果两边不一致。
        # 现在两边都调 evaluate_session()，**同一份代码**判同一个会话。
        ev_r = evaluate_session(recs, header, events, stat)
        _bad = not ev_r["ok"]

        if ev_r["schema_errs"]:
            schema_fail += 1
            if len(schema_err_samples) < 5:
                schema_err_samples.append((f.name, ev_r["schema_errs"][0]))
        if ev_r["scrub_chars"]:
            dirty_files += 1
            dirty_chars += ev_r["scrub_chars"]
            if len(dirty_samples) < 5:
                dirty_samples.append((f.name, ev_r["scrub_chars"]))
        if ev_r["content_loss"]:
            content_loss_files += 1
            content_loss_items += len(ev_r["content_loss"])
            if len(content_loss_samples) < 5:
                content_loss_samples.append((f.name, ev_r["content_loss"][0]))
        if ev_r["dup_n"]:
            dup_files += 1
            dup_total += ev_r["dup_n"]
        _rk = stat.get("reason") or {}
        reason_src_n += _rk.get("n", 0)
        reason_emit_n += _rk.get("emitted", 0)
        if ev_r["text_miss"] or ev_r["reason_miss_chars"]:
            text_miss_files += 1
            text_miss_items += sum(c for _, c in ev_r["text_miss"])
            if len(text_miss_samples) < 5:
                text_miss_samples.append(
                    (f.name, ev_r["text_miss"][:2], ev_r["reason_miss_chars"]))

        if _bad:
            continue
        ok_files += 1
        total_turns += stat["turns"]
        total_dropped += stat["dropped"]
        raw = sum(len(json.dumps(x, ensure_ascii=False)) for x in [header] + events)
        total_raw += raw

    print()
    print("=== 转换预估 ===")
    print(f"  可转换会话   : {ok_files}")
    print(f"  schema 未通过 : {schema_fail}")
    print(f"  内容丢失会话 : {content_loss_files}   ← v2.14 新门槛，与 schema 分开计")
    print(f"  内容丢失条数 : {content_loss_items}")
    print(f"  重复上报     : {dup_total} 条 / {dup_files} 会话   ← 源数据同文重复，不算丢失")
    if dirty_files:
        print(f"  源不可编码    : {dirty_files} 会话 / {dirty_chars} 字符"
              f"   ← lone surrogate，--apply 会崩，v2.14 已自动按 U+FFFD 落盘")
    print(f"  空/无消息会话: {empty_files}")
    print(f"  消息总数     : {total_msgs}")
    print(f"  将生成轮次   : {total_turns}")
    print(f"  丢弃非消息行 : {total_dropped}   ← 仅结构行，不含上述内容丢失")
    print(f"  解压后总体积 : {human(total_raw)}")
    print()
    print("  ── 字符级守恒（v2.14 硬判据，独立于 convert 记账）──")
    print(f"  结果   源 {src_res_n} 条 / {src_res_chars} 字符"
          f"  →  输出 {out_res_n} 条 / {out_res_chars} 字符")
    print(f"  reasoning 源 {src_reason_n} 块 / {src_reason_chars} 字符"
          f"  →  输出 {out_reason_n} 块 / {out_reason_chars} 字符")
    print(f"  文本未落地   : {text_miss_items} 条 / {text_miss_files} 会话")
    _rc_delta = src_reason_chars - out_reason_chars
    if _rc_delta:
        print(f"  reasoning 字符差 : {_rc_delta:,}")
    if schema_err_samples:
        print()
        print("  schema 未通过样例：")
        for name, e in schema_err_samples:
            print(f"    {name[:40]:42s} {e}")
    if content_loss_samples:
        print()
        print("  内容丢失样例：")
        for name, one in content_loss_samples:
            print(f"    {name[:34]:36s} cid={one.get('cid')}")
            print(f"      {one.get('reason')}")
            print(f"      {str(one.get('text'))[:70]!r}")
    if text_miss_samples:
        print()
        print("  字符级未守恒样例：")
        for name, miss, rmiss in text_miss_samples:
            print(f"    {name[:34]:36s} 结果缺 {len(miss)} 类"
                  f"{'／reasoning 差 ' + format(rmiss, ',') + ' 字符' if rmiss else ''}")
            for _x, _c in miss[:2]:
                print(f"      ×{_c} {_x[:70]!r}")

    if dirty_samples:
        print()
        print("  源不可编码字符样例（--apply 会自动替换，不会崩溃）：")
        for name, cnt in dirty_samples:
            print(f"    {name[:34]:36s} {cnt} 个字符")

    if args.inspect or not args.apply:
        print()
        print("提示：以上为体检，未写入。加 --apply 执行。")
        if not args.workspace_path:
            print("      --apply 时必须指定 --workspace-path")
        # 【预检失败必须暴露】可转换 != 源会话文件 说明有会话过不了合约校验，
        # 体检阶段就返回非零，别让操作者以为可以照常 --apply。
        #
        # 🔴 v2.14：门槛从「只看 schema」扩到「schema + 内容守恒 + 字符级断言」。
        # v2.13 这里是 `if schema_fail:` 单一条件，于是 content_loss 非空的会话
        # 在体检阶段依然 757/757、exit 0——体检说没事，--apply 才报错，
        # 正是最坏的顺序（DSH v2.13 报告 P0-1 指出的问题）。
        _blocks = []
        if schema_fail:
            _blocks.append(f"{schema_fail} 个会话未通过 v4 合约校验")
        if content_loss_files:
            _blocks.append(f"{content_loss_files} 个会话内容丢失 {content_loss_items} 条")
        if text_miss_files:
            _blocks.append(f"{text_miss_files} 个会话字符级未守恒 {text_miss_items} 条")
        if _blocks:
            print()
            print(f"  [FAIL] {'；'.join(_blocks)}。")
            print(f"         可转换({ok_files}) != 源文件({len(files)})。")
            print("         先修掉这些会话再执行 --apply（详见上方样例）。")
            return 1
        return 0

    if not args.workspace_path:
        print("[FAIL] --apply 需要 --workspace-path")
        return 2

    ws_dir_name = encode_cwd(args.workspace_path)
    print()
    print("=== 开始写入 ===")
    print(f"  工作区   : {args.workspace_path}")
    print(f"  编码目录 : {ws_dir_name}")

    written = 0
    registered = 0
    cached = 0
    invalid = 0
    loss_skip = 0          # v2.14：内容守恒拦截数，与 schema 分开计
    collide = 0            # v2.16：session_id 撞车次数（含被淘汰/拒绝/另写的）
    collisions = []        # v2.16：撞车明细，逐条列出先写/后写与处置
    _written_ids = {}      # v2.16：已写过的 session_id → (源文件名, 源记录数)
    scrubbed_files = 0     # v2.14：源含不可编码字符（lone surrogate）的会话数
    scrubbed_chars = 0
    bad_frame = 0
    for f in files:
        try:
            recs = load_wb(f)
        except OSError:
            continue
        title = pick_title(recs)
        header, events, stat = convert(recs, args.workspace_path, title)
        if stat.get("skipped"):
            continue

        sid = stat["dsh_session_id"]

        # ── 统一验收（v2.15，对应 DSH v2.14 复核报告 P0-C）────────────
        # 旧版这里只做 validate_session + content_loss，**没有做字符级守恒**，
        # 于是 inspect 报 FAIL 的会话 apply 仍会写盘并返回 0（合成复现
        # early_extra_distinct：inspect_exit=1、apply_exit=0）。
        # 现在 inspect 与 apply 共用 evaluate_session()，判据完全一致：
        # schema / content_loss / 独立字符级守恒(text_miss) / reasoning 守恒，
        # 任一不过都不写盘。
        ev_r = evaluate_session(recs, header, events, stat)
        if not ev_r["ok"]:
            if any(w.startswith("schema") for w in ev_r["why"]):
                invalid += 1
                if invalid <= 5:
                    print(f"  [SCHEMA-FAIL] {f.name}: {ev_r['schema_errs'][0]}")
            else:
                # 结构合法但内容没一一落地 —— 与 schema 分开计数、分开归因
                loss_skip += 1
                if loss_skip <= 5:
                    _bits = []
                    if ev_r["content_loss"]:
                        _bits.append(f"{len(ev_r['content_loss'])} 条源内容未落地")
                    if ev_r["text_miss"]:
                        _bits.append(
                            f"{sum(c for _, c in ev_r['text_miss'])} 条结果文本未落地")
                    if ev_r["reason_miss_chars"]:
                        _bits.append(f"{ev_r['reason_miss_chars']} 字符推理未落地")
                    print(f"  [CONTENT-LOSS] {f.name}: " + " / ".join(_bits or ev_r["why"]))
                    for one in (ev_r["content_loss"] or [])[:2]:
                        print(f"                  · {one.get('reason')} | cid={one.get('cid')} "
                              f"| {one.get('text')!r}")
                    for _x, _c in (ev_r["text_miss"] or [])[:2]:
                        print(f"                  · 结果文本缺 {_c} 条 | {_x[:60]!r}")
            continue
        if ev_r["scrub_chars"]:
            scrubbed_files += 1
            scrubbed_chars += ev_r["scrub_chars"]

        out = dsh / "sessions" / ws_dir_name / sid / "session.v4.jsonl.zstd"
        # 🔴 v2.16（DSH v2.15 复核报告 P0-2）：同一 session_id 在源里出现两次时，
        # **绝不允许静默覆盖**。v2.15 只告警、照写、exit 0，等于确定性丢一份。
        #
        # 现在按 --on-duplicate-sid 处理，默认 abort：
        #   abort       → 拒绝写入本份并记冲突，最终 exit 1，由人决定
        #   keep-longer → 比较两次的源记录数，短的那份被淘汰（**显式记录被淘汰的是谁**）
        #   keep-first  → 先到先得，后到的淘汰
        #   keep-both   → 后者加源路径后缀另写一份，两份都在（推荐用于无法判断时）
        if sid in _written_ids:
            _prev_name, _prev_nrec = _written_ids[sid]
            _this_nrec = len(recs)
            _policy = args.on_dup_sid
            _line = (f"{sid}  |  先: {_prev_name} ({_prev_nrec} 条)"
                     f"  |  后: {f.name} ({_this_nrec} 条)")
            if _policy == "abort":
                collisions.append(_line + "  |  策略=abort，拒绝写入后一份")
                print(f"  [DUP-SESSION-ID] {f.name}: session_id={sid} 已存在，"
                      f"按默认策略 **拒绝写入**（不再覆盖）")
                print(f"                   先写: {_prev_name} ({_prev_nrec} 条)  "
                      f"本份: {f.name} ({_this_nrec} 条)")
                print(f"                   如需保留某一份，显式加 "
                      f"--on-duplicate-sid keep-longer|keep-first|keep-both")
                collide += 1
                continue
            if _policy == "keep-first":
                collisions.append(_line + "  |  策略=keep-first，淘汰后一份")
                print(f"  [DUP-SESSION-ID] {f.name}: 策略 keep-first，保留先写的"
                      f" {_prev_name}，本份淘汰")
                collide += 1
                continue
            if _policy == "keep-longer":
                if _this_nrec > _prev_nrec:
                    collisions.append(_line + f"  |  策略=keep-longer，淘汰先写的那份")
                    print(f"  [DUP-SESSION-ID] {f.name}: 策略 keep-longer，"
                          f"本份 {_this_nrec} 条 > 先写 {_prev_nrec} 条 → 覆盖（**先写的被淘汰**）")
                else:
                    collisions.append(_line + "  |  策略=keep-longer，淘汰后一份")
                    print(f"  [DUP-SESSION-ID] {f.name}: 策略 keep-longer，"
                          f"本份 {_this_nrec} 条 <= 先写 {_prev_nrec} 条 → 本份淘汰")
                    collide += 1
                    continue
            if _policy == "keep-both":
                # 后者用源文件名后缀区分，避免覆盖
                _suffix = f.name.replace(".jsonl", "")[:8]
                _out2 = (dsh / "sessions" / ws_dir_name /
                         f"{sid}__{_suffix}" / "session.v4.jsonl.zstd")
                collisions.append(_line + f"  |  策略=keep-both，后一份写入 {_out2.parent.name}")
                print(f"  [DUP-SESSION-ID] {f.name}: 策略 keep-both，"
                      f"后一份另写为 {_out2.parent.name}")
                out = _out2
        _written_ids[sid] = (f.name, len(recs))
        _nbytes, _scrub_n = write_session(out, header, events)
        if _scrub_n:
            scrubbed_files += 1
            scrubbed_chars += _scrub_n
            if scrubbed_files <= 5:
                print(f"  [SRC-DIRTY] {f.name}: 源含 {_scrub_n} 个不可编码字符，"
                      f"已按 U+FFFD 落盘")
        # 立刻按 DSH 的 asheader 判据回读自检：首帧必须恰好一行 header
        if not verify_frames(out, header):
            bad_frame += 1
            if bad_frame <= 5:
                print(f"  [FRAME-FAIL] {sid}: 首帧不是单行 header")
            try:
                out.unlink()
            except OSError:
                pass
            continue
        # projcache 是派生投影缓存：写失败只影响首屏读取速度，
        # 不影响会话日志落盘与最终可见性（DSH 会按需重建）。
        if write_projcache(dsh, header, events):
            cached += 1
        written += 1

        if register_in_workspace(dsh, args.workspace_path, sid, title):
            registered += 1

        if written % 50 == 0:
            print(f"  已转换 {written} 个…")

    print()
    print("=== 完成 ===")
    print(f"  写入会话文件 : {written}")
    if collide:
        print(f"  ⚠ session_id 撞车 : {collide}   ← 源里存在同名会话副本，后者覆盖前者；"
              f"实际落盘数 = {written - collide}")
    print(f"  projcache 条目: {cached}   ← 派生投影缓存，缺了会自动重建")
    print(f"  schema 未通过 : {invalid}")
    if loss_skip:
        print(f"  内容守恒拦截 : {loss_skip}   ← 结构合法但内容没一一落地，未写盘")
    if scrubbed_files:
        print(f"  源不可编码字符: {scrubbed_files} 会话 / {scrubbed_chars} 字符"
              f"   ← 已按 U+FFFD 落盘（源数据损坏，非转换丢失）")
    print(f"  首帧不合规   : {bad_frame}   ← 这类会被 DSH 静默丢弃，已自动跳过")
    print(f"  新登记到工作区: {registered}")
    print(f"  输出目录     : {dsh / 'sessions' / ws_dir_name}")
    if cached < written:
        print()
        print(f"  [i] 有 {written - cached} 个会话没写进 projcache（派生缓存）。")
        print("      这只影响 DSH 首次列出的读取速度，会话文件已经落盘，")
        print("      列表可见性不受影响：DSH 会按需重新生成投影缓存。")
    # 【退出码】跳过任何会话都必须让调用方看到失败。
    # v2.11 及以前这里无条件 return 0，即使 invalid>0 也报成功，
    # 是「756 个源文件静默少 5 条」的直接原因。
    exit_code = 0
    if invalid:
        print()
        print(f"  [FAIL] 有 {invalid} 个会话未通过原生 v4 合约校验，已跳过未写入。")
        print("         源文件存在但目标未生成 = 迁移不完整，本次退出码为 1。")
        print("         请先看上面的 SCHEMA-FAIL 明细；确认要跳过时显式加")
        print("         --allow-skipped 并保留本输出作为跳过记录。")
        if not args.allow_skipped:
            exit_code = 1
        else:
            print("         [allow-skipped] 已按 --allow-skipped 放行，但仍计入跳过统计。")
    if loss_skip:
        print()
        print(f"  [FAIL] 有 {loss_skip} 个会话内容守恒未通过，已跳过未写入。")
        print("         这些会话结构完全合法，但源里的真实结果/推理没有全部落地——")
        print("         写进去就是一份'看起来正常'的残缺历史。")
        if not args.allow_skipped:
            exit_code = 1
        else:
            print("         [allow-skipped] 已按 --allow-skipped 放行，但仍计入拦截统计。")
    if bad_frame:
        print()
        print(f"  [FAIL] 有 {bad_frame} 个会话首帧不合规，已删除未保留。")
        if not args.allow_skipped:
            exit_code = 1
    # 🔴 v2.16（P0-2）：撞车必须影响退出码。
    # v2.15 只在汇总行打印「实际落盘数」却仍 exit 0，等于「报了但没拦」。
    if collide and args.on_dup_sid == "abort":
        print()
        print(f"  [FAIL] 有 {collide} 个 session_id 撞车，已按默认策略拒绝写入后一份。")
        print("         源里同一 ID 存在多份副本，盲目覆盖等于丢一份历史。")
        print("         请人工确认后显式选择：")
        print("           --on-duplicate-sid keep-longer  保留记录数更多的")
        print("           --on-duplicate-sid keep-first   保留先遇到的")
        print("           --on-duplicate-sid keep-both    两份都写（后者加源后缀）")
        exit_code = 1
    print()
    print("下一步：重启 DSH，检查工作区会话列表是否出现这些历史。")
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
