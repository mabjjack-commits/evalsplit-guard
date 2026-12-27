"""Compare two datasets under the same audit policy. Strict by default."""
import argparse
from bisect import bisect_left
from collections import Counter, defaultdict
import csv
from itertools import combinations, product
import json
from pathlib import Path
import sys

import evalsplit_guard as guard


PAIR_LIMIT = 100_000  # Per snapshot, counting each rule separately.
CONTRACT = "evalsplit-guard/pairs-v1"


class Incomplete(ValueError):
    """Only fixed error codes may be shown in CI logs."""


def buckets(rows, field):
    result = {}
    for row in rows:
        value = row[field]
        if field == "text":
            value = guard.normalize(value)
        result.setdefault(value, {}).setdefault(row["split"], []).append(row)
    return result


def cross(parts):
    for left, right in combinations(parts.values(), 2):
        yield from product(left, right)


def inversions(rows):
    # Visit only the prefix that violates the UTC cutoff. Ties pass audit.
    by_split = defaultdict(list)
    for row in rows:
        by_split[row["split"]].append((guard.instant(row["time"]), row))
    for earlier, later in combinations(guard.SPLITS, 2):
        ordered = sorted(by_split[later], key=lambda item: item[0])
        times = [time for time, _ in ordered]
        for time, row in by_split[earlier]:
            for i in range(bisect_left(times, time)):
                yield row, ordered[i][1]


def scan(rows, threshold):
    """Expand rule evidence, never the five example witnesses in an audit."""
    pairs = set()

    def add(kind, a, b):
        left, right = sorted((a["id"], b["id"]))
        pairs.add((kind, left, right))
        if len(pairs) > PAIR_LIMIT:
            raise Incomplete("pair_limit")

    if "group" in rows[0]:
        for parts in buckets(rows, "group").values():
            for a, b in cross(parts):
                add("group", a, b)
    if "time" in rows[0]:
        for a, b in inversions(rows):
            add("time_inversion", a, b)

    normalized = buckets(rows, "text")
    membership = {}
    for parts in normalized.values():
        # The shared near search calls back once per matching text pair.
        # Map its representatives back to *all* members on every split.
        for side in parts.values():
            for member in side:
                membership[member["id"]] = parts
        for a, b in cross(parts):
            add("exact" if a["text"] == b["text"] else "normalized", a, b)
            for field in ("label", "source"):
                if a.get(field) != b.get(field):
                    add(field + "_conflict", a, b)

    def expand_near(kind, a, b, score):
        for left, side in membership[a["id"]].items():
            for right, other in membership[b["id"]].items():
                if left != right:
                    for x, y in product(side, other):
                        add(kind, x, y)

    report = guard.audit(rows, threshold, on_near=expand_near)
    counts = Counter(kind for kind, _, _ in pairs)
    if counts.keys() != report["counts"].keys() or any(
            counts[k] < n for k, n in report["counts"].items()):
        raise Incomplete("audit_mismatch")
    summary = {k: report[k] for k in ("sha256", "rows", "findings", "counts", "passed",
                                     "columns", "splits", "unicode", "threshold")}
    return summary, pairs


def indexed(pairs, index):
    # Bound repeated long IDs by using zero-based indices into sorted IDs.
    return [(kind, index[a], index[b]) for kind, a, b in sorted(pairs)]


def compare(baseline, current, threshold, approval=None, show_ids=False):
    """Inputs are validated, ID-sorted rows from guard.read."""
    before, old = scan(baseline, threshold)
    prior = {row["id"]: row for row in baseline}
    rank = {key: i for i, key in enumerate(sorted(prior))}
    pin = guard.digest([CONTRACT, before, indexed(old, rank)])
    if approval is not None and approval != pin:
        raise Incomplete("review_mismatch")

    after, latest = scan(current, threshold)
    if before["columns"] != after["columns"] or before["splits"].keys() != after["splits"].keys():
        raise Incomplete("coverage_changed")
    now = {row["id"]: row for row in current}
    modified = {key for key in prior.keys() & now.keys() if prior[key] != now[key]}
    common = old & latest
    changed = {pair for pair in common if pair[1] in modified or pair[2] in modified}
    gone = old - latest
    retired = {pair for pair in gone if pair[1] not in now or pair[2] not in now}
    sets = {
        "historical": common - changed,
        "changed": changed,
        "introduced": latest - old,
        "resolved": gone - retired,
        "retired": retired,
    }
    new = len(sets["introduced"]) + len(changed)
    strict = after["passed"]
    report = {
        "schema": 1, "operation": "compare-leaks", "contract": CONTRACT,
        "baseline": before, "current": after, "review_sha256": pin,
        "ids_added": len(now.keys() - prior.keys()), "ids_removed": len(prior.keys() - now.keys()),
        "ids_modified": len(modified),
        "pair_counts": {name: dict(Counter(k for k, _, _ in items)) for name, items in sets.items()},
        "baseline_pairs": len(old), "current_pairs": len(latest), "new_or_changed": new,
        "strict_passed": strict, "gate": "strict" if approval is None else "no-new",
        "gate_passed": strict if approval is None else new == 0,
    }
    if show_ids:
        ids = sorted(prior.keys() | now.keys())
        report["ids"] = ids
        rank = {key: i for i, key in enumerate(ids)}
        report["pairs"] = {name: indexed(items, rank) for name, items in sets.items()}
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("baseline", type=Path, help="independently reviewed CSV or JSONL")
    parser.add_argument("current", type=Path, help="proposed CSV or JSONL")
    parser.add_argument("--threshold", action="append", help="same near threshold for both (default 0.8)")
    parser.add_argument("--allow-existing", action="append", metavar="REVIEW_SHA256",
                        help="allow unchanged historical pairs only with a trusted review digest")
    parser.add_argument("--show-ids", action="count", help="include all IDs and indexed rule pairs")
    args = parser.parse_args(argv)
    if max(len(args.threshold or []), len(args.allow_existing or []), args.show_ids or 0) > 1:
        parser.error("specify each option at most once")
    stage = "threshold"
    try:
        threshold = guard.parse_threshold((args.threshold or ["0.8"])[0])
        stage = "baseline"
        baseline = guard.read(args.baseline)
        stage = "current"
        current = guard.read(args.current)
        stage = "audit"
        result = compare(baseline, current, threshold, (args.allow_existing or [None])[0],
                         args.show_ids)
        code = 0 if result["gate_passed"] else 1
    except (ValueError, csv.Error, OSError, RecursionError) as exc:
        if isinstance(exc, Incomplete):
            stage = str(exc)
        elif isinstance(exc, guard.NearLimit):
            stage = "near_budget"
        result = {"schema": 1, "operation": "compare-leaks", "error": stage, "gate_passed": False}
        code = 2
    json.dump(result, sys.stdout, sort_keys=True, separators=(",", ":"))
    print()
    return code


if __name__ == "__main__":
    sys.exit(main())
