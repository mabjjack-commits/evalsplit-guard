# Block new leakage while cleaning up a dataset

A team may have three open audit findings this week and three next week
even though the affected IDs have changed. A count budget cannot catch this.
`compare_leaks.py` reads two **datasets** and checks every cross-split rule
pair within its limits. It uses the adjacent `evalsplit_guard.py`, runs
offline on Python 3.9+ and only writes JSON to stdout. The original four
commands, formats and default zero budget are unchanged.

[中文速查](#中文速查) · [Audit and input contract](README.md) · [Synthetic files](examples/incremental/)

## Reproduce the blind spot

Run from the repository root. The first two commands both exit 0 with three
findings and identical sample IDs. The second file renamed one unsampled
member of a duplicate cluster from `z` to `zz`.

```sh
D=examples/incremental
python evalsplit_guard.py audit "$D/reviewed.csv" --max-findings 3 --json
python evalsplit_guard.py audit "$D/renamed.csv" --max-findings 3 --json
python compare_leaks.py "$D/reviewed.csv" "$D/renamed.csv" --show-ids
```

The comparison exits 1. It identifies the new exact and group links
between `b` and `zz`. The previous links to `z` are retired, with no credit
for a fix. In this example the ordinary audit counts **one** exact text
bucket and two groups. The comparison expands these to **five** rule pairs.

## Review first, then decide what CI may accept

1. Get a trusted, immutable snapshot and pin the tools and Python environment
   outside the proposed changes. Review the baseline locally, including
   the underlying data and the ID evidence. Run the next command privately.
   Its exit 1 is expected for this dirty example.

   ```sh
   python compare_leaks.py "$D/reviewed.csv" "$D/reviewed.csv" --show-ids
   ```

2. Only after independent approval, store the displayed `review_sha256`
   in protected CI configuration. Keep the approved dataset separately.
   Never generate the allowance from the submission or auto-copy the
   digest from the job being gated. The digest binds data and policy,
   but cannot authenticate a reviewer.
3. During cleanup, opt in to the narrower check with `--allow-existing`.
   This runnable example uses the synthetic snapshot, threshold 0.8 and
   Python 3.13 with Unicode 15.1.0. A different Unicode database requires
   another review. The first command exits 0, the second exits 1.

   ```sh
   PIN=60dadd235f8fe255a7272e2c653693910deceaf7f190e894d09fb40abdb9826a
   python compare_leaks.py "$D/reviewed.csv" "$D/partial.csv" --allow-existing "$PIN"
   python compare_leaks.py "$D/reviewed.csv" "$D/renamed.csv" --allow-existing "$PIN"
   ```

| Current file | Historical | Introduced | Resolved | Retired | Strict exit | Reviewed exit |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| reviewed.csv | 5 | 0 | 0 | 0 | 1 | 0 |
| partial.csv | 4 | 0 | 1 | 0 | 1 | 0 |
| renamed.csv | 3 | 2 | 0 | 2 | 1 | 1 |
| clean.csv | 0 | 0 | 5 | 0 | 0 | 0 |

No surviving pair changed its endpoint data in these four examples.
For `partial.csv`, the explicit allowance gives `gate_passed=true` while
`strict_passed=false`. **Four historical pairs remain.** Keep the strict
audit for benchmark releases. After each accepted improvement, review a
replacement baseline and pin. An old pin can allow a previously removed
pair to return unchanged. The tool compares two snapshots and has no memory
of intermediate revisions.

### CI step

The trusted job supplies a reviewed tool directory containing both scripts,
an approved dataset, a protected digest and a path to the proposed data.
Run trusted code only. Keep untrusted changes out of the interpreter and
tool search paths. Keep a separate check for missing IDs when your dataset
must retain every record.

```sh
set -eu
python -E -s -B "$TOOLS/compare_leaks.py" --threshold .8 \
  --allow-existing="${REVIEW_SHA256:?missing reviewed digest}" -- "$REVIEWED_FILE" "$CURRENT_FILE"
```

Keep the `--` separator so path names cannot act as options.
Propagate the exit code directly. Do not pipe the command into a formatter
that could mask failure. Omit `--allow-existing` entirely for the strict gate.

## Reading the evidence

A pair key is a rule and two distinct literal IDs in sorted order. Only
different splits count. A pair can trigger several rules. Exact and
normalized-only text matches are exclusive for that pair. Group links,
label and source conflicts, near matches and UTC inversions follow the
[audit rules](README.md#policy-and-evidence). The near search reuses the
audit's trigram index and threshold. All matching cluster members are
considered, including witnesses beyond the audit's sample limit.

| `pair_counts` category | Meaning |
| --- | --- |
| `historical` | Same rule and IDs, with both entire rows unchanged. |
| `changed` | Same rule and IDs, but either row changed. Even a metadata or split edit requires fresh review. |
| `introduced` | New rule or ID pair. Growing a cluster can add many links. |
| `resolved` | Both IDs remain and this specific rule no longer fires on them. Other rules may still fire. |
| `retired` | At least one ID disappeared. This includes renames and deletions. |

`new_or_changed` adds introduced and changed pairs. The baseline total
adds historical, changed, resolved and retired. The current total adds
historical, changed and introduced. `baseline` and `current` retain ordinary
audit counts and fingerprints. Their `passed` values always use zero budget.
ID totals count literal additions, removals and edits across all rows.

By default no record IDs or text are printed. Fingerprints and counts may
still be sensitive. `--show-ids` discloses **all IDs**, including clean rows.
It adds the sorted union `ids` and complete `pairs` lists whose entries
are `[rule, index_a, index_b]`, using zero-based indices into that union.
Keep this output out of public logs. Compare IDs across reports, since
indices may shift.

The review digest is SHA-256 over the same canonical UTF-8 JSON encoding
as the tool's dataset fingerprints. Its input is
`[contract, baseline, sorted_baseline_pairs]`, with the baseline summary
from the JSON result. For this digest only, pair indices refer to the sorted
**baseline** IDs. This binds the full dataset fingerprint, rule evidence,
threshold, Unicode version and comparison contract. Equivalent CSV/JSONL
formatting and row order do not affect it. The underlying record values,
including timestamp spellings, do. Protect the tool revision separately.

## Limits and exit codes

* **0** passes the selected gate. Strict is the default. A matching
  `--allow-existing` permits historical pairs only.
* **1** rejects current findings under strict mode or any new or changed
  link under the explicit allowance.
* **2** means no decision. Reject invalid inputs, repeated or abbreviated
  flags, mismatched pins, changed column sets or different nonempty split
  names. Both snapshots need at least two splits. Data errors return a
  short JSON error code. Argument syntax errors use stderr.

The usual 8 MiB, 50,000-row and near-work limits apply to **each** input.
The comparator additionally stops above 100,000 rule pairs per snapshot
with `pair_limit` and no partial approval. Group and text buckets expand
only across splits. Time checks sort UTC values and locate violations by
binary search. Near work retains the audit's independent caps. A single
large cluster can exceed the pair limit well below the row limit.
There is no timing guarantee. Never shard independently to bypass a limit.

This check cannot detect all contamination, infer semantic equivalence,
authenticate a dataset or establish what a model saw in training. If a
record was dropped, changed or reassigned, inspect its history before
trusting a score. Tests use synthetic data only.

```sh
python -m unittest discover -s tests -p test_compare.py -v
```

## 中文速查

`compare_leaks.py` 读取两份原始数据，复用相邻的 `evalsplit_guard.py`。
默认严格模式只要当前有发现就退出 1。独立审核旧数据后，才可在受保护的 CI
配置中保存 `review_sha256`，通过 `--allow-existing` 显式允许未经改动的历史记录对。
不要在待验任务中自动生成授权摘要。修复后应重新审核并更新基线，旧摘要可能
放过曾经消失、后来原样恢复的泄漏。正式评测仍应使用严格审计。

示例中 `reviewed.csv` 和 `renamed.csv` 的原审计计数及样例相同。
改名后新增两条规则记录对，另外两条因原 ID 消失而退出。即使有审核摘要，
也会拒绝。`partial.csv` 在授权模式下可通过，但还剩四条历史记录对，
`strict_passed` 仍为假。`clean.csv` 才通过本例的严格检查。

- `historical` 为完全未变的遗留项。`changed` 为同一规则和 ID 对仍然命中但
  任一行有变化。`introduced` 为新命中。后两者都需拒绝并复查。
- `resolved` 仅表示两端 ID 仍在且该条规则不再命中。`retired` 表示至少一个
  ID 消失，不能算作修复。另行检查删行和模型历史暴露。
- 默认输出只含摘要和指纹。私下复核时用 `--show-ids` 查看完整证据，
  `pairs` 中的两个数字是 `ids` 数组从零起算的下标。
- 两份数据必须有相同字段和非空分区名称，使用相同阈值和 Unicode 数据库。
  输入、授权或资源检查失败退出 2。每份数据另限 10 万条规则记录对。
  不保证速度、语义覆盖或无漏报。示例全部为虚构数据。
