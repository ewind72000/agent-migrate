# 示例

## 典型场景

### 场景 1 · 换电脑前做全量备份

```bash
python3 stages/00_detect.py
python3 stages/20_plan.py --source workbuddy
cat state/规划表.md
python3 stages/collide_report.py
```

只读部分跑完就能回答"我一共有多少资产、分别在哪"。

### 场景 2 · 迁到另一台机器的另一个运行时

```bash
# 新机上：先确认目标有没有同名会话
python3 stages/collide_report.py --source workbuddy --target dsh

# 有撞车就先备份
cp -a ~/.dsh/sessions ~/.dsh/sessions.bak.$(date +%s)

# 体检
python3 stages/50_dsh.py

# 人工确认
bash stages/30_confirm.sh

# 写入
python3 stages/50_dsh.py --apply --force-overwrite

# 验收
python3 stages/60_verify.py
```

### 场景 3 · 只想弄清"会不会覆盖"

```bash
python3 stages/collide_report.py
```

纯只读，什么都不会改。输出会列出每一个会撞车的会话，
以及它的**事件数**（不是文件大小）。
