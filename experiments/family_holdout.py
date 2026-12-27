"""Measure a synthetic row-split score gap with a matched negative control."""
import argparse
from collections import Counter, defaultdict
import hashlib
import json
from pathlib import Path
from statistics import mean
import subprocess
import sys
from tempfile import TemporaryDirectory


CLI = Path(__file__).resolve().parents[1] / "evalsplit_guard.py"
DATA_SEEDS = range(8)
SPLIT_SEEDS = range(4)
LABELS = ("north", "south")
ARMS = ("shared", "unique")
BLOCKS = 16  # per label, two three-row families per block
TEST_N = 3 * BLOCKS * len(LABELS)


def require(condition, message):
    if not condition:
        raise ValueError(message)


def rank(tag, seed, number):
    key = f"{tag}/{seed}/{number}".encode("ascii")
    return hashlib.sha256(key).hexdigest()


def generate(data_seed, split_seed, shared):
    """Keep IDs, labels, sounds, groups and the initial split paired across arms."""
    rows = []
    for label_index, label in enumerate(LABELS):
        start = label_index * 6 * BLOCKS
        events = range(start, start + 6 * BLOCKS)
        ranked = sorted(events, key=lambda i: rank("cue", data_seed, i))
        typical = set(ranked[:3 * len(ranked) // 4])
        for block in range(start, start + 6 * BLOCKS, 6):
            batch = range(block, block + 6)
            train = set(sorted(batch, key=lambda i: rank("split", split_seed, i))[:3])
            for i in batch:
                device = rank("family", data_seed, i // 3) if shared else rank("event", data_seed, i)
                sound = ("chime", "buzz")[label_index if i in typical else 1 - label_index]
                rows.append(dict(id=f"e{i:03}", group=f"f{i // 3:03}", label=label,
                                 text=f"Relay {device[:20]} heard {sound}",
                                 split="train" if i in train else "test"))
    return rows


def features(text):
    _, device, _, sound = text.split()
    return device, sound


def fit(examples):
    """Learn from (text, label) training tuples only. Predict from text alone."""
    devices, sounds, prior = defaultdict(Counter), defaultdict(Counter), Counter()
    for text, label in examples:
        device, sound = features(text)
        devices[device][label] += 1
        sounds[sound][label] += 1
        prior[label] += 1

    def predict(text):
        device, sound = features(text)
        votes = devices.get(device) or sounds.get(sound) or prior
        return min(votes, key=lambda label: (-votes[label], label)), device in devices

    return predict


def evaluate(rows):
    train = [(r["text"], r["label"]) for r in rows if r["split"] == "train"]
    test = [r for r in rows if r["split"] == "test"]
    expected = Counter({label: 3 * BLOCKS for label in LABELS})
    require(len(rows) == 2 * TEST_N and Counter(y for _, y in train) == expected
            and Counter(r["label"] for r in test) == expected, "unbalanced partitions")
    predict = fit(train)  # New tables even when some test records were previously training rows.
    texts = {text for text, _ in train}
    answers = {}
    for r in test:
        guess, known = predict(r["text"])
        answers[r["id"]] = dict(prediction=guess, correct=guess == r["label"],
                                seen_key=known, seen_text=r["text"] in texts)
    return answers


def invoke(folder, filename, codes, *args):
    p = subprocess.run([sys.executable, CLI, *args, "--json"], cwd=folder,
                       capture_output=True, timeout=30)
    require(p.returncode in codes, f"{args[0]} exited {p.returncode}: {p.stderr[:300]!r}")
    report = json.loads(p.stdout)
    require(report["passed"] is (p.returncode == 0), "inconsistent CLI exit")
    with (folder / filename).open("xb") as out:
        out.write(p.stdout)
    return report


def write_json(path, obj):
    with path.open("x", encoding="utf-8", newline="\n") as out:
        json.dump(obj, out, sort_keys=True, indent=2)
        out.write("\n")


def run_arm(folder, data_seed, split_seed, arm):
    folder.mkdir()
    rows = generate(data_seed, split_seed, arm == "shared")
    with (folder / "rows.jsonl").open("x", encoding="utf-8", newline="\n") as out:
        for row in rows:
            print(json.dumps(row, sort_keys=True), file=out)

    flags = ("--lock-near", "--seed", str(split_seed))
    before = invoke(folder, "before.json", (0, 1), "audit", "rows.jsonl")
    plan = invoke(folder, "repair.json", (0,), "repair", "rows.jsonl", "isolated.jsonl", *flags)
    after = invoke(folder, "after.json", (0,), "audit", "isolated.jsonl")
    check = invoke(folder, "verify.json", (0,), "verify-repair", "rows.jsonl",
                   "isolated.jsonl", "repair.json", *flags)
    require(check["verified"] and not after["findings"]
            and plan["before"] == before and plan["after"] == after,
            "repair evidence failed independent checks")
    require(plan["components"] == len(rows) // 3, "unexpected cross-family lock")
    with (folder / "isolated.jsonl").open(encoding="utf-8") as stream:
        isolated = [json.loads(line) for line in stream]
    original = {r["id"]: r for r in rows}
    assignment = {r["id"]: r["split"] for r in isolated}
    require(assignment.keys() == original.keys() and len(isolated) == len(rows)
            and all(dict(original[r["id"]], split=r["split"]) == r for r in isolated),
            "record identity changed")
    families = defaultdict(list)
    for r in rows:
        families[r["group"]].append(r)
    crossing = 0
    for members in families.values():
        votes = Counter(r["split"] for r in members)
        crossing += len(votes) > 1
        require(all(assignment[r["id"]] == votes.most_common(1)[0][0] for r in members),
                "repair did not use the unique majority")
    require(before["counts"].get("group", 0) == crossing, "unexpected group count")
    if arm == "unique":
        require(not set(before["counts"]) - {"group"}, "unexpected text match in control")

    a, b = evaluate(rows), evaluate(isolated)
    overlap = a.keys() & b.keys()
    require(len(b.keys() - a.keys()) == check["from_train"] and overlap
            and len(b.keys() ^ a.keys()) == check["moved"], "test overlap mismatch")
    require(not any(v["seen_key"] for v in b.values()), "key reused across isolated splits")
    if arm == "unique":
        require(not any(v["seen_key"] for v in a.values()), "control key reused")
    write_json(folder / "predictions.json", {"row": a, "isolated": b})

    def metrics(report, answers):
        return dict(sha256=report["sha256"], counts=report["counts"],
                    correct=sum(v["correct"] for v in answers.values()),
                    seen_key=sum(v["seen_key"] for v in answers.values()),
                    seen_text=sum(v["seen_text"] for v in answers.values()),
                    common_correct=sum(answers[i]["correct"] for i in overlap))

    return dict(row=metrics(before, a), isolated=metrics(after, b), common_n=len(overlap),
                from_train=check["from_train"], moved=check["moved"]), assignment


def trial(folder, data_seed, split_seed):
    result = {"data_seed": data_seed, "split_seed": split_seed}
    plans = []
    for arm in ARMS:
        result[arm], assignments = run_arm(folder / arm, data_seed, split_seed, arm)
        plans.append(assignments)
    require(plans[0] == plans[1], "unmatched holdout IDs across arms")
    return result


def describe(values):
    return dict(mean_pp=round(mean(values), 4), min_pp=round(min(values), 4),
                max_pp=round(max(values), 4), positive=sum(x > 0 for x in values),
                tied=values.count(0), negative=sum(x < 0 for x in values))


def summarize(trials):
    stats, gaps = {}, {}
    for arm in ARMS:
        cases = [t[arm] for t in trials]
        gaps[arm] = [100 * (c["row"]["correct"] - c["isolated"]["correct"]) / TEST_N
                     for c in cases]
        common = [100 * (c["row"]["common_correct"] - c["isolated"]["common_correct"])
                  / c["common_n"] for c in cases]
        stats[arm] = dict(
            row_pct=round(100 * mean(c["row"]["correct"] for c in cases) / TEST_N, 4),
            isolated_pct=round(100 * mean(c["isolated"]["correct"] for c in cases) / TEST_N, 4),
            row_seen_key_pct=round(100 * mean(c["row"]["seen_key"] for c in cases) / TEST_N, 4),
            row_seen_text_pct=round(100 * mean(c["row"]["seen_text"] for c in cases) / TEST_N, 4),
            gap=describe(gaps[arm]), common_test_gap=describe(common))
    stats["gap_difference"] = describe([x - y for x, y in zip(gaps["shared"], gaps["unique"])])
    return stats


def display(report):
    trials = report["trials"]
    summary = report["summary"]
    unit = "trial" if len(trials) == 1 else "trials"
    print(f'{report["mode"]}: {len(trials)} paired {unit}, {TEST_N} train and {TEST_N} test per split')
    print("Gap = row minus isolated, in percentage points")
    print("Relay key   Row accuracy   Isolated   Gap (pp)   Common test gap (pp)")
    for arm in ARMS:
        m = summary[arm]
        print(f'{arm:<10} {m["row_pct"]:12.2f}% {m["isolated_pct"]:9.2f}%'
              f' {m["gap"]["mean_pp"]:+9.2f} {m["common_test_gap"]["mean_pp"]:+21.2f}')
    print(f'Shared minus unique gap: {summary["gap_difference"]["mean_pp"]:+.2f} pp')
    exports = [case["shared"]["from_train"] for case in trials]
    moved = str(min(exports)) if min(exports) == max(exports) else f"{min(exports)} to {max(exports)}"
    print(f"{moved} former training rows in each new test set.")
    print("Classifiers rebuilt from scratch. Synthetic results only.")


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--example", type=Path, help="run only seeds (0, 0) and keep files in a NEW directory")
    parser.add_argument("--json", action="store_true", help="print all trial counts and data fingerprints")
    args = parser.parse_args()
    try:
        if args.example is not None:
            args.example.mkdir()
            trials = [trial(args.example, 0, 0)]
        else:
            trials = []
            for data_seed in DATA_SEEDS:
                for split_seed in SPLIT_SEEDS:
                    with TemporaryDirectory() as tmp:
                        trials.append(trial(Path(tmp), data_seed, split_seed))
        report = dict(schema=1, mode="example" if args.example else "full",
                      train_n=TEST_N, test_n=TEST_N, summary=summarize(trials), trials=trials)
        if args.example:
            write_json(args.example / "result.json", report)
        if args.json:
            print(json.dumps(report, sort_keys=True, indent=2))
        else:
            display(report)
    except (OSError, ValueError, subprocess.TimeoutExpired) as err:
        parser.error(str(err))


if __name__ == "__main__":
    main()
