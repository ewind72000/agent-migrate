## 改了什么

<!-- 一句话说明迁移工具/文档的变更范围。 -->

## 为什么

<!-- 关联 Issue / 事故 / 迁移场景。 -->

## 怎么验证

- [ ] `python -m compileall -q lib adapters stages tools`
- [ ] `python -m pytest tests/ -q`
- [ ] `git diff --check`
- [ ] 涉及包恢复时，按 `docs/package-restore.md` 的流程做一次 dry-run

## 风险与回滚

<!-- 是否影响迁移状态、包恢复、人工确认闸门？如何回滚？ -->

## 关联

Closes #
