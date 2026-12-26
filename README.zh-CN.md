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

## 修复已有划分

输入须同时有 group 和 split。输出到新路径，保留全部记录，仅改 split，按
ID 排序。分割与修复通过同目录临时文件和硬链接防止覆盖及写入半成品，
请使用支持硬链接的文件系统。重定向报告时也请另选新文件名。

```sh
python3 evalsplit_guard.py repair examples/repairable.csv reviewed.jsonl \
  --lock-near --chronological --json > review.json
python3 evalsplit_guard.py audit reviewed.jsonl
```

- 会话相同、文本相同或归一化相同的记录会连成不可拆分的簇。
  `--lock-near` 额外锁定近重复，包含原来在同一分区的近重复。
  连接可传递，链两端可能差别很大。不开启时仍会审计近重复。
- 默认优先最少移动记录，再尽量减少从训练集移出的记录。仅在并列时用
  `--seed`（默认 42）决定。保留原有非空分区，不保证类别平衡或比例。
  `--chronological` 与显式种子互斥，要求完整时间列，将 UTC 时间范围
  相交或相接的簇合并，分区间时间严格递增。块数不足时返回 2，不写候选。
- 报告含原始和候选审计、指纹、迁移统计与全部 ID 的分配表
  `assignment`，请妥善保管。`links` 给出形成簇所需的连接依据。
  `unresolved` 保留归一化文本相同但标签或来源有分歧的证据，即使已经
  同区。修复不接受放宽预算。仍有告警或冲突则保留候选并返回 1，
  判断时需看顶层 `passed` 和退出码。工具不会改标签或删除记录。
- 示例从 8 项告警降至 0，移动 5 行，训练、验证、测试集从 5/2/3
  变为 6/1/3。其中 h 和 j 从训练集进入测试集。**不能用已训练过这两行的
  模型直接评估新测试集**，应从干净起点重新训练或使用独立留出集。
  保存原始数据、分配表、工具及 Python 版本，按 ID 回填后复查指纹。

高重复数据可能在远低于五万行时触发索引上限。更多细节见
[修复算法与限制](README.md#repair-an-existing-split)。
