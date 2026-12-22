# AGENTS.md — agent-migrate 仓库规则

## Git 工作流

- 开始前运行 `git status --short`；工作区必须干净。
- 一个任务一个分支：`feat/<topic>`、`fix/<topic>`、`docs/<topic>`。
- `main` 是稳定分支，不直接 push；改动走 PR，CI 通过后合并。
- 多 AI 并行用 worktree：`git worktree add ../agent-migrate-<task> -b feat/<task>`。
- 提交前运行：
  - `python -m compileall -q lib adapters stages tools`
  - `python -m pytest tests/ -q`
  - `git diff --check`

## 仓库边界

- 本仓库只处理迁移工具、包恢复和迁移经验。
- `agent-assets` 的业务改动（v5-B、Obsidian、chan-analysis 等）不混进本仓库。
- 跨机运行时差异只记录“同名 Claw 副本、ROOT/Python/Node 探测、双分支维护、`--no-remote` 干跑”这类迁移经验。
- 不提交迁移状态、会话原文、密钥或本地生成包。

## 回滚

- 共享分支回滚用 `git revert`；禁止在 `main` 上 `git reset --hard`。
