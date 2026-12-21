---
name: agent-migrate
description: 把一个 AI Agent 运行时的全部资产（会话历史、记忆、人格文件、技能、定时任务、工作区）安全迁移到另一个运行时或另一台机器；也支持把 WorkBuddy 迁移助手导出的 zip 包恢复到本机 DSH / 本机 WorkBuddy。当用户提到「迁移 Agent」「换电脑后恢复会话」「迁移包恢复」「WorkBuddy 迁到 DSH」「claude code 备份恢复」「会话历史搬迁」「迁移后会话不见了」「目标机已有会话会不会被覆盖」时使用。内置四道安全闸与跨产品 id 归一化交叉校验，默认只读、默认不覆盖。
origin: custom
version: 1.1.0
---

# agent-migrate · Agent 资产迁移

把一个 AI Agent 运行时的资产安全搬到另一个地方。**它的核心价值不是"能搬"，
是"错了能停、停了能查、查了能回滚"。**

## 这个 skill 解决什么问题

换电脑、换运行时、做备份时，Agent 的资产分散在几个完全不同的层次里：

| 层 | 典型形态 | 迁移难点 |
|---|---|---|
| 会话历史 | JSONL / 多帧 zstd / SQLite | 格式各异，压缩方式不同 |
| 会话元数据 | SQLite 表 + 软删标记 | 三态语义（存活/软删/不明） |
| 长期记忆 | MEMORY.md 等 | 该追加还是该覆盖 |
| 人格设定 | SOUL.md / USER.md | 该覆盖还是该并存 |
| 技能 | skills/ 目录树 | 目录级冲突 |
| 定时任务 | rrule 配置 | id 冲突 |
| 工作区 | 大文件树 | 体量大、路径要重映射 |

每一层"该覆盖还是该保留"的答案**都不一样**，而且没有统一约定。
凭直觉猜，就会在某一层静默丢数据。

## 核心设计：四道闸

```
00 detect ──→ 20 plan ──→ 30 confirm ──→ 40/50 apply ──→ 60 verify
                │            │              │
                │            │              └─ 闸4 撞车预检（目标已有会话？）
                │            └─ 闸3 确认记录（指纹 + 落点绑定，必须真 TTY）
                └─ 闸2 id 归一化交叉校验（两种口径结果必须不同）
            闸1 挂载点拦截（不在网盘直接操作）
```

### 闸 1 · 挂载点拦截

在 NFS / 网盘挂载点上扫描或解压大目录，会因断连产生「**文件存在但内容不全**」
的假象，而且极慢。所有阶段开头都会拦。

### 闸 2 · id 归一化交叉校验

跨产品比对会话 id 时，两边的形态往往不同（一边裸 uuid、一边带 `session-` 前缀）。
如果归一化写错，结果会是「撞车 0 个」—— 一个**看起来完全正常**的致命假结论。

所以这里同时算两种口径，**期望两者不同**：

| 结果 | 含义 | 处置 |
|---|---|---|
| 两个数不同 | 前缀规则真的生效了 | 用补前缀那一份，继续 |
| 相同且都 > 0 | 目标目录名原来不带前缀 | 适配器 `id_prefix` 声明错了 |
| 相同且都 = 0 | 前缀被重复叠加（`session-session-xxx`） | 归一化坏了，停 |

### 闸 3 · 确认记录绑定

确认记录里必须写入**规划指纹**与**落点路径**，两者任一不匹配就拒跑。
防止「上次的确认」被这次复用 —— 这是真实踩过的坑：跑过一次迁移、几天后重跑，
旧确认文件还在，`--apply` 直接放行，而这次要覆盖的是另一批数据。

`confirmed_by` 必须是 `interactive-tty`。Agent 拿不到 tty，所以**伪造不出**
确认记录。这是有意的能力边界，不是"防君子"。

> ⚠️ `isatty()` 不可信：Git Bash 下 `python x.py < /dev/null` 时
> `sys.stdin.isatty()` 与 `os.isatty(0)` **都返回 True**。
> 本项目的 `ui.is_tty()` 用**探针**（真调一次 `input`）实测。

### 闸 4 · 撞车预检

写入前扫目标机已有会话 id，与源 id 取交集。命中就停，一个字节都不写。

## 迁移包 → 本机 DSH / 本机 WorkBuddy（阶段 70）

输入是 **WorkBuddy 迁移助手导出的 zip** 时，不要硬套 `20_plan → 50_dsh`
（那是两个运行中目录之间的迁移）。新入口：

```text
stages/70_package_restore.py plan --product dsh|workbuddy \
  --package wb.zip --target <目标根> \
  [--workspace-package wb-workspaces.zip --workspace-destination <空目录>] \
  [--claw-package claw-workspaces.zip --claw-destination <空目录>] \
  [--workspace-path <DSH 工作区>] [--importer <import.py>] \
  [--with-skills] [--include-credentials] [--allow-skipped]

python3 stages/70_package_restore.py confirm   # 真终端，输入 YES
python3 stages/70_package_restore.py apply
python3 stages/70_package_restore.py verify
```

两种产品的分工必须分清：

- **DSH**：会话走仓库内 `lib/wb2dsh.py`（先 `--inspect` 再 `--apply`）；只有
  `--with-skills` 才复制 `skills/`，同名目录跳过；`--workspace-path` 必填；目标已有
  同 id 会话时直接拦截，不做覆盖。
- **WorkBuddy**：主包（DB 等）交给外部 `workbuddy-migration-assistant` 的
  `scripts/import.py`，本阶段只做 dry-run / apply 编排；导入器不内嵌、不 vendor
  （无许可证）。运行中的 WorkBuddy 会在 plan 阶段警告、apply 阶段拒绝写入。
- **两种产品共同**：`wb-workspaces.zip` / `claw-workspaces.zip` 由本阶段的
  `lib/pkg.py` 安全解压，不把大包交给 importer；解压目标必须为空，且 apply 前会
  再检查一次；不传 `--overwrite`；默认不迁移凭据。

计划阶段只读；确认闸绑定 plan 指纹与目标根目录；apply 前重新校验包身份（大小 +
mtime_ns）和主包 checksums。`pkg.py` 会把重复条目、CRC 冲突、symlink、路径穿越
分别列为体检项，而不是直接解压。详细命令与实测经验见
`docs/package-restore.md`。

## 现在就做：核对当前环境

```bash
python3 stages/00_detect.py            # 探测装了哪些产品
python3 stages/20_plan.py --source workbuddy --target dsh
cat state/规划表.md                    # 🔴 人工读一遍
python3 stages/collide_report.py       # 只读：会不会覆盖目标已有会话
```

规划表里必须逐项核对：源目录、会话数、字节数、**覆盖策略**、**撞车数**。

## 覆盖策略矩阵（本项目最该被读的部分）

不同层的默认行为**不一样**，这是设计而非疏漏：

### WorkBuddy / Claude-Code 结构

| 对象 | 默认 | 带 `--overwrite` | 说明 |
|---|---|---|---|
| 会话文件 | `skip-if-exists` | `overwrite` | 同路径已存在就跳过 |
| 会话表 | `merge-ignore` | `merge-replace` | `INSERT OR IGNORE` / `REPLACE` |
| 长期记忆 `MEMORY.md` | **`append`** | `append` | ⚠️ **追加**，不是跳过 |
| 人格文件 | `rename-imported` | `rename-imported` | 写成 `X.imported.md`，**不动原件** |
| 技能目录 | `skip-if-exists` | `skip-if-exists` | 整目录级 |
| 设置 / MCP | `target-wins` | `target-wins` | 键级合并，目标优先 |

两处最容易误判：
- **`MEMORY.md` 是追加**。用户以为"我的记忆不会被改"，实际目标内容在前、
  分隔符之后**接了源的内容**。
- **人格文件是另存**。`SOUL.md` / `USER.md` / `IDENTITY.md` 走 `rename-imported`，
  生成 `SOUL.imported.md`，原件一字不动。这意味着迁移**不打算统一**两边的
  人格设定 —— 你要自己决定用哪份。

### DSH 结构

| 对象 | 默认 | 说明 |
|---|---|---|
| 会话文件 | **`overwrite`** | 🔴 裸 `open(path,"wb")`，无备份无询问 |
| 投影缓存 | `overwrite` | 派生缓存，可从会话文件重建 |
| 工作区注册表 | `merge-append` | 追加 sessionIds，不删原有条目 |

**同一个概念在两个阶段行为完全相反**：WorkBuddy 侧会话文件是 skip，
DSH 侧是裸覆盖。只读其中一个阶段的代码，会得出错误结论。

## 三个必须知道的数据陷阱

### 1. 多帧压缩流必须跨帧读

DSH 的会话是**流式 zstd 多帧**：帧 0 只有一行 header，事件在后续帧。

```python
# ❌ 只拿到第一帧（就是那行 header）
raw = zstd.ZstdDecompressor().decompressobj().decompress(file_bytes)

# ✅ 跨帧聚合
with open(p, "rb") as f:
    with zstd.ZstdDecompressor().stream_reader(f) as r:
        raw = r.read()
```

用错写法的后果：9,657,903 B 的会话被读成「只有 1 行」，据此判断「这是空壳，
可以覆盖」，覆盖就真的删掉了 7,431 条事件的历史。**全程不报错。**

`lib/sessionlog.count_events()` 是正确的读法，用它。

### 2. 文件大小不能推断内容量

zstd 对重复填充压缩率极高。实测同一个产品里：

| 文件大小 | 实际事件数 |
|---|---|
| 16,856 B | 53 |
| 159,823 B | 427 |
| 9,657,903 B | 7,431 |

也有 46 KB 却只有 89 条的。**判断"有没有内容"只能解压后数行数。**

### 3. 三态必须互斥且覆盖全集

会话的 `deleted_at` 有三种含义：

```
LIVE    = IS NULL     确认存活
SOFT    = > 0         确认软删
UNKNOWN = = -1        状态不明
```

**不要把 `-1` 并进任何一边**。猜"已删"→ 带 `--include-soft-deleted` 会连它们
一起删；猜"活着"→ 默认口径会删。两边都可能误删。做成独立第三态，不确定性
就变成可见的数字。

`lib/tristate.py` 带**运行时自检**：三者相加 ≠ 总数、或有重叠、或有 NULL 未落
存活态，立即报错，不输出看似正常的错位计数。

## 编排顺序（重要：不是随便排的）

```
1. 撞车预检       ← 必须在任何写入之前
2. 源产品必须退出  ← 读到的不能是写了一半的文件
3. 确认闸
4. 体检（inspect）
5. 写入（apply）
6. 验收（数字对得上，不是"脚本说成功"）
```

「源产品必须退出」放在很靠前，是因为它的失败模式最隐蔽：读正在被改写的
JSONL 不会报错，只是内容不完整，等到验收才暴露，而且看起来像转换器有 bug。

## 验收：什么才算成功

| 检查项 | 判据 |
|---|---|
| 三态自检 | 存活 + 软删 + 不明 = 总数 |
| 会话落盘 | 目标侧会话数 = 预期数 |
| 可解析性 | 解压失败数 = 0（DSH 会**静默丢弃**损坏会话） |
| 内容量 | 事件总数与预期一致（不是看文件大小） |
| 撞车处置 | 每个被覆盖的会话都有明确记录和备份 |

**"退出码 0" 不是验收判据。** 转换器在有会话被拒时退出码为 1，那是设计行为；
而它也可能在丢掉内容的情况下退出 0。

## 排障速查

| 现象 | 先查什么 |
|---|---|
| 撞车数异常为 0 | 两边 id 形态是否一致（裸 uuid vs 带前缀） |
| 会话"不见了" | 解压是否跨帧；DSH 对 corrupt 会话静默丢弃 |
| 会话在但内容少 | 是不是用了 `decompressobj().decompress()` |
| `--apply` 报指纹不符 | 规划之后源变了，重跑 20 → 30 |
| 确认被拒 | 是不是非交互环境；确认记录是否属于另一批 |
| 迁移后记忆变了 | `MEMORY.md` 是 append 语义，目标内容在后 |

## 新增一个产品适配器

在本项目 `adapters/` 下写一个文件，声明四件事即可，**不用改流水线**：

```python
from adapters import register
from adapters.base import Adapter, SessionSpec

register(Adapter(
    key="myagent",
    display="My Agent",
    env_var="MYAGENT_HOME",
    default_rel=".myagent",
    session=SessionSpec(
        pattern="sessions/*/*.jsonl",
        id_from="dirname",        # 或 "header"
        id_prefix="",
        compressed="plain",       # 或 "zstd-frames"
    ),
    rules=[...],                  # 覆盖策略声明
    lock_paths=[...],
))
```

然后在 `adapters/__init__.py` 末尾 import 它。

## 红线

1. ❌ 不要在挂载点上直接校验或解压大包
2. ❌ 不要用文件大小判断会话有没有内容
3. ❌ 不要用 `decompressobj().decompress()` 读多帧压缩流
4. ❌ 不要在撞车数 > 0 时直接 `--force-overwrite`，先备份
5. ❌ 不要把 `deleted_at = -1` 并进存活或软删
6. ❌ 不要用「退出码 0」当验收结论
7. ❌ 不要跳过人工确认步骤，也不要试图让 Agent 伪造它
