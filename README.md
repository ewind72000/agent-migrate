# agent-migrate

> 把一个 AI Agent 运行时的资产安全搬到另一个地方。
>
> **它的核心价值不是"能搬"，是"错了能停、停了能查、查了能回滚"。**

迁移工具最危险的从来不是"导入失败"——失败会报错。真正会出事的是
**"导入成功，但覆盖了什么你并不知道"**。

这个项目把迁移里每一个"该覆盖还是该保留"的决定都显式化了，并且默认全部选
**最保守**的那一侧。

---

## 为什么会有这个项目

一次真实的迁移任务：把一台 Windows 机器上的 AI Agent 资产（~750 个会话、
2 GB 会话数据 + 5.7 GB 工作区）迁到一台 NAS 上的另一个运行时。

过程中遇到的坑，没有一个是"代码写错了"，全都是**语义没对齐**：

| 坑 | 表现 | 后果 |
|---|---|---|
| 两个运行时的会话文件格式不同 | 一边明文 JSONL、一边多帧 zstd | 用错读法会把完整会话读成空壳 |
| 同一个 `deleted_at` 有三种含义 | 存活 / 软删 / 状态不明 | 任何两态归类都可能误删 |
| 同一个概念在两个阶段行为相反 | WorkBuddy 侧会话 skip，DSH 侧裸覆盖 | 只读一半代码会得出错误结论 |
| 目标机已有会话没被检查 | 转换器只管批次内重名 | 11 个原生会话会被静默覆盖 |
| 确认文件没绑对象 | 跑过一次后永久有效 | 重跑时直接放行另一批数据 |
| 文件大小被当成内容量 | zstd 压缩率不稳定 | 9.4 MB 的文件被判定为"空的" |

最后一条差点造成真实数据损失：我据此建议了 `--force-overwrite`，
而那个"空壳"实际有 **7,431 条事件**。

所以这个项目的大部分代码，其实是**检查**。

---

## 快速开始

```bash
git clone <repo> && cd agent-migrate
pip install zstandard

# 1. 探测本机装了哪些 Agent
python3 stages/00_detect.py

# 2. 生成迁移规划（只读）
python3 stages/20_plan.py --source workbuddy --target dsh

# 3. 🔴 人工读规划表，逐项核对
cat state/规划表.md

# 4. 会不会覆盖目标已有会话？（只读，可随时跑）
python3 stages/collide_report.py

# 5. 人工确认（必须真终端）
bash stages/30_confirm.sh

# 6. 执行
python3 stages/40_import.py            # dry-run
python3 stages/40_import.py --apply    # 正式
python3 stages/50_dsh.py               # DSH 转换
python3 stages/60_verify.py            # 验收
```

或者一键跑只读部分：

```bash
bash run.sh    # 跑到「需要人工确认」就停，exit 0
```

### 迁移包恢复到本机（阶段 70）

如果输入是 **WorkBuddy 迁移助手导出的 zip 包**，而不是正在运行的目录，走
`70_package_restore.py`（DSH 与 WorkBuddy 两个目标都支持；详见
[docs/package-restore.md](docs/package-restore.md)）：

```bash
# 恢复到本机 DSH（会话 + 可选 skills；工作区/Claw 由本阶段安全解压）
python3 stages/70_package_restore.py plan --product dsh \
  --package /path/wb.zip \
  --workspace-package /path/wb-workspaces.zip \
  --workspace-destination /path/restored-workspaces \
  --workspace-path /path/dsh/workspace --with-skills
python3 stages/70_package_restore.py confirm   # 必须在真终端
python3 stages/70_package_restore.py apply
python3 stages/70_package_restore.py verify

# 恢复到本机 WorkBuddy（主包交给外部迁移助手 import.py）
python3 stages/70_package_restore.py plan --product workbuddy \
  --package /path/wb.zip --target ~/.workbuddy \
  --importer ~/.workbuddy/skills/workbuddy-migration-assistant/scripts/import.py \
  --workspace-package /path/wb-workspaces.zip \
  --workspace-destination /path/wb-restored-workspaces
python3 stages/70_package_restore.py confirm
python3 stages/70_package_restore.py apply
python3 stages/70_package_restore.py verify
```

WorkBuddy 迁移助手的 `scripts/import.py` 是外部可选依赖，本项目不复制其代码；
阶段 70 默认不覆盖已有 DSH 会话、不覆盖同名 skills，并且在 apply 前再次检查大包
目标仍为空。工作区/Claw 包由 `lib/pkg.py` 严格解压（路径穿越、symlink、CRC 冲突
和 manifest 校验）。

---

## 四道闸

```
00 detect ──→ 20 plan ──→ 30 confirm ──→ 40/50 apply ──→ 60 verify
                │            │              │
                │            │              └─ 闸4  撞车预检
                │            └─ 闸3  确认记录（指纹 + 落点，必须真 TTY）
                └─ 闸2  id 归一化交叉校验
            闸1  挂载点拦截
```

### 闸 1 · 挂载点拦截

在 NFS / 网盘挂载点上扫大目录，断连会产生「文件存在但内容不全」的假象。开头就拦。

### 闸 2 · id 归一化交叉校验

跨产品比对会话 id 时两边形态往往不同（裸 uuid vs `session-` 前缀）。
归一化写错，结果会是「撞车 0 个」——**看起来完全正常**的致命假结论。

本项目同时算两种口径，**期望两者不同**：

| 结果 | 含义 | 处置 |
|---|---|---|
| 两个数不同 | 前缀规则生效 | 用补前缀那份，继续 |
| 相同且都 >0 | 目标目录名不带前缀 | `id_prefix` 声明错了 |
| 相同且都 =0 | 前缀被重复叠加 | 归一化坏了，停 |

> 这个检查在开发时**立刻抓到一个真 bug**：`id_prefix` 配置成空串，
> 于是数据从 11 次撞车变成 0 次，规划表看起来一切正常。

### 闸 3 · 确认记录绑定

确认记录里写入**规划指纹** + **落点路径**，任一不匹配就拒跑。

`confirmed_by` 必须是 `interactive-tty`。**Agent 拿不到 tty，所以伪造不出**
确认记录。这是有意的能力边界。

> ⚠️ `isatty()` 不可信。Git Bash 下 `python x.py < /dev/null` 时
> `sys.stdin.isatty()` 和 `os.isatty(0)` **都返回 True**。
> 本项目用**探针**（真调一次 `input`）实测，三种绕过方式全部拦住。

### 闸 4 · 撞车预检

写入前扫目标机已有会话 id，与源取交集。命中就停，**一个字节都不写**。

---

## 覆盖策略矩阵

不同层的默认行为**不一样**，这是设计而非疏漏。

### WorkBuddy / Claude-Code 结构

| 对象 | 默认 | 带 `--overwrite` | 说明 |
|---|---|---|---|
| 会话文件 | `skip-if-exists` | `overwrite` | 同路径已存在就跳过 |
| 会话表 | `merge-ignore` | `merge-replace` | `INSERT OR IGNORE`/`REPLACE` |
| 长期记忆 `MEMORY.md` | **`append`** | `append` | ⚠️ 追加，不是跳过 |
| 人格文件 | `rename-imported` | `rename-imported` | 写成 `X.imported.md`，不动原件 |
| 技能目录 | `skip-if-exists` | `skip-if-exists` | 整目录级 |
| 设置 / MCP | `target-wins` | `target-wins` | 键级合并，目标优先 |

两处最容易误判：

- **`MEMORY.md` 是追加**。你以为"我的记忆不会被改"，实际目标内容在前、
  分隔符之后接了源的内容。
- **人格文件是另存**。`SOUL.md`/`USER.md`/`IDENTITY.md` 生成 `SOUL.imported.md`，
  原件不动。这意味着迁移**不打算统一**两边的人格设定——你得自己决定用哪份。

### DSH 结构

| 对象 | 默认 | 说明 |
|---|---|---|
| 会话文件 | **`overwrite`** | 🔴 裸 `open(path,"wb")`，无备份无询问 |
| 投影缓存 | `overwrite` | 派生缓存，可从会话文件重建 |
| 工作区注册表 | `merge-append` | 追加 sessionIds，不删原有条目 |

**同一个概念在两个阶段行为完全相反**。只读一半代码会得出错误结论。

---

## 三个数据陷阱

### 1. 多帧压缩流必须跨帧读

```python
# ❌ 只拿到第一帧（就是那行 header）
raw = zstd.ZstdDecompressor().decompressobj().decompress(file_bytes)

# ✅ 跨帧聚合
with open(p, "rb") as f:
    with zstd.ZstdDecompressor().stream_reader(f) as r:
        raw = r.read()
```

用错写法的后果：9.6 MB 的会话被读成「只有 1 行」，判断「这是空壳，可以覆盖」，
覆盖就真删了 **7,431 条事件**。**全程不报错。**

### 2. 文件大小不能推断内容量

zstd 对重复填充压缩率极高。实测同一个产品里：

| 文件大小 | 实际事件数 |
|---|---|
| 16,856 B | 53 |
| 159,823 B | 427 |
| 9,657,903 B | 7,431 |

也有 46 KB 却只有 89 条的。判断"有没有内容"**只能解压后数行数**。

### 3. 三态必须互斥且覆盖全集

```
LIVE    = IS NULL     确认存活
SOFT    = > 0         确认软删
UNKNOWN = = -1        状态不明
```

不要把 `-1` 并进任何一边。猜"已删"→ 带 `--include-soft-deleted` 会连它们
一起删；猜"活着"→ 默认口径会删。做成独立第三态，不确定性就变成**可见的数字**。

`lib/tristate.py` 带运行时自检：相加 ≠ 总数、有重叠、有 NULL 未落存活态，
立即报错，**不输出看似正常的错位计数**。

---

## 项目结构

```
agent-migrate/
├── SKILL.md              # Agent 可加载的技能描述
├── run.sh                # 一键编排（跑到人工确认就停）
├── lib/
│   ├── ui.py             # 日志 / TTY 探针 / 状态读写
│   ├── paths.py          # 跨平台路径（POSIX 拼接、挂载点判断）
│   ├── archive.py        # zip 清单 / 安全解压 / 重名去重
│   ├── pkg.py            # 迁移包体检 / checksums / 严格安全解压
│   ├── pkg_restore.py    # 迁移包 → 本机 DSH / WorkBuddy 编排
│   ├── sessionlog.py     # 🔴 多帧压缩流读取（正确读法在这）
│   ├── overwrite.py      # 覆盖策略矩阵
│   ├── collide.py        # 撞车检测
│   ├── confirm.py        # 确认闸（指纹 + 落点绑定）
│   ├── tristate.py       # 三态计数 + 自检
│   └── wb2dsh.py         # WorkBuddy → DSH 转换器
├── adapters/
│   ├── base.py           # 适配器基类
│   ├── workbuddy.py
│   └── dsh.py
├── stages/
│   ├── 00_detect.py
│   ├── 20_plan.py
│   ├── 30_confirm.py / .sh
│   ├── 40_import.py
│   ├── 50_dsh.py
│   ├── 60_verify.py
│   ├── 70_package_restore.py  # 迁移包 → 本机 DSH / WorkBuddy
│   └── collide_report.py # 只读诊断
├── tests/
└── docs/
```

---

## 扩展：加一个产品只需一个文件

```python
# adapters/myagent.py
from adapters import register
from adapters.base import Adapter, SessionSpec

register(Adapter(
    key="myagent",
    display="My Agent",
    env_var="MYAGENT_HOME",
    default_rel=".myagent",
    session=SessionSpec(
        pattern="sessions/*/*.jsonl",
        id_from="dirname",          # 或 "header"
        id_prefix="",
        compressed="plain",         # 或 "zstd-frames"
    ),
    rules=[],                       # 覆盖策略声明
    lock_paths=[],
))
```

然后在 `adapters/__init__.py` 末尾 import 它。**不用改流水线。**

---

## 依赖

- Python ≥ 3.9
- `zstandard`（读 DSH 等多帧压缩会话时必需）
- WorkBuddy 侧恢复可选依赖：外部 `workbuddy-migration-assistant` 的
  `scripts/import.py`（无内置许可证，不进本仓库；用 `--importer`、环境变量
  `WORKBUDDY_IMPORTER` 或默认发现路径指定）
- Windows / Linux / macOS / fnOS 均可

```bash
pip install zstandard
```

---

## 红线

1. ❌ 不要在挂载点上直接校验或解压大包
2. ❌ 不要用文件大小判断会话有没有内容
3. ❌ 不要用 `decompressobj().decompress()` 读多帧压缩流
4. ❌ 撞车数 > 0 时不要直接 `--force-overwrite`，先备份
5. ❌ 不要把 `deleted_at = -1` 并进存活或软删
6. ❌ 不要用「退出码 0」当验收结论
7. ❌ 不要跳过人工确认，也不要试图让 Agent 伪造它

---

## 贡献

最有价值的贡献是**一个新的适配器**（支持更多 Agent 运行时）或
**一条新的排障条目**（你又踩到了什么坑）。

请先读 [docs/pitfalls.md](docs/pitfalls.md)——里面每一条都对应一次真实事故。

---

## 许可

MIT
