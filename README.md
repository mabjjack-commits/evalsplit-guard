# EvalSplit Guard

[![CI](https://github.com/mabjjack-commits/evalsplit-guard/actions/workflows/ci.yml/badge.svg)](https://github.com/mabjjack-commits/evalsplit-guard/actions/workflows/ci.yml) · [中文说明](README.zh-CN.md) · MIT

Check agent trajectories and LLM evaluation datasets before trusting a score.
A test prompt might be unique but share a session with training data.
A one-character change might also reverse an instruction. This offline CLI shows
which records deserve review and gives CI a reproducible pass/fail decision.

## Try it

Python 3.9+ with the standard library. Clone or copy the single Python file.
No installation, model, network calls or telemetry at runtime.

```sh
git clone https://github.com/mabjjack-commits/evalsplit-guard.git
cd evalsplit-guard
python3 -m unittest discover -s tests -v
python3 evalsplit_guard.py audit examples/clean.jsonl
python3 evalsplit_guard.py split examples/tasks.jsonl candidate.jsonl --seed 42 --json
python3 evalsplit_guard.py audit candidate.jsonl --json > report.json
```

Now try an intentional failure on synthetic data.

```sh
python3 evalsplit_guard.py audit examples/leaky.csv
```

Expect **exit 1 and 12 findings** across five rows. Records a and b repeat
a prompt with incompatible labels. Records a and e share a session despite
different tasks. Records d and e differ by the gate letter (Jaccard 0.962963).
Review the pair before deleting anything. Fix the upstream grouping or labels,
then re-run the audit. All example data is invented.

## Input contract

One UTF-8 .jsonl object per nonblank line or a UTF-8 .csv with a header.
All values are nonblank strings. Omit unused columns everywhere. Empty CSV cells
count as absent. Unknown fields, duplicate keys and partial columns are errors.
Project your dataset onto these fields first and join assignments back by id.

| Field | Meaning |
| --- | --- |
| id | Unique record identifier. Use opaque IDs for public logs. |
| text | Prompt or serialized input to compare, up to 8192 characters. |
| split | Required for audit. Use train, validation or test with at least two represented. Omit for split. |
| group | Session, trajectory or other indivisible unit. Required for split, optional for audit. |
| label | Optional expected answer or class. |
| source | Optional provenance identifier. |
| time | Optional ISO datetime with offset, e.g. 2025-01-01T12:00:00Z. Use seconds and Z or ±HH:MM for portability. |

Except for text, fields have a 256-character limit and cannot have outer
whitespace. IDs, groups, labels and sources are compared literally.

## Policy and evidence

Both commands report to stdout. Use `--json` for counts, up to five witness
pairs per rule, split sizes, available columns, thresholds, work counters,
Unicode version and SHA-256. Reports include IDs but omit text, labels, group
values, timestamps and sources. Keep data, IDs and fingerprints private as appropriate.

* **0** means findings are within `--max-findings` (default 0).
* **1** means the budget was exceeded. Split still writes the candidate for review.
* **2** means invalid arguments, input, I/O or resource limits. Treat this as a failed check.
  Only use the output after exit 0. Split requires a new .jsonl path.

Counts measure cross-split evidence, not affected rows. Each raw text and group
counts once per unordered split pair. Within each NFKC → casefold → whitespace
collapse bucket and split pair, distinct raw spellings trigger normalized.
Disagreement on label or source triggers a separate conflict per field, even
for exact copies. A bucket may trigger multiple rules. For each earlier/later
split pair in train → validation → test order, latest earlier time exceeding
earliest later time in UTC counts once. Ties pass. Missing optional columns
disable their respective checks.

For distinct normalized texts of at least eight characters each, near compares
sets of overlapping character trigrams. Jaccard is intersection size divided
by union size. Each cross-split placement of a text pair meeting
`--threshold` (default 0.8, range (0, 1]) counts once. The decision uses the
unrounded score. An inverted index counts shared grams without building a dense
pair matrix. Inputs stop at 8 MiB and 50,000 rows. Near indexing stops above
1,000,000 distinct (text, gram) entries or 3,000,000 posting visits. Common
templates can exhaust this budget. Sharding independently can hide leakage.

## Reproduction and limits

Split sorts groups by SHA-256 of the compact JSON array [integer seed, group].
The first rounded tenth (minimum one, halves up) goes to test, the next to
validation and the rest to train. Supply at least three groups. This targets
group counts, with no class balance, row balance or chronological guarantee.
Changing the group set can move existing groups. Save the assignment.

The fingerprint hashes all projected records including splits, sorted by id,
as one compact UTF-8 JSON array with sorted keys and literal Unicode.
Line order and input formatting do not matter. Record the tool revision and
Python version alongside the report, as Unicode tables and date parsing may vary.

This checks only supplied records across partitions. Short edits, paraphrases,
missing group links and semantic overlap can escape detection. Boilerplate and
legitimate source changes can raise flags. Passing cannot establish absence
of training contamination or validate an evaluation design.
