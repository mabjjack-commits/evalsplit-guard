"""Offline split auditing and deterministic group assignment."""
import argparse
import csv
import hashlib
import io
import json
import sys
import unicodedata
from collections import Counter, defaultdict
from datetime import datetime, timezone
from itertools import combinations
from pathlib import Path

SPLITS = ("train", "validation", "test")
FIELDS = {"id", "text", "split", "group", "label", "source", "time"}
MAX_BYTES = 8 * 1024 * 1024
MAX_ROWS = 50000
MAX_GRAMS = 1000000
MAX_HITS = 3000000


def encode(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def digest(value):
    return hashlib.sha256(encode(value).encode()).hexdigest()


def unique_object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate JSON key")
    return obj


def parse(stream, suffix):
    if suffix == ".jsonl":
        for n, line in enumerate(stream, 1):
            if line.strip():
                try:
                    yield json.loads(line, object_pairs_hook=unique_object)
                except (ValueError, RecursionError):
                    raise ValueError(f"invalid JSON or duplicate key at line {n}") from None
    elif suffix == ".csv":
        reader = csv.reader(stream, strict=True)
        header = next(reader, [])
        if len(set(header)) != len(header) or not set(header) <= FIELDS:
            raise ValueError("duplicate or unknown CSV header")
        for values in reader:
            if len(values) != len(header):
                raise ValueError(f"wrong column count at CSV line {reader.line_num}")
            yield {k: v for k, v in zip(header, values) if v}
    else:
        raise ValueError("expected .csv or .jsonl")


def instant(value):
    try:
        dt = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
        if dt.tzinfo is None:
            raise ValueError
        return dt.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        raise ValueError("expected ISO datetime with UTC offset") from None


def read(path, splitting=False):
    with path.open("rb") as src:
        data = src.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError("input exceeds 8 MiB")
    rows = {}
    required = {"id", "text", "group" if splitting else "split"}
    stream = io.StringIO(data.decode("utf-8-sig"), newline="")
    for n, row in enumerate(parse(stream, path.suffix.lower()), 1):
        if n > MAX_ROWS:
            raise ValueError("too many records")
        if not isinstance(row, dict) or not required <= row.keys() <= FIELDS:
            raise ValueError(f"missing or unknown fields at record {n}")
        for key, value in row.items():
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"invalid {key} at record {n}")
            if key != "text" and (value.strip() != value or len(value) > 256):
                raise ValueError(f"outer whitespace or long {key} at record {n}")
            if len(value) > 8192:
                raise ValueError(f"text too long at record {n}")
            value.encode()
        if splitting and "split" in row:
            raise ValueError("remove existing split before assignment")
        if not splitting and row["split"] not in SPLITS:
            raise ValueError(f"invalid split at record {n}")
        if row["id"] in rows:
            raise ValueError(f"duplicate id at record {n}")
        if "time" in row:
            instant(row["time"])
        rows[row["id"]] = row
    if not rows:
        raise ValueError("empty dataset")
    for key in ("group", "label", "source", "time"):
        if len({key in row for row in rows.values()}) > 1:
            raise ValueError(f"incomplete {key} column")
    return [rows[k] for k in sorted(rows)]


def assign(rows, seed):
    groups = sorted({r["group"] for r in rows}, key=lambda g: digest([seed, g]))
    if len(groups) < 3:
        raise ValueError("need at least three groups")
    holdout = max(1, (len(groups) + 5) // 10)
    mapping = {g: "test" if i < holdout else "validation" if i < 2 * holdout
               else "train" for i, g in enumerate(groups)}
    return [dict(row, split=mapping[row["group"]]) for row in rows]


def normalize(text):
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


def near(buckets, threshold, flag):
    # Each distinct trigram contributes exactly one posting per normalized text.
    index = defaultdict(list)
    sizes = {}
    hits = total = 0
    for text, parts in buckets.items():
        if len(text) < 8:
            continue
        grams = {text[i:i+3] for i in range(len(text) - 2)}
        total += len(grams)
        if total > MAX_GRAMS:
            raise ValueError("trigram budget exceeded")
        overlap = Counter()
        for gram in grams:
            posting = index[gram]
            hits += len(posting)
            if hits > MAX_HITS:
                raise ValueError("posting budget exceeded")
            overlap.update(posting)
            posting.append(text)
        sizes[text] = len(grams)
        for other, common in sorted(overlap.items()):
            score = common / (sizes[text] + sizes[other] - common)
            if score >= threshold:
                for a, left in parts.items():
                    for b, right in buckets[other].items():
                        if a != b:
                            flag("near", left[0], right[0], round(score, 6))
    return {"grams": total, "posting_hits": hits}


def audit(rows, threshold=0.8, budget=0):
    counts = Counter()
    samples = defaultdict(list)
    parts = defaultdict(list)
    indexes = {name: defaultdict(lambda: defaultdict(list))
               for name in ("exact", "normalized", "group")}
    for row in rows:
        split = row["split"]
        parts[split].append(row)
        indexes["exact"][row["text"]][split].append(row)
        indexes["normalized"][normalize(row["text"])][split].append(row)
        if "group" in row:
            indexes["group"][row["group"]][split].append(row)
    if len(parts) < 2:
        raise ValueError("audit needs at least two splits")

    def flag(kind, left, right, score=None):
        counts[kind] += 1
        if len(samples[kind]) < 5:
            item = {"ids": [left["id"], right["id"]],
                    "splits": [left["split"], right["split"]]}
            if score is not None:
                item["jaccard"] = score
            samples[kind].append(item)

    for kind, buckets in indexes.items():
        for by_split in buckets.values():
            for left, right in combinations(by_split.values(), 2):
                if kind != "normalized":
                    flag(kind, left[0], right[0])
                    continue
                for key, check in (("text", kind), ("label", "label_conflict"),
                                   ("source", "source_conflict")):
                    if key not in left[0]:
                        continue
                    # A differing pair must differ from at least one anchor.
                    for side, anchor in ((left, right[0]), (right, left[0])):
                        witness = next((r for r in side if r[key] != anchor[key]), None)
                        if witness:
                            flag(check, witness, anchor)
                            break
    if "time" in rows[0]:
        for a, b in combinations(SPLITS, 2):
            if a in parts and b in parts:
                latest = max(parts[a], key=lambda r: instant(r["time"]))
                earliest = min(parts[b], key=lambda r: instant(r["time"]))
                if instant(latest["time"]) > instant(earliest["time"]):
                    flag("time_inversion", latest, earliest)
    work = near(indexes["normalized"], threshold, flag)
    total = sum(counts.values())
    return {"schema": 1, "sha256": digest(rows), "rows": len(rows),
            "splits": {k: len(v) for k, v in parts.items()},
            "columns": sorted(rows[0]), "threshold": threshold, "work": work,
            "counts": dict(counts), "samples": dict(samples), "findings": total,
            "max_findings": budget, "passed": total <= budget,
            "unicode": unicodedata.unidata_version}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    check = commands.add_parser("audit", help="check existing partitions")
    split = commands.add_parser("split", help="assign groups and audit the result")
    for command in (check, split):
        command.add_argument("input", type=Path)
        command.add_argument("--threshold", type=float, default=0.8)
        command.add_argument("--max-findings", type=int, default=0)
        command.add_argument("--json", action="store_true", help="machine-readable report")
    split.add_argument("output", type=Path, help="new .jsonl file")
    split.add_argument("--seed", type=int, default=42)
    args = parser.parse_args(argv)
    splitting = args.command == "split"
    if not 0 < args.threshold <= 1 or args.max_findings < 0:
        parser.error("threshold in (0,1] and nonnegative budget required")
    try:
        rows = read(args.input, splitting)
        if splitting:
            if args.output.suffix.lower() != ".jsonl":
                raise ValueError("output must be .jsonl")
            rows = assign(rows, args.seed)
        report = audit(rows, args.threshold, args.max_findings)
        if splitting:
            report["seed"] = args.seed
            if sum(len(encode(r).encode()) + 1 for r in rows) > MAX_BYTES:
                raise ValueError("assigned JSONL exceeds 8 MiB")
            with args.output.open("x", encoding="utf-8", newline="\n") as dst:
                for row in rows:
                    dst.write(encode(row) + "\n")
    except UnicodeError:
        parser.error("invalid Unicode input")
    except (OSError, ValueError, csv.Error) as error:
        parser.error(str(error))
    if args.json:
        print(json.dumps(report, sort_keys=True, indent=2))
    else:
        print("PASS" if report["passed"] else "FAIL", report["findings"], "findings")
        print("Rows by split", report["splits"])
        print("SHA256", report["sha256"])
        for kind, count in sorted(report["counts"].items()):
            print(kind, count, json.dumps(report["samples"][kind]))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
