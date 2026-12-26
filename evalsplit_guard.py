"""Audit splits, assign new groups or propose a leakage repair offline."""
import argparse
import csv
import hashlib
import io
import json
import os
import re
import sys
import tempfile
import unicodedata
from collections import Counter, defaultdict
from datetime import date
from itertools import combinations
from pathlib import Path

SPLITS = ("train", "validation", "test")
FIELDS = {"id", "text", "split", "group", "label", "source", "time"}
MAX_BYTES = 8 * 1024 * 1024
MAX_ROWS = 50000
MAX_FIELD = 256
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


# Parse the same grammar on every supported Python. fromisoformat may discard
# digits beyond microseconds and carry malformed offset minutes into hours.
_TIMESTAMP = re.compile(r"([0-9W-]+)[Tt ]([0-9:.,]+)(Z|[+-][0-9:.,]+)")
_CALENDAR = re.compile(r"([0-9]{4})(-?)([0-9]{2})\2([0-9]{2})")
_WEEK = re.compile(r"([0-9]{4})(-?)W([0-9]{2})(?:\2([0-9]))?")
_CLOCK = re.compile(r"([0-9]{2})(?:(:?)([0-9]{2})(?:\2([0-9]{2})(?:[.,]([0-9]+))?)?)?")
# A fraction cannot exceed the metadata field limit. A fixed denominator
# keeps subsecond offsets and arbitrary accepted precision exact with integers.
_TICKS = 10 ** MAX_FIELD
_DAY = 86400 * _TICKS


def _clock_ticks(value):
    match = _CLOCK.fullmatch(value)
    if not match:
        raise ValueError
    hour, _, minute, second, fraction = match.groups()
    h, m, s = int(hour), int(minute or 0), int(second or 0)
    if h > 23 or m > 59 or s > 59:
        raise ValueError
    ticks = (3600 * h + 60 * m + s) * _TICKS
    if fraction:
        ticks += int(fraction) * 10 ** (MAX_FIELD - len(fraction))
    return ticks


def instant(value):
    """Comparable UTC ticks since 0001-01-01, preserving all input digits."""
    try:
        if len(value) > MAX_FIELD:
            raise ValueError
        match = _TIMESTAMP.fullmatch(value)
        if not match:
            raise ValueError
        day, clock, zone = match.groups()
        calendar = _CALENDAR.fullmatch(day)
        week = _WEEK.fullmatch(day)
        if calendar:
            year, _, month, number = calendar.groups()
            local = date(int(year), int(month), int(number))
        elif week:
            year, _, week_number, weekday = week.groups()
            local = date.fromisocalendar(int(year), int(week_number), int(weekday or 1))
        else:
            raise ValueError
        utc = (local.toordinal() - 1) * _DAY + _clock_ticks(clock)
        if zone != "Z":
            offset = _clock_ticks(zone[1:])
            utc -= offset if zone[0] == "+" else -offset
        if not 0 <= utc < date.max.toordinal() * _DAY:
            raise ValueError
        return utc
    except (ValueError, OverflowError):
        raise ValueError("expected a valid ISO datetime with UTC offset") from None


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
            if key != "text" and (value.strip() != value or len(value) > MAX_FIELD):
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
            try:
                instant(row["time"])
            except ValueError as error:
                raise ValueError(f"{error} at record {n}") from None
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


def near(buckets, threshold, flag, on_near=None):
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
                if on_near is not None:
                    # Lock representatives even when both reside in the same partition.
                    on_near("near", next(iter(parts.values()))[0],
                            next(iter(buckets[other].values()))[0], score)
                for a, left in parts.items():
                    for b, right in buckets[other].items():
                        if a != b:
                            flag("near", left[0], right[0], round(score, 6))
    return {"grams": total, "posting_hits": hits}


def audit(rows, threshold=0.8, budget=0, on_near=None):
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
    work = near(indexes["normalized"], threshold, flag, on_near)
    total = sum(counts.values())
    return {"schema": 1, "sha256": digest(rows), "rows": len(rows),
            "splits": {k: len(v) for k, v in parts.items()},
            "columns": sorted(rows[0]), "threshold": threshold, "work": work,
            "counts": dict(counts), "samples": dict(samples), "findings": total,
            "max_findings": budget, "passed": total <= budget,
            "unicode": unicodedata.unidata_version}


class Locks:
    """Union by size with path compression and a reproducible witness forest."""

    def __init__(self, rows):
        self.parent = {row["id"]: row["id"] for row in rows}
        self.size = dict.fromkeys(self.parent, 1)
        self.links = []
        self.conflicts = []
        exact, normal, groups = {}, {}, {}
        seen = set()
        for row in rows:
            if "group" not in row:
                raise ValueError("repair requires group for every record")
            text = row["text"]
            first = exact.setdefault(text, row)
            self.join("exact", first, row)
            anchor = normal.setdefault(normalize(text), row)
            self.join("normalized", anchor, first)
            self.join("group", groups.setdefault(row["group"], row), row)
            # Count even conflicts that already live entirely within one split.
            for key in ("label", "source"):
                mark = (anchor["id"], key)
                if mark not in seen and row.get(key) != anchor.get(key):
                    seen.add(mark)
                    self.conflicts.append({"kind": key + "_conflict",
                                           "ids": [anchor["id"], row["id"]]})

    def find(self, key):
        while key != self.parent[key]:
            self.parent[key] = self.parent[self.parent[key]]
            key = self.parent[key]
        return key

    def join(self, kind, left, right, score=None):
        a, b = self.find(left["id"]), self.find(right["id"])
        if a == b:
            return
        if self.size[a] < self.size[b]:
            a, b = b, a
        self.parent[b] = a
        self.size[a] += self.size[b]
        link = {"kind": kind, "ids": [left["id"], right["id"]]}
        if score is not None:
            link["jaccard"] = round(score, 6)
        self.links.append(link)

    def components(self, rows):
        groups = defaultdict(list)
        for row in rows:
            groups[self.find(row["id"])].append(row)
        return list(groups.values())


def time_blocks(components):
    """Merge closed UTC intervals. A legal strict cut exists only between blocks."""
    spans = []
    for number, component in enumerate(components):
        times = [instant(row["time"]) for row in component]
        spans.append((min(times), max(times), number))
    blocks = []
    end = None
    for start, stop, number in sorted(spans):
        if end is None or start > end:
            blocks.append([])
            end = stop
        else:
            end = max(end, stop)
        blocks[-1].extend(components[number])
    return blocks


def optimal_plan(blocks, targets, seed, chronological):
    """Minimize changed rows, then exports from train, then a tie breaker.

    A state records the set of splits used so far. In chronological mode it
    is a prefix, so its length also identifies the last destination. Future
    choices depend only on that state and the next block position.
    """
    names = list(targets)
    costs = {0: (0, 0, 0)}
    history = []
    processed = 0
    for block in blocks:
        counts = Counter(r["split"] for r in block)
        penalties = []
        for name in names:
            moved = len(block) - counts[name]
            exports = counts["train"] if name != "train" else 0
            tie = 0 if chronological else int(digest([seed, block[0]["id"], name]), 16)
            penalties.append((moved, exports, tie))

        best, back = {}, {}
        for mask, (moved, exported, tie) in costs.items():
            # A strict time plan must start at the first split, then stay
            # or advance by one. Never skip a split or go back.
            active = mask.bit_length()
            choices = (range(max(active - 1, 0), min(active + 1, len(names)))
                       if chronological else range(len(names)))
            for j in choices:
                new = mask | (1 << j)
                changes, exports, tiebreak = penalties[j]
                if chronological and new != mask:
                    boundary = sum(targets[s] for s in names[:j])
                    tiebreak = abs(processed - boundary)
                score = (moved + changes, exported + exports, tie + tiebreak)
                if new not in best or score < best[new]:
                    best[new] = score
                    back[new] = (mask, j)
        history.append(back)
        costs = best
        processed += len(block)

    mask = (1 << len(names)) - 1
    plan = []
    for back in reversed(history):
        mask, j = back[mask]
        plan.append(names[j])
    return plan[::-1]


def repair(rows, threshold=0.8, seed=42, lock_near=False, chronological=False):
    """Return a candidate plus audit evidence. Never modify the input in place."""
    rows = sorted(rows, key=lambda r: r["id"])
    if chronological and "time" not in rows[0]:
        raise ValueError("--chronological requires time for every record")
    locks = Locks(rows)
    before = audit(rows, threshold, on_near=locks.join if lock_near else None)
    components = locks.components(rows)
    targets = {s: before["splits"][s] for s in SPLITS if s in before["splits"]}
    blocks = time_blocks(components) if chronological else components
    if len(blocks) < len(targets):
        raise ValueError(
            f"infeasible: need {len(targets)} nonempty splits, "
            f"components={len(components)}, indivisible blocks={len(blocks)}, "
            f"largest block={max(map(len, blocks))} rows, "
            f"near locks={lock_near}, strict time={chronological}")
    plan = optimal_plan(blocks, targets, seed, chronological)

    component_id = {r["id"]: i for i, c in enumerate(components) for r in c}
    block_id = {r["id"]: i for i, b in enumerate(blocks) for r in b}
    candidate, assignment = [], []
    transitions = {s: Counter() for s in targets}
    for row in rows:
        key = row["id"]
        block = block_id[key]
        dest = plan[block]
        transitions[row["split"]][dest] += 1
        candidate.append(dict(row, split=dest))
        assignment.append({"id": key, "from": row["split"], "to": dest,
                           "component": component_id[key], "block": block})
    after = audit(candidate, threshold)
    moved = sum(r["from"] != r["to"] for r in assignment)
    return candidate, {
        "operation": "repair", "schema": 1, "before": before, "after": after,
        "policy": {"seed": None if chronological else seed, "lock_near": lock_near,
                   "chronological": chronological, "threshold": threshold},
        "components": len(components), "blocks": len(blocks),
        "largest_block": max(map(len, blocks)), "moved": moved,
        "from_train": sum(n for s, n in transitions.get("train", {}).items() if s != "train"),
        "transitions": transitions, "assignment": assignment, "links": locks.links,
        "unresolved": locks.conflicts,
        "passed": after["passed"] and not locks.conflicts,
    }


def write_candidate(path, rows):
    if path.suffix.lower() != ".jsonl":
        raise ValueError("output must be .jsonl")
    data = b"".join(encode(r).encode() + b"\n" for r in rows)
    if len(data) > MAX_BYTES:
        raise ValueError("assigned JSONL exceeds 8 MiB")
    # Publish only complete candidates. A hard link also refuses existing paths.
    tmp = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
    try:
        with tmp:
            tmp.write(data)
        os.link(tmp.name, path)
    finally:
        os.unlink(tmp.name)


def summary(report):
    print("PASS" if report["passed"] else "FAIL", report["findings"], "findings")
    print("Rows by split", report["splits"])
    print("SHA256", report["sha256"])
    for kind, count in sorted(report["counts"].items()):
        print(kind, count, json.dumps(report["samples"][kind]))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    check = commands.add_parser("audit", help="check existing partitions")
    split = commands.add_parser("split", help="assign groups and audit the result")
    fix = commands.add_parser("repair", help="repartition grouped, already split data")
    for command in (check, split, fix):
        command.add_argument("input", type=Path)
        command.add_argument("--threshold", type=float, default=0.8,
                             help="near Jaccard threshold (default 0.8)")
        command.add_argument("--json", action="store_true",
                             help="print JSON evidence (repair includes all IDs)")
    for command in (check, split):
        command.add_argument("--max-findings", type=int, default=0)
    for command in (split, fix):
        command.add_argument("output", type=Path, help="new .jsonl file")
    split.add_argument("--seed", type=int, default=42)
    fix.add_argument("--lock-near", action="store_true",
                     help="also join similar texts, including within splits")
    mode = fix.add_mutually_exclusive_group()
    mode.add_argument("--seed", type=int, default=42, help="tie breaker (default 42)")
    mode.add_argument("--chronological", action="store_true",
                      help="require strictly separated UTC intervals instead of seeded placement")
    args = parser.parse_args(argv)
    if not 0 < args.threshold <= 1 or getattr(args, "max_findings", 0) < 0:
        parser.error("threshold in (0,1] and nonnegative budget required")
    try:
        rows = read(args.input, args.command == "split")
        if args.command == "repair":
            rows, report = repair(rows, args.threshold, args.seed,
                                  args.lock_near, args.chronological)
        else:
            if args.command == "split":
                rows = assign(rows, args.seed)
            report = audit(rows, args.threshold, args.max_findings)
            if args.command == "split":
                report["seed"] = args.seed
        if args.command != "audit":
            write_candidate(args.output, rows)
    except UnicodeError:
        parser.error("invalid Unicode input")
    except (OSError, ValueError, csv.Error) as error:
        parser.error(str(error))
    if args.json:
        json.dump(report, sys.stdout, sort_keys=True, indent=2)
        print()
    elif args.command == "repair":
        print("Original audit")
        summary(report["before"])
        print("Candidate audit")
        summary(report["after"])
        print(report["components"], "components,", report["blocks"], "blocks,",
              report["moved"], "rows moved")
        print("Rows moved from training into evaluation", report["from_train"])
        if report["from_train"]:
            print("Rebuild models before evaluating on former training records.")
        print("Unresolved conflicts", len(report["unresolved"]),
              json.dumps(report["unresolved"][:5]))
        print("Repair gate", "PASS" if report["passed"] else "FAIL")
    else:
        summary(report)
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
