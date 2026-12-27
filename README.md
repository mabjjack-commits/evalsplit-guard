# EvalSplit Guard

[![CI](https://github.com/mabjjack-commits/evalsplit-guard/actions/workflows/ci.yml/badge.svg)](https://github.com/mabjjack-commits/evalsplit-guard/actions/workflows/ci.yml) · [中文说明](README.zh-CN.md) · [MIT](LICENSE)

Check agent trajectories and LLM evaluation datasets before trusting a score.
A test prompt might be unique but share a session with training data.
A one-character change might also reverse an instruction. This offline CLI shows
which records deserve review and gives CI a reproducible pass/fail decision.

## Try it

Python 3.9+ and the standard library are enough. No installation, account or network access at runtime. For your own data, you only need `evalsplit_guard.py`. Retain the copyright and permission notice from [LICENSE](LICENSE) when redistributing the script. The synthetic examples and tests need the full checkout. Use a macOS or Linux shell below, or see the [Windows example](#portable-files-and-cli-checks).

```sh
git clone https://github.com/mabjjack-commits/evalsplit-guard.git
cd evalsplit-guard
```

**Find the leak.** Run this separately in an interactive shell. Expect exit **1**.

```sh
python3 evalsplit_guard.py audit examples/repairable.csv
```

The first line is `FAIL 8 findings`. For example, `c` and `d` have different instructions, but session `port-8` straddles validation and training. Findings count evidence across rules. A row can contribute more than once.

## Repair an existing split

**Propose a split and verify the handoff.** Use the same shell and a filesystem with hard links. A fresh temporary directory keeps the original and previous reports intact. Both commands must use the same policy.

```sh
work=$(mktemp -d) &&
python3 evalsplit_guard.py repair examples/repairable.csv "$work/reviewed.jsonl" \
  --lock-near --chronological --json > "$work/review.json" &&
python3 evalsplit_guard.py verify-repair examples/repairable.csv \
  "$work/reviewed.jsonl" "$work/review.json" --lock-near --chronological
```

Expect exit **0**, `Evidence MATCH`, `Findings before and after 8 0` and `Verification gate PASS`. Five rows moved, including two from training. See [read-only verification](#verify-a-repair-handoff) for JSON output.

Use `repair` when you have both group IDs and existing assignments. The new JSONL preserves every record and changes only its split value, sorting by ID. Review moves before rebuilding any model or benchmark.

The synthetic rover data includes three spellings/copies of one instruction,
a shared session, a near pair and overlapping session times. Try each policy
with a **fresh output path**. The default seed is 42.

| Options | Findings before → after | Rows moved | Sizes train / validation / test | Exit |
| --- | --- | ---: | --- | ---: |
| defaults | 8 → 4 | 2 | 7 / 1 / 2 | 1 |
| `--lock-near` | 8 → 2 | 3 | 8 / 1 / 1 | 1 |
| `--lock-near --chronological` | 8 → 0 | 5 | 6 / 1 / 3 | 0 |

**Historical exposure matters.** In the last row, h and j move from train to
test. A model already trained on them cannot be fairly scored on this new test
set. Retrain from a clean starting point or obtain new held-out examples.
Inspect changes to class balance, group sizes and task difficulty separately.

### Read the decision

* Check the process exit code and the **top-level** `passed`. Repair runs
  the regular audit twice, recording `before` and `after` with the same threshold.
  It also checks every normalized bucket for label and source disagreements
  across **all** records. `unresolved` retains a witness per bucket and field,
  even if moving both rows together made the cross-split warning disappear.
  Repair exits 1 on any remaining audit finding or unresolved conflict. It
  accepts no budget override. It never relabels, deduplicates or drops rows.
* `assignment` contains **all IDs** with `from`, `to`, zero-based `component`
  and `block`. Save it privately. Use the original audit fingerprint to verify
  the input, join the new splits by ID and compare the resulting audit hash
  with `after.sha256`. Keep the full policy, code revision and Python version.
  `transitions` counts rows by old then new split. `from_train` counts rows
  leaving training. `links` gives a spanning forest of reasons for joining
  records, with at most one fewer edge than rows. Redundant edges are omitted.
* In the example, a–b match exactly, a–c normalize together, c–d share a
  group and d–e are near. The links keep a through e together. Record f has
  a different component but shares their time block. Its timestamp falls
  inside the component's UTC range.

### Constraints and reproducibility

1. Connect records by shared group or normalized text, including exact
   copies. With `--lock-near`, also connect qualifying normalized texts even
   within a split. Locks are transitive. Endpoints of a chain may be very
   different. Audit still checks near pairs when locking is off.
2. By default each connected component is one block. With `--chronological`,
   merge overlapping **or touching** closed UTC intervals transitively. Assign
   consecutive blocks in train → validation → test order, requiring strictly
   earlier times at each boundary. Supply time everywhere. Ordinary audit
   allows ties. Repair always keeps exactly the original nonempty split names.
   If too few blocks remain, it exits 2 without a candidate. Try
   `python3 evalsplit_guard.py repair examples/leaky.csv impossible.jsonl --lock-near`
   to see all five rows collapse to a single component.
3. Minimize rows moved under the chosen locks, then rows leaving train.
   In seeded mode, remaining ties minimize the sum of SHA-256 integers of
   compact JSON arrays [seed, smallest ID in block, destination]. In time
   mode, remaining ties minimize the sum of absolute deviations from original
   cumulative split sizes at the cuts. Seed and time mode are mutually exclusive.
   No ratio, class balance or conflict resolution is guaranteed. A seed
   affects only otherwise tied plans.
4. Dynamic programming keeps the best partial cost for each set of used splits.
   All legal continuations depend only on that set and the current block index.
   Time mode permits only prefixes. With at most three splits there are at most
   eight states per block. The optimization stores backpointers linear in block
   count. Each audit separately enforces the near-search budgets below. Highly
   repetitive prompts can exhaust them well before the row limit.

## Verify a repair handoff

A reviewer needs the original, the proposed dataset and the **full**
`repair --json` report. Reuse `$work` from the [repair example](#repair-an-existing-split) in the same shell.
Agree on the policy independently and supply it again. The verifier reads
the three files and prints a verdict. It creates no candidate or report files.

```sh
python3 evalsplit_guard.py verify-repair examples/repairable.csv "$work/reviewed.jsonl" "$work/review.json" \
  --lock-near --chronological --json
```

Expect `verified: true`, `passed: true`, 8 findings before and 0 after.
Five rows moved, two from training. Omit `--lock-near` here to see a policy
mismatch. Defaults are seed 42, threshold 0.8, no near locks and no strict
time cuts. Use the original threshold in (0, 1] and repeat either the seed
or `--chronological`. The report cannot change these parameters or grant
a findings allowance.

| Exit | Meaning | Action |
| --- | --- | --- |
| 0 | Evidence matches and the recomputed gate passes. | Review historical exposure and distribution changes. |
| 1 | `verified: false` means mismatched evidence, policy or plan. | Inspect the names in `failed_checks`. |
| 1 | `verified: true` with `passed: false` means a faithfully reported failure. | Resolve remaining audit findings or label/source conflicts. |
| 2 | Verification could not finish. | Check input format, duplicate IDs, report schema, feasibility and resource limits. |

Only exit 0 passes CI. Human and JSON verification summaries omit IDs, field
values, paths and fingerprints. Counts that cannot be computed are null.
Keep the original repair report private, as it contains the complete ID list.

The verifier compares the two ID sets and every parsed field except split.
It independently counts transitions and checks each assignment, reruns
both audits including hashes, witnesses and gate decisions, reconstructs
the locks and checks strict UTC ordering when requested. It replays the
same deterministic optimizer in memory. A different clean split, even an
equally good alternative, fails replay. This shares the audit and planner
implementation with repair. A successful result establishes consistency
with those algorithms. It cannot authenticate the files, rule out coordinated
replacement of all three, or tell which data a model actually saw. Obtain the
original from a trusted source. `from_train` counts rows leaving the supplied
training partition only.

Use schema 1 reports from the same algorithm and Python Unicode database
(including reports from revision `aac2d86`). Dataset row order and JSON
object key order may change. Report array order, field types and evidence
must be preserved. Unexpected report keys fail verification. Both datasets
retain the usual limits. Reports must be UTF-8 JSON up to 32 MiB, with no
duplicate keys, at most 12 nesting levels, 300,000 arrays/objects, 1,000,000
structural commas and 256 characters per numeric token, including the
expected seed. A large valid repair report can exceed these verification
limits. In that case verification stops with exit 2.

## Start without assignments

```sh
out=$(mktemp -d) &&
python3 evalsplit_guard.py split examples/tasks.jsonl "$out/candidate.jsonl" --seed 42 &&
python3 evalsplit_guard.py audit "$out/candidate.jsonl"
```

Both commands should exit 0. For a separate negative control, run `python3 evalsplit_guard.py audit examples/leaky.csv`. Expect exit 1 and 12 findings across five rows. Records a and b repeat a prompt with incompatible labels. Records d and e differ by a gate letter (Jaccard 0.962963). Review these pairs before deleting anything.

## Input contract

One UTF-8 .jsonl object per nonblank line or a UTF-8 .csv with a header.
All values are nonblank strings. Omit unused columns everywhere. Empty CSV cells
count as absent. Unknown fields, duplicate keys and partial columns are errors.
Project your dataset onto these fields first and join assignments back by id.

| Field | Meaning |
| --- | --- |
| id | Unique record identifier. Use opaque IDs for public logs. |
| text | Prompt or serialized input to compare, up to 8192 characters. |
| split | Required for audit and repair. Use train, validation or test with at least two represented. Omit for split. |
| group | Session, trajectory or other indivisible unit. Required for split and repair, optional for audit. |
| label | Optional expected answer or class. |
| source | Optional provenance identifier. |
| time | Optional timestamp with an explicit UTC offset. See [Time values](#time-values). |

Except for text, fields have a 256-character limit and cannot have outer
whitespace. IDs, groups, labels and sources are compared literally.

### Time values

Prefer `2025-01-01T00:00:00.000000001Z` or `2025-01-01T05:30:00+05:30`.
Every supplied fractional digit counts, up to the 256-character limit for the
whole field. The CLI compares exact integer UTC values and keeps the original
strings for output and fingerprinting. Two representations of one instant
can have different fingerprints. Ordinary audit permits equal times. Strict
chronological repair keeps tied instants together.

* Use a calendar date `YYYY-MM-DD` or ISO week date `YYYY-Www-D` (Monday
  if D is omitted). Compact forms without hyphens also work. Separate the
  date and clock with T, t or a single space.
* Use ASCII digits. The clock accepts `HH`, `HH:MM` or `HH:MM:SS`, also
  without colons. Omitted fields are zero. Only seconds may have a fraction,
  introduced by a dot or comma followed by one or more digits.
* Append uppercase Z or a signed offset. The offset uses the same clock
  syntax, including optional seconds for compatibility with Python exports.
  Signed zero counts as UTC. Each clock and offset independently requires
  hours 00–23, minutes 00–59 and seconds 00–59. Both local and UTC dates
  must fall in years 0001–9999.
* Invalid input such as `+00:60`, leap seconds, missing offsets or mixed
  separators within a clock fails with exit 2. Older versions could normalize
  bad offsets or collapse sub-microsecond differences. Re-audit affected
  datasets and regenerate any chronological candidates.

## CLI policy values

Spell each long option in full and use it **once**. Repetition fails with
exit 2 even for identical values, switches such as `--json`, mixed spellings
like `--threshold .8 --threshold=1`, or flags on either side of a path.
Abbreviations such as `--th` are disabled. Choose either `--chronological`
or an explicit `--seed`, including the default seed 42. Policy errors occur
before any candidate is written.

All four commands parse the threshold as an exact ASCII decimal in (0, 1]
before converting to a float. A sign, decimal point and base-10 exponent
are allowed. The limit is 256 characters. Omit whitespace and digit separators.
The decimal value must survive conversion to the schema 1 JSON number and
back to decimal. This means `Decimal(str(float(x))) == Decimal(x)` for the
accepted token x. Trailing zeros have no effect.

| Input | Result |
| --- | --- |
| `.8`, `0.800`, `8e-1` | Same threshold, written as 0.8 |
| `1.0000000000000001` | Exit 2, above the upper bound |
| `0.99999999999999999`, `1e-400` | Exit 2, precision would be lost |

Schema 1 keeps its binary64 Jaccard comparison, including floating-point
ties, for reproducibility. Decimal input validation does not make the
similarity calculation exact rational arithmetic. Verification checks the
threshold in policy and both audit sections against the expected value.
An inconsistent numeric claim fails verification (exit 1). Duplicate JSON
keys, including nested policy fields, invalidate the report (exit 2).
Earlier reports record only the effective value. They cannot reveal whether
an old command rounded an input or overrode an option. Re-run questionable
jobs with the original intended policy.

## Policy and evidence

Audit, split and repair report to stdout. Use `--json` for counts, up to five witness
pairs per rule, split sizes, available columns, thresholds, work counters,
Unicode version and SHA-256. Reports include IDs but omit text, labels, group
values, timestamps and sources. Keep data, IDs and fingerprints private as appropriate.

* **0** means the gate passed. Audit and split accept `--max-findings` (default 0).
* **1** means the gate failed. Split and repair still write candidates for review.
* **2** means invalid arguments, input, infeasibility, I/O or resource limits. Treat this as a failed check.
  Use a new .jsonl path for split and repair on a filesystem supporting hard links.
  The CLI links a completed temporary file into place to avoid partial outputs
  or overwrites. Redirect stdout only to a separate, unused report path.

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

## Portable files and CLI checks

The examples above use a POSIX shell. On Windows, use `py -3` or `python`
and put each command on one line. Try this in **cmd.exe** in a fresh checkout
with unused output names. Check `echo %ERRORLEVEL%` immediately after each
command. Both commands should return 0.

```bat
py -3 evalsplit_guard.py repair examples\repairable.csv "new split.jsonl" --lock-near --chronological --json > "new report.json"
py -3 evalsplit_guard.py verify-repair examples\repairable.csv "new split.jsonl" "new report.json" --lock-near --chronological
```

* Shell redirection can truncate an existing file before Python starts.
  Use a separate, unused path for the report. Windows PowerShell 5.1 can
  rewrite redirected output as UTF-16. Use cmd.exe or capture stdout as
  bytes for a UTF-8 handoff.
* Inputs and reports accept UTF-8 with or without a BOM and LF or CRLF
  record separators. Line breaks **inside** quoted CSV values are data.
  Changing them can change the fingerprint. Candidate files always use
  UTF-8 without BOM and LF. Timestamps use their explicit UTC offsets,
  independent of the host time zone.
* Use a trusted, writable output directory on a filesystem with hard links.
  Both `split` and `repair` close the temporary file before linking it at
  the new name. An existing name or a refused link gives exit 2. There is
  no copy or overwrite fallback. This protects publication of the candidate
  only. It does not ensure crash durability or protect a redirected report.

Run `python3 tests/cli_smoke.py -v` and `python3 -m unittest discover -s tests -v`.
The smoke tests launch all four commands from a temporary directory with
spaces and Unicode in its path. They require working hard links there.
The regression suite also simulates link refusal and a competing writer.
[CI](.github/workflows/ci.yml) targets Ubuntu 24.04 (Python 3.9 and 3.13),
Windows Server 2025 and macOS 15 on Intel (3.13). Check the run for the
exact commit and runner. Intel results cannot establish arm64 coverage.
Filesystem support can vary even within one OS.

## Verify the planner

Run `python3 -m unittest discover -s tests -v`. The suite checks the CLI
against the ordinary audit, reverses input order, varies Python hash seeds
and exercises the 50,000-row boundary with synthetic tokens. A second dataset
contains 6,000 copies of a single prompt among 9,000 rows. A smaller test
deliberately exhausts the posting budget. For 80 generated datasets with four
lock/time policies each, the tests enumerate all row assignments to check
feasibility and the two primary optimization objectives independently.

## Reproduction and limits

Split sorts groups by SHA-256 of the compact JSON array [integer seed, group].
The first rounded tenth (minimum one, halves up) goes to test, the next to
validation and the rest to train. Supply at least three groups. This targets
group counts, with no class balance, row balance or chronological guarantee.
Changing the group set can move existing groups. Save the assignment.

The fingerprint hashes all projected records including splits, sorted by id,
as one compact UTF-8 JSON array with sorted keys and literal Unicode.
Line order and input formatting do not matter. Record the tool revision and
Python version alongside the report, as Unicode tables may vary.

This checks only the supplied records. Short edits, paraphrases,
missing group links and semantic overlap can escape detection. Boilerplate and
legitimate source changes can raise flags. Passing cannot establish absence
of training contamination or validate an evaluation design.
