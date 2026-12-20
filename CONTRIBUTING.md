# 贡献指南

感谢贡献。这个项目的价值几乎全在"能拦住错误"上，所以贡献方向也是这个。

## 最有价值的三种贡献

### 1. 新适配器（支持更多 Agent 运行时）

在 `adapters/` 下加一个文件，声明四件事：根目录、会话文件形态、覆盖策略、
运行期锁路径。**不用改流水线。**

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
        id_from="dirname",         # "dirname" 取父目录名 / "header" 解压读首行
        id_prefix="",              # 目标侧 id 是否需要补前缀
        compressed="plain",        # "plain" / "zstd-frames"
    ),
    rules=[],                      # 见 lib/overwrite.py 的策略常量
    lock_paths=[],
))
```

然后 `adapters/__init__.py` 末尾 import 它。

**请同时提供一个能生成最小假数据的测试**，否则我们无法验证它的会话读取路径。

### 2. 一条新的踩坑记录（`docs/pitfalls.md`）

按现有格式追加，**务必写清"为什么没被拦住"** —— 这一栏比"根因"更有教学价值，
它记录的是思维的盲区，不是代码的 bug。

### 3. 一个能证伪的测试

比"验证功能正常"更珍贵的，是"验证错误会被发现"。
`tests/test_sessionlog.py::test_decompressobj_would_be_wrong` 是范例：
它断言**错误读法确实会失败**，从而证明检查机制真的在工作。

## 代码约定

- Python ≥ 3.9，只用标准库 + `zstandard`
- 不引入其他运行时依赖（这是个"能在一台裸机上跑起来"的工具）
- 所有新增的"安全"逻辑，必须附带一条**绕过测试**（证明它真的拦得住）
- 注释里解释"为什么"，不要解释"是什么"

## 提交前自检

```bash
python -m compileall -q lib adapters stages
python -m pytest tests/ -q
```

## 什么不会合并

- 默认行为变得更激进（例如把 `skip-if-exists` 改成 `overwrite`）
- 移除人工确认点，或让 Agent 可以绕过它
- 用文件大小代替解压计数
- 在挂载点上直接操作的"优化"
- 引入需要联网或需要账号的依赖

## 报告 bug

请附上：

1. `python3 stages/00_detect.py` 的输出（脱敏后）
2. `state/run.log` 的相关片段
3. 你期望发生什么 vs 实际发生了什么

**不要附真实会话内容** —— 那里面有你的完整对话历史。
用 `tests/conftest.py` 里的工具造一份最小复现数据。
