# Does the classifier recognize the task or the device?

A synthetic relay sends a short report. Can a tiny classifier route it
north or south? A test report may mention a relay that the training set
already identifies. This experiment measures what changes when every relay
is held entirely on one side of the split.

[中文说明](#中文说明) · [Experiment](family_holdout.py) · [Tests](../tests/test_family_holdout.py)

## Run from the repository root

Python 3.9+ and the standard library are sufficient. The experiment launches
the adjacent project's real CLI in child processes. It does not load a model,
fetch data or accept user datasets. Temporary storage must support hard links.

```sh
python experiments/family_holdout.py
python experiments/family_holdout.py --json
python experiments/family_holdout.py --example relay-evidence
python -m unittest discover -s tests -p test_family_holdout.py -v
```

The first two commands each run the entire grid. The JSON form includes
integer counts and dataset fingerprints for every cell. The third command
keeps just the first pair (seeds 0, 0) in a **new** directory. It refuses
an existing path. Only the full grid is used for the results below.

## Measured on synthetic data

Each score pools 32 tests of 96 rows. These are repeated evaluations of
eight datasets. A positive gap means the row split scored higher. A
percentage point (pp) is the difference between two percentages.

| Device key in the text | Row accuracy | Family holdout accuracy | Mean gap | Range across 32 cells | Positive / tied / negative |
| --- | ---: | ---: | ---: | ---: | ---: |
| Shared by family | 2,985/3,072 (97.17%) | 2,296/3,072 (74.74%) | +22.43 pp | +15.63 to +26.04 | 32 / 0 / 0 |
| Unique per row, negative control | 2,293/3,072 (74.64%) | 2,296/3,072 (74.74%) | −0.10 pp | −6.25 to +6.25 | 14 / 7 / 11 |

The mean paired difference between the two gaps was **+22.53 pp**.
For the shared-key row split, 2,712 test predictions (88.28%) had a key
seen in training. Of those, 1,856 had the entire text in training.
Both counts were zero after isolation and in the unique-key control.
The control retained exactly the same family crossings before repair.
A group warning alone cannot tell you how many points a score gained.

**Changing the test set matters.** As a sensitivity check, compare only
the 66–71 test IDs that remain in both test sets in each cell. The mean
of those per-cell gaps was +21.51 pp with shared keys and 0.00 pp with
unique keys. For example, the first pair retained 66 test IDs. On those
IDs the shared-key model got 63 right before isolation and 47 after.
On the control it got 47 right under both splits. The common subset is
selected by the split and need not represent all records.

## Reproduce the design

* Data seeds 0–7 are crossed with split seeds 0–3. Keep all 32 cells,
  including reversals. The same four split plans recur across datasets.
  Domain-separated SHA-256 orderings select cues and training IDs.
* Each dataset has 64 three-report families. Each family has one route.
  There are 32 families per route. An example input has the form
  `Relay <opaque-key> heard chime`. The two sounds are chime and buzz.
  Exactly 72 of 96 reports per route carry that route's more frequent
  sound. The remaining 24 carry the other sound.
* In the shared arm, the key repeats within a family. In the control it
  is fresh per report. Keep labels, sounds, groups, record IDs and
  assignments paired. A group is still a family in the control, so
  overlapping groups remain detectable even without a repeated text key.
* **Blocked random row split.** Pair two families of the same route.
  Rank their six rows by split seed and take three for training.
  Repeat for all 32 blocks. This is a label-stratified randomization
  within blocks, with tighter constraints than a global shuffle.
* **Family holdout.** Run `audit`, then `repair --lock-near` at the default
  0.8 threshold. Run a fresh `audit` on the candidate and validate it with
  `verify-repair`. Three rows per family make the majority unique. Because
  exactly three of six rows start in training, the other family's majority
  must be the opposite. With no links between families the minimum-move plan
  assigns each family to its majority. Both splits therefore have 96 training
  and 96 test records, 48 of each route on each side. This balance comes from
  the design. The general repair algorithm makes no such promise.
* The script checks the assignments, row contents, fresh audits, balance,
  exposures and verification results. An inconsistent trial stops the run.
  Each arm and split fits new vote tables on **training text and labels only**.
  A known device gets its majority training route. Otherwise use the sound's
  majority, then the overall majority for an unseen sound. Break ties
  lexicographically. IDs, group fields and test labels never enter prediction.

### Check the handoff

After running the example, inspect `rows.jsonl`, `isolated.jsonl`,
`before.json`, `repair.json`, `after.json`, `verify.json` and
`predictions.json` under each of `relay-evidence/shared` and
`relay-evidence/unique`. Each prediction is keyed by test ID and reports
the predicted route, correctness and whether the key or text was seen.
`result.json` holds both arms. For the first shared-key example, rerun
these commands separately. Expect exits 1, 0 and 0.

```sh
D=relay-evidence/shared
python evalsplit_guard.py audit "$D/rows.jsonl" --json
python evalsplit_guard.py audit "$D/isolated.jsonl" --json
python evalsplit_guard.py verify-repair "$D/rows.jsonl" "$D/isolated.jsonl" "$D/repair.json" --lock-near --seed 0 --json
```

Across all cells, the original audit counted 50–60 crossing groups in
both arms and 34–53 exact duplicate buckets in the shared arm. Every
isolated candidate had zero findings under these rules. Bucket counts
and test-row exposures use different units. The full JSON report from
CPython 3.9.6 and 3.13.14 on Apple Silicon was byte-identical. To check
the SHA-256, capture `--json` as bytes and convert CRLF to LF if necessary.
Include the final newline.

```text
b859b02107648386a4f2d96e52fbce80b056298ac6a419fbcb3cbdfec5f56895
```

### Replay a contaminated evaluation

IDs encode the answer here because generation runs in class order.
`e000`–`e095` and `f000`–`f031` mean north. The remaining IDs and groups
mean south. Keep IDs, groups and row positions out of the predictor.
The public generator also makes its keys reproducible. The classifier
only looks up votes learned from training text and labels. It never
enumerates keys from seeds. IDs below are for matching records only.

After `--example relay-evidence`, run this from the repository root with
Python (a POSIX shell example). Deliberately reuse a model trained on the
original split and compare it with a fresh fit on the **same new test IDs**.

```sh
python - <<'PY'
import json
from pathlib import Path
from experiments.family_holdout import fit

for arm in ("shared", "unique"):
    def read(name):
        path = Path("relay-evidence") / arm / (name + ".jsonl")
        return [json.loads(s) for s in path.read_text(encoding="utf-8").splitlines()]

    old, new = read("rows"), read("isolated")
    seen = {r["id"] for r in old if r["split"] == "train"}
    models = [fit([(r["text"], r["label"]) for r in rows if r["split"] == "train"])
              for rows in (old, new)]
    for exposed in (False, True):
        test = [r for r in new if r["split"] == "test" and (r["id"] in seen) == exposed]
        correct = [sum(p(r["text"])[0] == r["label"] for r in test) for p in models]
        print(arm, "former-train" if exposed else "common", len(test), *correct)
PY
```

Columns are arm, subset, size, old model correct and rebuilt model correct.

```text
shared common 66 63 47
shared former-train 30 30 24
unique common 66 47 47
unique former-train 30 30 24
```

The 66 common rows were test records in both splits. In the shared arm,
their devices may still have appeared in the old training set. The other
30 were **actually used to fit the old model**. Even with unique keys,
it remembers all 30. Scoring that model on the new test set is invalid
for a held-out evaluation. Those reused-model scores are excluded from
the main comparison. In a real handoff, `from_train` flags possible
exposure. Only the training process can establish what was consumed.

## Interpretation and limits

Between **25 and 30 former training rows** entered the new test split
in every cell. Reusing the old predictor would expose answers directly.
Rebuild from a clean starting point or use a genuinely independent test
set. The tool checks a supplied handoff and cannot prove training history.

Row splitting estimates performance on a mixture of known and unseen
relays. Holding out families asks about unseen devices. Which matters
depends on deployment. The generator deliberately makes the repeated key
useful, and the classifier can memorize it. Other data, label structures,
algorithms and target populations may give different directions or sizes.
These paired descriptive results do not estimate an effect on real models,
an LLM benchmark or a population. The 32 cells are dependent. Zero audit
findings cannot rule out semantic duplicates or prior contamination.

## 中文说明

这是一个虚构的信号分流任务。每个设备上报三次，目标是预测北线或南线。
同一设备的目标一致，声音提示在每类中有 75% 与该类的常见声音吻合。
预测器只从训练文本和标签学习，先按设备码投票，再按声音投票。
负控制把设备码改为每行唯一，其余标签、声音、分组和划分完全配对。

在仓库根目录运行 `python experiments/family_holdout.py` 查看汇总。
加 `--json` 查看全部实测计数和指纹。加 `--example relay-evidence` 会在
新目录保存种子 (0, 0) 的两组样本、修复证据和逐行预测，已有目录会拒绝写入。

8 个生成种子与 4 个切分种子全部交叉。每个同类区块有两个三行题族，
随机选择六行中的三行训练。修复后各题族按多数归属整体分配。两种划分的
训练、测试各有 96 行，每边每类各 48 行。平衡由实验构造保证，一般修复没有此保证。

共享设备码时，按行切分平均准确率为 97.17%，题族隔离后为 74.74%，
相差 +22.43 个百分点。负控制仍有相同的跨区组告警，平均差为 −0.10 个百分点，
32 组中 11 组反向。仅在两种切分共同的测试 ID 上比较，每组差值的均值
分别为 +21.51 和 0.00 个百分点。完整结果见上表。

**注意元数据泄漏。** 生成顺序就是类别顺序，`e000`–`e095` 和
`f000`–`f031` 对应北线，其余对应南线。预测时要排除行号、ID 和组号。
设备码也可由公开种子复现。这里预测器只查训练文本中学到的投票，
不会枚举种子反推标签。ID 只用于对齐和核查。

运行上方[历史暴露复验](#replay-a-contaminated-evaluation)中的命令。
种子 (0, 0) 下，66 条记录始终在测试集，仍可能与旧训练集共享设备。
另 30 条确实参与过旧模型训练。即使设备码每行唯一，旧模型在这 30 条上
也能答对 30 条，重训后答对 24 条。旧模型在新测试集上的分数不能用作
独立评测，主表没有计入。真实项目的 `from_train` 只能提示可能的暴露，
实际训练记录还要另查。

每组有 25 至 30 条原训练记录进入新测试集，因此每次都从头拟合。
按行与题族隔离衡量的部署场景不同。实验刻意提供可记忆的线索，重复切分之间
并不独立。结果不能外推到真实模型或通用因果效应，零告警也不能证明没有泄漏。
