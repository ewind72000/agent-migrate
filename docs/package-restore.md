# 迁移包恢复到本机：DSH 与 WorkBuddy

`stages/70_package_restore.py` 处理的是**迁移助手导出的 zip 包**，不是两个正在
运行的 Agent 目录。它把一条迁移包分别恢复到：

- 本机 **DSH**（会话 + 可选 skills，工作区/Claw 大包由本阶段安全解压）；
- 本机 **WorkBuddy**（主包交给外部迁移助手 `import.py`，工作区/Claw 仍由本阶段
  安全解压）。

旧的 `20_plan.py → 50_dsh.py` 流程保留不变；`70` 是新增的“迁移包 → 本机”入口。

## 输入包

WorkBuddy 迁移助手常见导出一个主包和两个大包：

| 包 | 典型文件 | 内容 |
|---|---|---|
| 主包 | `wb.zip` | `manifest.json`、`db/workbuddy.db`、`projects/*/*.jsonl`、`skills/`、`configs/`、`memory/` 等 |
| 工作区包 | `wb-workspaces.zip` | `manifest.json` + `workspaces/<project_id>/...` |
| Claw 包 | `claw-workspaces.zip` | 顶层 `Claw/` 等工作区文件 |

主包可以是 zip 或目录；`--workspace-package` / `--claw-package` 目前按 zip
处理。工作区包可能出现**大量重名条目**——本机实测一个包里 59,568 条记录去重后是
44,619 个唯一文件，重名条目 CRC 全部相同。`lib/pkg.py` 把“条目数 / 唯一文件数 /
CRC 冲突数”分开统计，并在有 CRC 冲突时直接拦截，避免把坏包误当正常文件数。

## 共同安全闸

`plan` 是只读的；`confirm` 必须在真实终端中输入 `YES`；`apply` 重新校验计划指纹
和所有包的身份（大小 + mtime_ns）及主包 checksums，并再次检查大包目标是否仍为空。

默认拦截项：

- 主包缺少/损坏 `manifest.json`，或 manifest checksums 校验失败；
- zip 绝对路径、盘符、`..` 穿越、NUL、symlink 条目；
- 主包/工作区/Claw 包有 CRC 冲突的重名条目；
- 工作区或 Claw 解压目标已存在且非空；
- DSH 目标已有同 id 会话（本阶段不做覆盖）；
- DSH 侧找不到 `lib/wb2dsh.py` 转换器；WorkBuddy 侧找不到导入器；
- WorkBuddy 导入器 dry-run 失败。

`WorkBuddy 正在运行` 在 plan 阶段只是警告；apply 前如果主进程仍在，会直接拒绝。
导入器**没有传 `--overwrite`**，其默认冲突策略保留；若要覆盖，必须由用户显式驱动
外部导入器，本阶段不会替用户打开这个开关。

## 恢复到本机 DSH

```bash
python3 stages/70_package_restore.py plan --product dsh \
  --package /path/to/wb.zip \
  --workspace-package /path/to/wb-workspaces.zip \
  --workspace-destination /path/to/restored-workspaces \
  --claw-package /path/to/claw-workspaces.zip \
  --claw-destination /path/to/restored-claw \
  --workspace-path /path/to/dsh/workspace \
  --with-skills

python3 stages/70_package_restore.py confirm   # 真终端
python3 stages/70_package_restore.py apply
python3 stages/70_package_restore.py verify
```

要点：

- `--workspace-path` 必填，必须是已经存在的 DSH 工作区目录；
- `--with-skills` 才会从主包复制 `skills/`，同名目录一律跳过、不覆盖；
- 会话转换调用本仓库的 `lib/wb2dsh.py`：先 `--inspect`，再 `--apply`；转换器报告
  有会话被跳过时，默认拦截，确认可接受后才加 `--allow-skipped` 重新 plan；
- 工作区/Claw 由本阶段用 `lib/pkg.py` 解压，**不**把大包交给 importer 裸解压；
- 本阶段不写凭据；不要把 WorkBuddy 的登录凭据包当作普通数据复制。

## 恢复到本机 WorkBuddy

```bash
python3 stages/70_package_restore.py plan --product workbuddy \
  --package /path/to/wb.zip \
  --target ~/.workbuddy \
  --importer ~/.workbuddy/skills/workbuddy-migration-assistant/scripts/import.py \
  --workspace-package /path/to/wb-workspaces.zip \
  --workspace-destination /path/to/restored-workbuddy-workspaces \
  --claw-package /path/to/claw-workspaces.zip \
  --claw-destination /path/to/restored-claw

python3 stages/70_package_restore.py confirm   # 真终端
python3 stages/70_package_restore.py apply
python3 stages/70_package_restore.py verify
```

WorkBuddy 侧使用**外部可选依赖** `workbuddy-migration-assistant`。它的
`scripts/import.py` 当前没有附带许可证，本项目不 vendor 它，只支持自动发现：

1. `--importer` 显式指定；
2. 环境变量 `WORKBUDDY_IMPORTER`；
3. `~/.workbuddy/skills/workbuddy-migration-assistant/scripts/import.py`；
4. `~/agent-assets/skills/workbuddy-migration-assistant/scripts/import.py`。

阶段 70 调用它时使用：

```text
python3 import.py --package <主包> --target <目标> \
  --dry-run|--apply  --auto-map|--no-auto-map  --no-credentials \
  [--path-map SRC=DST ...]
```

注意：

- 本阶段**不把** `--workspaces-package` 转交给 importer：工作区包先由本阶段安全解压，
  避免它的 `fs.extract_workspace_bundle` 在目标已有文件时直接覆盖；
- 默认不迁移凭据（等价于外部工具 `--profile auto` 的 `--no-credentials`）；
  确实需要时加 `--include-credentials` 并在计划表里逐项核对；
- apply 会检查 WorkBuddy 主进程必须已退出；
- apply 前后读取目标 `workbuddy.db` 的 sessions/automations/workspaces/automation_runs
  数量做验收，并检查 DB `integrity_check`；如果目标库不存在，验收只能报告“无库”。

## 历史经验写进流程

本条流水线沉淀自 2026-12-19/20 的跨机迁移：

- 主包先做体检与 checksums 校验；`projects/*/*.jsonl` 的会话头用于撞车预检；
- 工作区/Claw 解压前后不得覆盖目标；目标目录必须为空，人为预建的文件会触发拦截；
- WorkBuddy 应用必须在完全退出后才写 DB；
- DSH 与 WorkBuddy 的 skills 同名不覆盖；技能选择需要显式 --with-skills；
- 外部工具只做可发现依赖，不复制无许可证代码；
- 每个阶段都留下 plan / confirm / apply / verify 证据，而不是只输出一句“成功”；
- 恢复 `claw-workspaces.zip` 后，WorkBuddy 与 DSH 的 `Claw` 是两份不同宿主的运行时副本，不是同一份代码：两者的 `ROOT`、Python/Node 探测不同。同名的 `sync_obsidian.py`、`v5b_tail.py` 等业务脚本必须分别在 `workbuddy` / `main` 分支维护，禁止整文件互拷；验收要各跑对应解释器，并用 `--no-remote` 做一次干跑。

## 与旧 archive 工具的区别

`lib/archive.py` 是早期迁移排查用的清单/解压工具：`safe_extract` 对穿越路径是
**跳过**，不做 CRC/symlink/manifest 检查。阶段 70 使用 `lib/pkg.py`：对路径穿越、
symlink、CRC 冲突、checksums 校验直接报错；需要“先体检再写入”的场景不要用
`lib/archive.py` 代替。
