# EvalSplit Guard 中文速查

Python 3.9 及以上，标准库即可。所有样例均为虚构数据。运行时离线。

```sh
python3 evalsplit_guard.py audit examples/clean.jsonl
python3 evalsplit_guard.py audit examples/leaky.csv --json
python3 evalsplit_guard.py split examples/tasks.jsonl candidate.jsonl --seed 42
```

第二条命令故意失败，5 条记录触发 12 项发现。同一对记录可能命中多条规则。
退出码 0 表示未超预算（默认零容忍），1 表示超出预算，2 表示参数、
输入、读写或资源限制错误。分割会自动审计，返回 1 时仍保留候选文件，
仅在返回 0 后接入下游。输出文件须为新路径。

使用 UTF-8 CSV 或 JSONL。必填唯一 id、文本 text。审计需 split
（train、validation、test 中至少两种）。分割需 group（会话或轨迹，
至少三组）且不能有 split。可选 label、source、time（带时区）。
各字段为非空字符串，可选列需整列提供或省略。按组约 8/1/1 分配，
不保证样本比例或时间顺序。保存分配文件、种子、版本及指纹。

工具检查精确重复、归一化重复、跨组边界泄漏、标签和来源冲突及时间倒置。
近重复采用字符三元组集合的 Jaccard 相似度，默认阈值 0.8，跳过不足
8 个字符的归一化文本。可能误报、漏报，无法判断语义等价或证明训练集无污染。
报告会包含记录 ID。输入上限 8 MiB、5 万行，索引和候选访问另有限额，
详见[英文说明](README.md)。
