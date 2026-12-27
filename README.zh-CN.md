# EvalSplit Guard 中文速查

[English](README.md) · Python 3.9+ · [MIT 许可](LICENSE)

训练集和测试集里没有重复的题目，也可能出现同一会话的两条记录。用这个离线脚本核对分组、文本和时间，再检查修复方案。样例全部为虚构数据。

## 快速开始

只需标准库，无需安装或账号。用自己的数据时可单独复制 `evalsplit_guard.py`，再分发时请保留 [MIT 声明](LICENSE)。样例和测试需要完整仓库。以下命令在 macOS 或 Linux 上运行，Windows 见[跨平台示例](#跨平台文件与检查)。

```sh
git clone https://github.com/mabjjack-commits/evalsplit-guard.git
cd evalsplit-guard
```

**先找问题。** 在交互终端单独运行，预期退出 **1**。

```sh
python3 evalsplit_guard.py audit examples/repairable.csv
```

首行是 `FAIL 8 findings`。例如 `c` 和 `d` 是不同指令，却把同一会话 `port-8` 拆到了验证集和训练集。8 是命中规则的次数，同一行可能参与多次。

**再修复并验收。** 在同一个终端用新临时目录保存候选和报告。目录所在文件系统需要支持硬链接。

```sh
work=$(mktemp -d) &&
python3 evalsplit_guard.py repair examples/repairable.csv "$work/reviewed.jsonl" \
  --lock-near --chronological --json > "$work/review.json" &&
python3 evalsplit_guard.py verify-repair examples/repairable.csv \
  "$work/reviewed.jsonl" "$work/review.json" --lock-near --chronological
```

预期退出 **0**，显示 `Evidence MATCH`、`Findings before and after 8 0` 和 `Verification gate PASS`。共移动 5 行，其中 `h`、`j` 从训练集移到测试集。**模型若学过这两行，重新划分无法抹去训练历史。** 另取未见数据或从干净起点重新训练。详见[修复策略](#修复已有划分)和[只读验收](#只读验收修复结果)。

## 为数据首次划分训练集和测试集

```sh
out=$(mktemp -d) &&
python3 evalsplit_guard.py split examples/tasks.jsonl "$out/candidate.jsonl" --seed 42 &&
python3 evalsplit_guard.py audit "$out/candidate.jsonl"
```

两步均应退出 0。也可单独运行 `python3 evalsplit_guard.py audit examples/leaky.csv`，观察 5 行数据触发 12 项发现，退出 1。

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

## 跨平台文件与检查

Windows 可在 **cmd.exe** 中用 `py -3` 或 `python` 运行。每条命令写一行，
使用两个互不相同、尚不存在的输出路径。每条执行后立即用 `echo %ERRORLEVEL%`
检查退出码，以下两条预期均为 0。

```bat
py -3 evalsplit_guard.py repair examples\repairable.csv "new split.jsonl" --lock-near --chronological --json > "new report.json"
py -3 evalsplit_guard.py verify-repair examples\repairable.csv "new split.jsonl" "new report.json" --lock-near --chronological
```

- 输入和报告接受带或不带 BOM 的 UTF-8，记录分隔可用 LF 或 CRLF。
  CSV 引号内的换行属于字段值，改动可能改变指纹。候选固定写为无 BOM 的
  UTF-8 和 LF。时间比较采用记录中的 UTC 偏移，不依赖本机时区。
- 输出目录应可信、可写并支持硬链接。分割和修复先关闭同目录临时文件，
  再创建硬链接。目标已存在或系统拒绝链接时返回 2，无复制或覆盖回退。
  该保护仅针对候选文件，不保证断电持久性。重定向可能在程序启动前截断报告。
  Windows PowerShell 5.1 还可能将报告转为 UTF-16，建议用 cmd.exe 或按字节捕获输出。
- 运行 `python3 tests/cli_smoke.py -v` 和 `python3 -m unittest discover -s tests -v`。
  冒烟测试在含中文和空格的临时目录实跑四个命令，需要临时目录支持硬链接。
  回归测试另模拟链接失败和其他进程抢先创建目标。[CI 配置](.github/workflows/ci.yml)
  目标为 Ubuntu 24.04（Python 3.9、3.13）、Windows Server 2025 和 Intel 版 macOS 15
  （后两者使用 Python 3.13）。实测结果以对应提交的任务记录为准，Intel 结果不能证明
  ARM64 已通过测试。同一系统的不同文件系统也可能行为不同。

## 命令行门槛

所有长选项必须写全且只能出现一次。重复值相同、等号与空格混用、
参数放在路径两侧都不可重复，开关选项也一样。缩写、重复选项、
同时传入 `--chronological` 和 `--seed 42` 均返回 2，不写出候选文件。

四个命令先按精确十进制检查 `--threshold` 是否大于 0 且不超过 1，
再确认转换为报告使用的浮点数并读回时十进制数值不变。最多 256 个
ASCII 字符，可带正负号、小数点和十进制指数，不接受空白或下划线。
`.8`、`0.800` 和 `8e-1` 等价。`1.0000000000000001` 超上限，
`0.99999999999999999` 或 `1e-400` 会丢失精度，均返回 2。

为兼容 schema 1，Jaccard 分数仍按双精度浮点数比较，临界值可能浮点相等。
验收会核对策略及两次审计中的三个阈值，数值不符返回 1，报告含重复键返回 2。
旧报告只记录当时生效的参数，无法还原曾被舍入或覆盖的输入。有疑问时，
请按原定策略重新运行。

## 时间字段

推荐 `2025-01-01T00:00:00.000000001Z` 或 `2025-01-01T05:30:00+05:30`。
整个 time 字段最多 256 个字符，秒的小数位全部参与 UTC 整数比较。
普通审计允许相同时间，严格时间修复会把同一时刻放在一起。
原始时间字符串参与输出和指纹计算，等价时刻的不同写法可能产生不同指纹。

日期和时间可用 T、t 或单个空格分隔。必须带 Z 或有符号偏移。
时间和偏移各自的小时范围为 00–23，分、秒为 00–59。仅秒支持小数。
缺失偏移、闰秒、`+00:60` 等非法值会返回 2。旧版可能漏报微秒以下
的时间倒置或接受非法偏移，建议重新审计受影响的数据并重建时间划分。
紧凑格式、周日期等兼容写法见[时间格式说明](README.md#time-values)。

## 修复已有划分

输入须同时有 group 和 split。输出到新路径，保留全部记录，仅改 split，按
ID 排序。分割与修复通过同目录临时文件和硬链接防止覆盖及写入半成品，
请使用支持硬链接的文件系统。重定向报告时也请另选新文件名。

[快速开始](#快速开始)生成的 `"$work/reviewed.jsonl"` 可以单独复查。

```sh
python3 evalsplit_guard.py audit "$work/reviewed.jsonl"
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

## 只读验收修复结果

沿用[快速开始](#快速开始)的 `$work` 目录。复核人拿到原始数据、候选数据和完整的修复 JSON 报告后，
按双方事先约定的策略执行以下命令。命令只读三个文件，在终端输出摘要。

```sh
python3 evalsplit_guard.py verify-repair examples/repairable.csv "$work/reviewed.jsonl" "$work/review.json" \
  --lock-near --chronological --json
```

- 复核时须重填非默认策略。默认种子 42、阈值 0.8，不锁近重复，不强制分隔时间。
  `--seed` 与 `--chronological` 互斥。报告里的参数和通过标记均需核对。
- 命令逐条核对 ID 和 split 以外的字段，重算两次审计、指纹、分组与近重复锁、
  时间边界、迁移清单、训练集移出数和未解决冲突，并在内存中重放相同的优化算法。
  即使另一种划分也通过审计，若与确定性计划不同，同样会被拒绝。
- 退出 0 表示材料一致且门槛通过。退出 1 时，`verified=false` 表示材料或策略
  不符，可查 `failed_checks`。若 `verified=true` 但 `passed=false`，说明材料
  如实记录了未通过的候选。输入无效、重复 ID、无解或超限返回 2。
- 摘要不显示 ID、原文或指纹。原始修复报告含全部 ID，需妥善保管。
  验收仅能核对材料之间的一致性，无法证明文件来源或模型真实训练历史。
  请从可信来源取得原始数据，单独确认训练暴露。
- 使用相同算法和 Unicode 数据库版本的 schema 1 报告。报告限 32 MiB，结构
  和数字长度另有限制，详见[英文验收说明](README.md#verify-a-repair-handoff)。
