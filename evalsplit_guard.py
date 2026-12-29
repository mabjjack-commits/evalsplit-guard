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
from decimal import Decimal, InvalidOperation
from itertools import combinations
from pathlib import Path

SPLITS = ("train", "validation", "test")
FIELDS = {"id", "text", "split", "group", "label", "source", "time"}
MAX_BYTES = 8 * 1024 * 1024
MAX_ROWS = 50000
MAX_FIELD = 256
MAX_GRAMS = 1000000
MAX_HITS = 3000000
MAX_REPORT_BYTES = 32 * 1024 * 1024
MAX_NUMBER_CHARS = 256


class Infeasible(ValueError):
    """The locked blocks cannot populate all required splits."""


class NearLimit(ValueError):
    """The bounded near search cannot certify this input."""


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
    index = {}
    sizes = {}
    hits = total = 0
    for text, parts in buckets.items():
        if len(text) < 8:
            continue
        grams = {text[i:i+3] for i in range(len(text) - 2)}
        total += len(grams)
        if total > MAX_GRAMS:
            raise NearLimit("trigram budget exceeded")
        overlap = Counter()
        for gram in grams:
            # Store the first text directly. Only repeated grams need a posting list.
            posting = index.get(gram)
            if posting is None:
                index[gram] = text
                continue
            if isinstance(posting, str):
                posting = index[gram] = [posting]
            hits += len(posting)
            if hits > MAX_HITS:
                raise NearLimit("posting budget exceeded")
            overlap.update(posting)
            posting.append(text)
        sizes[text] = len(grams)
        # Only matches are observable. Keep lexical order for samples and locks.
        matches = []
        for other, common in overlap.items():
            score = common / (sizes[text] + sizes[other] - common)
            if score >= threshold:
                matches.append((other, score))
        matches.sort()
        for other, score in matches:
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


def constraints(rows, threshold, lock_near, chronological):
    if chronological and "time" not in rows[0]:
        raise ValueError("--chronological requires time for every record")
    locks = Locks(rows)
    before = audit(rows, threshold, on_near=locks.join if lock_near else None)
    components = locks.components(rows)
    targets = {s: before["splits"][s] for s in SPLITS if s in before["splits"]}
    blocks = time_blocks(components) if chronological else components
    if len(blocks) < len(targets):
        raise Infeasible(
            f"infeasible: need {len(targets)} nonempty splits, "
            f"components={len(components)}, indivisible blocks={len(blocks)}, "
            f"largest block={max(map(len, blocks))} rows, "
            f"near locks={lock_near}, strict time={chronological}")
    return locks, before, components, targets, blocks


def repair(rows, threshold=0.8, seed=42, lock_near=False, chronological=False):
    """Return a candidate plus audit evidence. Never modify the input in place."""
    rows = sorted(rows, key=lambda r: r["id"])
    locks, before, components, targets, blocks = constraints(
        rows, threshold, lock_near, chronological)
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


# Keep schema 1 binary64 scoring. Accept only decimal values recovered
# unchanged from the exact spelling Python writes into a JSON report.
_DECIMAL_TOKEN = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")


def _threshold_value(exact):
    if not exact.is_finite() or not 0 < exact <= 1:
        raise ValueError("threshold must be in (0, 1]")
    number = float(exact)
    if Decimal(str(number)) != exact:
        raise ValueError("threshold loses precision in the JSON report")
    return number


def parse_threshold(token):
    if len(token) > MAX_NUMBER_CHARS or not _DECIMAL_TOKEN.fullmatch(token):
        raise ValueError("expected a decimal threshold of at most 256 characters")
    try:
        return _threshold_value(Decimal(token))
    except (InvalidOperation, OverflowError):
        raise ValueError("unsupported threshold exponent") from None


def _report_thresholds_match(claim, threshold):
    for section in ("policy", "before", "after"):
        obj = claim.get(section)
        value = obj.get("threshold") if isinstance(obj, dict) else None
        if type(value) is float:  # In-memory output of repair().
            value = Decimal(str(value))
        if not isinstance(value, Decimal):
            return False
        try:
            if _threshold_value(value) != threshold:
                return False
        except (ValueError, InvalidOperation, OverflowError):
            return False
    return True


def _report_number(token):
    if len(token) > MAX_NUMBER_CHARS:
        raise ValueError
    if any(mark in token for mark in ".eE"):
        # Do not round a forged threshold to the nearest accepted float.
        return Decimal(token)
    return int(token)


def _bound_structure(data):
    """Limit allocation before decoding a potentially untrusted JSON tree."""
    depth = containers = separators = 0
    quoted = escaped = False
    for char in data:
        if quoted:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                quoted = False
        elif char == '"':
            quoted = True
        elif char in "[{":
            containers += 1
            depth += 1
            if depth > 12 or containers > 300000:
                raise ValueError
        elif char in "]}":
            depth -= 1
        elif char == ",":
            separators += 1
            if separators > 1000000:
                raise ValueError


def read_report(path):
    with path.open("rb") as stream:
        data = stream.read(MAX_REPORT_BYTES + 1)
    if len(data) > MAX_REPORT_BYTES:
        raise ValueError
    data = data.decode("utf-8-sig")
    _bound_structure(data)
    report = json.loads(data, object_pairs_hook=unique_object,
                        parse_float=_report_number, parse_int=_report_number,
                        parse_constant=_report_number)
    if (not isinstance(report, dict) or report.get("operation") != "repair"
            or type(report.get("schema")) is not int or report["schema"] != 1):
        raise ValueError
    return report


def _matches(actual, expected):
    """Compare a decoded claim to a recomputation without bool/int coercion."""
    if isinstance(expected, dict):
        return (isinstance(actual, dict) and actual.keys() == expected.keys()
                and all(_matches(actual[k], v) for k, v in expected.items()))
    if isinstance(expected, list):
        return (isinstance(actual, list) and len(actual) == len(expected)
                and all(_matches(a, b) for a, b in zip(actual, expected)))
    if type(expected) is float and isinstance(actual, Decimal):
        return actual == Decimal(str(expected))
    return type(actual) is type(expected) and actual == expected


def _strict_order(candidate, names):
    bounds = {}
    for row in candidate:
        if "time" not in row:
            return False
        stamp = instant(row["time"])
        key = row["split"]
        lo, hi = bounds.get(key, (stamp, stamp))
        bounds[key] = min(stamp, lo), max(stamp, hi)
    return (set(bounds) == set(names) and
            all(bounds[a][1] < bounds[b][0] for a, b in combinations(names, 2)))


def verify_repair(rows, candidate, claim, threshold, seed, lock_near, chronological):
    """Check two validated, ID-sorted datasets and a schema 1 repair report."""
    locks, before, components, targets, blocks = constraints(
        rows, threshold, lock_near, chronological)
    plan = optimal_plan(blocks, targets, seed, chronological)
    names = {r["split"] for r in candidate}
    after = audit(candidate, threshold) if len(names) >= 2 else None
    same_ids = [r["id"] for r in rows] == [r["id"] for r in candidate]
    same_fields = same_ids and all(dict(b, split=a["split"]) == a
                                   for a, b in zip(rows, candidate))
    policy = {"threshold": threshold, "lock_near": lock_near,
              "chronological": chronological, "seed": None if chronological else seed}
    checks = {
        "ids": same_ids,
        "fields": same_fields,
        "splits": names == targets.keys(),
        "policy": _matches(claim.get("policy"), policy),
        "thresholds": _report_thresholds_match(claim, threshold),
        "before": _matches(claim.get("before"), before),
        "after": after is not None and _matches(claim.get("after"), after),
        "links": _matches(claim.get("links"), locks.links),
        "unresolved": _matches(claim.get("unresolved"), locks.conflicts),
        "components": _matches(claim.get("components"), len(components)),
        "blocks": _matches(claim.get("blocks"), len(blocks)),
        "largest_block": _matches(claim.get("largest_block"), max(map(len, blocks))),
        "time": not chronological or _strict_order(candidate, targets),
    }
    for side, actual in (("before", before), ("after", after)):
        supplied = claim.get(side)
        for field in ("sha256", "unicode"):
            checks[side + "_" + field] = (isinstance(supplied, dict) and actual is not None
                                           and supplied.get(field) == actual[field])
    # Audit accepts tied timestamps. Check strict cuts and original locks
    # directly, including edges inside a partition in the original dataset.
    moved = from_train = None
    if same_ids:
        destinations = {row["id"]: row["split"] for row in candidate}
        checks["locks"] = all(len({destinations[r["id"]] for r in b}) == 1 for b in blocks)
        checks["replay"] = all(destinations[r["id"]] == dest
                               for block, dest in zip(blocks, plan) for r in block)
        component_id = {r["id"]: i for i, c in enumerate(components) for r in c}
        block_id = {r["id"]: i for i, b in enumerate(blocks) for r in b}
        transitions = {s: Counter() for s in targets}
        moves = claim.get("assignment")
        valid = isinstance(moves, list) and len(moves) == len(rows)
        moved = from_train = 0
        for i, (a, b) in enumerate(zip(rows, candidate)):
            key, old, new = a["id"], a["split"], b["split"]
            transitions[old][new] += 1
            moved += old != new
            from_train += old == "train" and new != "train"
            valid = valid and _matches(moves[i], {
                "id": key, "from": old, "to": new,
                "component": component_id[key], "block": block_id[key]})
        checks["assignment"] = valid
        checks["transitions"] = _matches(claim.get("transitions"), transitions)
        checks["moved"] = _matches(claim.get("moved"), moved)
        checks["from_train"] = _matches(claim.get("from_train"), from_train)

    # The gate is separate from integrity: authentic reports may describe
    # failed repairs. No counts or pass flags are taken from the report.
    gate = bool(after and after["passed"] and not locks.conflicts)
    checks["decision"] = claim.get("passed") is gate
    checks["report_keys"] = claim.keys() == {
        "schema", "operation", "policy", "before", "after", "components", "blocks",
        "largest_block", "links", "assignment", "transitions", "moved", "from_train",
        "unresolved", "passed"}
    failed = sorted(name for name, ok in checks.items() if not ok)
    return {"schema": 1, "operation": "verify-repair", "verified": not failed,
            "passed": not failed and gate, "failed_checks": failed,
            "before_findings": before["findings"],
            "after_findings": after["findings"] if after else None,
            "unresolved": len(locks.conflicts), "moved": moved, "from_train": from_train}


def verification_cli(args):
    # No input paths, IDs, arbitrary report keys or exception strings in output.
    stage = "policy"
    try:
        threshold = parse_threshold(args.threshold)
        if len(str(args.seed)) > MAX_NUMBER_CHARS:
            raise ValueError
        stage = "original"
        rows = read(args.input)
        stage = "candidate"
        candidate = read(args.candidate)
        stage = "report"
        claim = read_report(args.report)
        stage = "constraints"
        result = verify_repair(rows, candidate, claim, threshold, args.seed,
                               args.lock_near, args.chronological)
        status = 0 if result["passed"] else 1
    except (OSError, ValueError, csv.Error, InvalidOperation, RecursionError) as error:
        if isinstance(error, Infeasible):
            stage = "infeasible"
        elif isinstance(error, NearLimit):
            stage = "near_budget"
        result = {"schema": 1, "operation": "verify-repair", "verified": False,
                  "passed": False, "error": stage}
        status = 2
    if args.json:
        print(json.dumps(result, sort_keys=True, indent=2))
    elif status == 2:
        print("Verification incomplete at", stage)
    else:
        print("Evidence", "MATCH" if result["verified"] else "MISMATCH")
        if result["failed_checks"]:
            print("Failed checks", ", ".join(result["failed_checks"]))
        print("Findings before and after", result["before_findings"], result["after_findings"])
        print("Unresolved conflicts", result["unresolved"])
        print("Rows moved", result["moved"], "from training", result["from_train"])
        print("Verification gate", "PASS" if result["passed"] else "FAIL")
    return status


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


class PolicyParser(argparse.ArgumentParser):
    """Subparsers inherit this class, so every command requires full option names."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, allow_abbrev=False, **kwargs)


def _single_options(parser, args):
    # Collect explicit uses before assigning defaults. In older argparse,
    # an explicit integer identical to a default can evade mutual exclusion.
    defaults = {"threshold": "0.8", "seed": 42, "max_findings": 0,
                "lock_near": False, "chronological": False, "json": False}
    for key, default in defaults.items():
        values = getattr(args, key, None)
        if values and len(values) > 1:
            parser.error("--" + key.replace("_", "-") + " may only be specified once")
        setattr(args, key, values[0] if values else default)


def main(argv=None):
    parser = PolicyParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    check = commands.add_parser("audit", help="check existing partitions")
    split = commands.add_parser("split", help="assign groups and audit the result")
    fix = commands.add_parser("repair", help="repartition grouped, already split data")
    verify = commands.add_parser("verify-repair", help="check a handoff under your expected policy",
                                 description="Read-only verification. Repeat the original repair flags.")
    for command in (check, split, fix, verify):
        command.add_argument("input", type=Path)
        command.add_argument("--threshold", action="append",
                             help="near Jaccard threshold (default 0.8)")
        command.add_argument("--json", action="append_const", const=True,
                             help="print JSON evidence (repair includes all IDs)" if command != verify
                             else "print only check names, aggregate counts and verdicts")
    verify.add_argument("candidate", type=Path)
    verify.add_argument("report", type=Path, help="repair --json report")
    for command in (check, split):
        command.add_argument("--max-findings", type=int, action="append")
    for command in (split, fix):
        command.add_argument("output", type=Path, help="new .jsonl file")
    split.add_argument("--seed", type=int, action="append")
    for cmd in (fix, verify):
        cmd.add_argument("--lock-near", action="append_const", const=True,
                         help="also join similar texts, including within splits")
        mode = cmd.add_mutually_exclusive_group()
        mode.add_argument("--seed", type=int, action="append", help="tie breaker (default 42)")
        mode.add_argument("--chronological", action="append_const", const=True,
                          help="require strictly separated UTC intervals instead of seeded placement")
    args = parser.parse_args(argv)
    _single_options(parser, args)
    if args.command == "verify-repair":
        return verification_cli(args)
    if args.max_findings < 0:
        parser.error("nonnegative budget required")
    try:
        threshold = parse_threshold(args.threshold)
        rows = read(args.input, args.command == "split")
        if args.command == "repair":
            rows, report = repair(rows, threshold, args.seed,
                                  args.lock_near, args.chronological)
        else:
            if args.command == "split":
                rows = assign(rows, args.seed)
            report = audit(rows, threshold, args.max_findings)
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
