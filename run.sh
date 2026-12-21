#!/usr/bin/env bash
# agent-migrate · 一键编排
#
# 设计原则：**能自动的自动，必须人来的坚决停下来。**
#
#   00 探测      自动
#   10 校验      自动
#   20 规划      自动
#   30 确认      🔴 停，等人在终端跑
#   40 导入      🔴 单独跑（默认 dry-run）
#   50 DSH       🔴 单独跑（有撞车闸）
#   60 验收      自动
#
# 跑到 30 就退出 0 —— "需要人工介入"不是失败。
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$HERE" || exit 1

PY="${PYTHON:-python3}"
command -v "$PY" >/dev/null 2>&1 || { echo "[FAIL] 找不到 $PY"; exit 1; }

echo "=============================================================="
echo " agent-migrate"
echo "=============================================================="

"$PY" stages/00_detect.py || exit $?
"$PY" stages/20_plan.py   || exit $?

cat <<'MSG'

==============================================================
 ⛔ 需要人工确认
==============================================================

 请先打开 state/规划表.md，逐项核对：
   · 源目录对不对
   · 会话数、字节数是否符合预期
   · 覆盖策略是不是你想要的
   · 撞车数（如果有）你打算怎么处理

 核对无误后，在**交互式终端**里执行：

     bash stages/30_confirm.sh

 然后按阶段继续：

     python3 stages/40_import.py            # dry-run
     python3 stages/40_import.py --apply    # 正式写入
     python3 stages/50_dsh.py               # DSH 体检
     python3 stages/60_verify.py            # 验收

  如果输入是「WorkBuddy 迁移助手导出的 zip 包」，不要走上面的运行目录流程，
  改用新入口（DSH / WorkBuddy 两个目标都支持）：

     python3 stages/70_package_restore.py --help

MSG
exit 0
