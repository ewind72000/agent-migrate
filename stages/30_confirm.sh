#!/usr/bin/env bash
# 阶段 30 · 人工确认（shell 入口）
#
# 为什么还要一个 .sh：py 版本靠探针判断 tty，但有些终端包装层会让探针失真。
# shell 的 `[ -t 0 ]` 是另一条独立判据，两道都过才放行。
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$HERE/.." || exit 1

if [ ! -t 0 ]; then
    echo "[FAIL] 当前 stdin 不是终端。请在交互式终端里执行。"
    exit 1
fi

exec python3 stages/30_confirm.py "$@"
