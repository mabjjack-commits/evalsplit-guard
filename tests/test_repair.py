"""Regression, randomized oracle and load tests for the repair CLI."""
from contextlib import redirect_stderr
import io
import itertools
import json
import os
from pathlib import Path
import random
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import evalsplit_guard as guard

ROOT = Path(__file__).resolve().parents[1]
EX = ROOT / "examples"


def cli(*args, hash_seed=1):
    return subprocess.run(
        [sys.executable, str(ROOT / "evalsplit_guard.py"), *args],
        capture_output=True, text=True, env=dict(os.environ, PYTHONHASHSEED=str(hash_seed)),
    )


def record(key, text, split, group=None, **extra):
    return dict(id=key, text=text, group=group or key, split=split, **extra)


class RepairCLI(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.src = Path(tmp.name) / "in.jsonl"
        self.out = Path(tmp.name) / "candidate.jsonl"

    def write(self, rows):
        self.src.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")

    def test_reviewable_round_trip(self):
        src = EX / "repairable.csv"
        original = guard.read(src)
        args = ["--json", "--lock-near", "--chronological"]
        result = cli("repair", src, self.out, *args)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("solar", result.stdout)
        self.assertNotIn("orbit", result.stdout)
        report = json.loads(result.stdout)
        self.assertEqual(report["before"], json.loads(cli("audit", src, "--json").stdout))
        self.assertEqual(report["after"], json.loads(cli("audit", self.out, "--json").stdout))
        self.assertEqual(report["before"]["findings"], 8)
        self.assertEqual(report["after"]["findings"], 0)
        self.assertEqual(report["after"]["splits"], dict(train=6, validation=1, test=3))
        self.assertEqual(report["moved"], 5)
        self.assertEqual(report["from_train"], 2)
        self.assertEqual(report["components"], 6)
        self.assertEqual(report["blocks"], 5)
        self.assertEqual({edge["kind"] for edge in report["links"]},
                         {"exact", "normalized", "group", "near"})
        assignments = report["assignment"]
        self.assertEqual([a["from"] for a in assignments], [r["split"] for r in original])
        self.assertEqual([a["id"] for a in assignments], [r["id"] for r in original])
        replay = [dict(row, split=a["to"]) for row, a in zip(original, assignments)]
        self.assertEqual(guard.read(self.out), replay)
        self.assertEqual(guard.digest(replay), report["after"]["sha256"])
        self.assertEqual(assignments[4]["block"], assignments[5]["block"])
        self.assertNotEqual(assignments[4]["component"], assignments[5]["component"])

    def test_same_across_hash_seed_format_and_order(self):
        rows = guard.read(EX / "repairable.csv")
        self.write(reversed(rows))
        other = self.out.with_name("other.jsonl")
        args = ["--lock-near", "--seed", "123", "--json"]
        a = cli("repair", self.src, self.out, *args, hash_seed=101)
        b = cli("repair", EX / "repairable.csv", other, *args, hash_seed=202)
        self.assertEqual(a.returncode, 1)
        self.assertEqual(a.stdout, b.stdout)
        self.assertEqual(self.out.read_bytes(), other.read_bytes())
        report = json.loads(a.stdout)
        self.assertEqual(report["after"]["counts"], {"time_inversion": 2})
        self.assertEqual(report["moved"], 3)

    def test_gate_still_rejects_conflicts_hidden_by_colocation(self):
        rows = [record("a", "HELLO", "train", label="x", source="s"),
                record("b", "hello", "test", label="y", source="r"),
                record("c", "other", "test", label="y", source="s")]
        self.write(rows)
        for src, out in [(self.src, self.out), (self.out, self.out.with_name("again.jsonl"))]:
            result = cli("repair", src, out, "--json")
            self.assertEqual(result.returncode, 1)
            report = json.loads(result.stdout)
            self.assertTrue(report["after"]["passed"])
            self.assertFalse(report["passed"])
            self.assertEqual([c["kind"] for c in report["unresolved"]],
                             ["label_conflict", "source_conflict"])
            self.assertEqual([dict(r, split=old["split"]) for r, old in zip(guard.read(out), rows)],
                             rows)

    def test_infeasible_and_misuse_leave_no_file(self):
        result = cli("repair", EX / "leaky.csv", self.out, "--lock-near")
        self.assertEqual(result.returncode, 2)
        self.assertIn("components=1", result.stderr)
        self.assertFalse(self.out.exists())
        for args in [["--seed", "3", "--chronological"], ["--chronological"],
                     ["--max-findings", "1"], ["--threshold", "nan"]]:
            result = cli("repair", EX / "clean.jsonl", self.out, *args)
            self.assertEqual(result.returncode, 2)
            self.assertFalse(self.out.exists())
        self.write([{"id": "a", "text": "hi", "split": "train"}])
        self.assertIn("requires group", cli("repair", self.src, self.out).stderr)
        self.assertFalse(self.out.exists())

    def test_no_overwrite_and_size_limit(self):
        self.out.write_bytes(b"prior work")
        self.assertEqual(cli("repair", EX / "clean.jsonl", self.out).returncode, 2)
        self.assertEqual(self.out.read_bytes(), b"prior work")
        rows = guard.read(EX / "clean.jsonl")
        with patch.object(guard, "MAX_BYTES", 5), self.assertRaisesRegex(ValueError, "assigned"):
            guard.write_candidate(self.src, rows)
        self.assertFalse(self.src.exists())

    def test_seeded_repair_without_time_is_idempotent(self):
        result = cli("repair", EX / "clean.jsonl", self.out)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("0 rows moved", result.stdout)
        # Git can check out the fixture as CRLF. Keep the CLI bytes untouched.
        expected = (EX / "clean.jsonl").read_bytes().replace(b"\r\n", b"\n")
        self.assertEqual(self.out.read_bytes(), expected)

    def test_failed_publication_leaves_no_temporary_file(self):
        rows = guard.read(EX / "clean.jsonl")
        with patch.object(guard.os, "link", side_effect=OSError("no links")):
            with self.assertRaisesRegex(OSError, "no links"):
                guard.write_candidate(self.out, rows)
        self.assertEqual(list(self.out.parent.iterdir()), [])

    def test_publication_fails_closed_at_cli_boundary(self):
        # Simulate a filesystem without hard links, then a competing creator
        # appearing after staging. The second case still uses the real link.
        link = guard.os.link

        def competing_writer(staged, destination):
            self.assertEqual(Path(staged).parent.resolve(), self.out.parent.resolve())
            self.assertTrue(Path(staged).read_bytes().endswith(b"\n"))
            self.out.write_bytes(b"other writer")
            link(staged, destination)

        def reject(failure):
            with patch.object(guard.os, "link", side_effect=failure) as publish:
                with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as stopped:
                    guard.main(["repair", str(EX / "clean.jsonl"), str(self.out)])
            self.assertEqual(stopped.exception.code, 2)
            publish.assert_called_once()
            return {p.name: p.read_bytes() for p in self.out.parent.iterdir()}

        self.assertEqual(reject(OSError("hard links unavailable")), {})
        self.assertEqual(reject(competing_writer), {self.out.name: b"other writer"})

    def test_row_limit_and_high_cardinality(self):
        rng = random.Random(1234)
        src = self.src.with_suffix(".csv")
        alphabet = "abcdefghijklmnopqrstuvwxyz0123456789+-_!"
        with src.open("w", encoding="utf-8") as stream:
            stream.write("id,group,text,split\n")
            for i in range(50000):
                token = "".join(rng.choices(alphabet, k=10))
                stream.write(f"{i},g{i},{token},{guard.SPLITS[i % 3]}\n")
        result = cli("repair", src, self.out, "--lock-near")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("50000 components, 50000 blocks, 0 rows moved", result.stdout)
        self.assertEqual(len(guard.read(self.out)), 50000)
        with src.open("a", encoding="utf-8") as stream:
            stream.write("50000,g50000,key50000,train\n")
        result = cli("repair", src, self.src, "--lock-near")
        self.assertEqual(result.returncode, 2)
        self.assertIn("too many records", result.stderr)
        self.assertFalse(self.src.exists())

    def test_budget_refuses_before_publish(self):
        # 2,500 distinct texts sharing one trigram already exceed 3M visits.
        self.write(record(str(i), f"xyz{i:05}", ("train", "test")[i % 2])
                   for i in range(2500))
        result = cli("repair", self.src, self.out, "--lock-near")
        self.assertEqual(result.returncode, 2)
        self.assertIn("posting budget exceeded", result.stderr)
        self.assertFalse(self.out.exists())


class LocksAndTime(unittest.TestCase):
    def test_within_split_bridge_is_locked_even_before_it_leaks(self):
        # The two near texts start together, but the group pulls one toward test.
        rows = [record("a", "abcdefgh", "train", "shared"),
                record("b", "abcdefgi", "train"),
                record("c", "go", "test", "shared"),
                record("d", "stop", "test", "shared"),
                record("e", "wait", "test", "shared"),
                record("f", "rest", "train")]
        _, plain = guard.repair(rows, threshold=5/7)
        self.assertEqual(plain["after"]["counts"], {"near": 1})
        candidate, report = guard.repair(rows, threshold=5/7, lock_near=True)
        self.assertTrue(report["passed"])
        self.assertEqual(report["components"], 2)
        self.assertEqual(len(report["links"]), 4)
        self.assertEqual({r["split"] for r in candidate[:5]}, {"test"})

    def test_equal_utc_times_cannot_be_separated(self):
        rows = [record("a", "x", "train", time="2026-08-01T09:00:00+09:00"),
                record("b", "y", "test", time="2026-08-01T00:00:00Z")]
        self.assertTrue(guard.audit(rows)["passed"])
        with self.assertRaisesRegex(ValueError, "infeasible"):
            guard.repair(rows, chronological=True)

    def test_transitive_interval_overlap(self):
        rows = [record(str(i), str(i), "test" if i == 1 else "train", group=group,
                       time=f"2025-08-01T0{i}:00:00Z") for i, group in enumerate("abacbc")]
        with self.assertRaisesRegex(ValueError, "infeasible"):
            guard.repair(rows, chronological=True)

    def test_seed_only_breaks_ties(self):
        rows = [record(str(i), str(i), ("test", "validation")[i % 2], str(i // 2))
                for i in range(10)]
        results = [guard.repair(rows, seed=i)[1] for i in range(10)]
        self.assertEqual({r["moved"] for r in results}, {5})
        self.assertGreater(len({r["after"]["sha256"] for r in results}), 1)


def oracle(rows, time, lock_near):
    """Exhaustive row-wise search, independent of the index, union-find and DP."""
    names = sorted({r["split"] for r in rows}, key=guard.SPLITS.index)
    grams = [{r["text"][i:i+3] for i in range(len(r["text"]) - 2)} for r in rows]
    edges, order = [], []
    for i, j in itertools.combinations(range(len(rows)), 2):
        a, b = rows[i], rows[j]
        if (a["group"] == b["group"] or a["text"] == b["text"] or
                (lock_near and len(grams[i] & grams[j]) / len(grams[i] | grams[j]) >= .7)):
            edges.append((i, j))
        if time:
            if a["time"] == b["time"]:
                edges.append((i, j))
            else:
                order.append((i, j) if a["time"] < b["time"] else (j, i))
    best = None
    for dest in itertools.product(range(len(names)), repeat=len(rows)):
        if len(set(dest)) != len(names):
            continue
        if any(dest[i] != dest[j] for i, j in edges) or any(dest[i] > dest[j] for i, j in order):
            continue
        moved = [r for r, s in zip(rows, dest) if r["split"] != names[s]]
        score = len(moved), sum(r["split"] == "train" for r in moved)
        if best is None or score < best:
            best = score
    return best


class Properties(unittest.TestCase):
    def test_random_small_instances_match_exhaustive_oracle(self):
        rng = random.Random(773)
        feasible = infeasible = 0
        for case in range(80):
            size = rng.randint(3, 7)
            names = guard.SPLITS if case % 2 else ("train", "test")
            labels = list(names) + rng.choices(names, k=size - len(names))
            rng.shuffle(labels)
            rows = [record(str(i), f"abc{rng.randrange(size)}efg{rng.choice('xyz')}",
                           label, str(rng.randrange(size * 2)),
                           time=f"2025-04-01T{rng.randrange(12):02d}:00:00Z")
                    for i, label in enumerate(labels)]
            for time, near in itertools.product([False, True], repeat=2):
                with self.subTest(case=case, time=time, near=near):
                    optimum = oracle(rows, time, near)
                    kwargs = dict(threshold=.7, lock_near=near, chronological=time)
                    if optimum is None:
                        infeasible += 1
                        with self.assertRaisesRegex(ValueError, "infeasible"):
                            guard.repair(rows, **kwargs)
                        continue
                    feasible += 1
                    candidate, report = guard.repair(rows, **kwargs)
                    self.assertEqual((report["moved"], report["from_train"]), optimum)
                    self.assertEqual(set(report["after"]["splits"]), set(names))
                    self.assertEqual(len(report["links"]), size - report["components"])
                    counts = report["after"]["counts"]
                    self.assertFalse({"group", "exact", "normalized"} & counts.keys())
                    if time:
                        self.assertNotIn("time_inversion", counts)
                    if near:
                        self.assertNotIn("near", counts)
                    self.assertEqual(guard.repair(candidate, **kwargs)[1]["moved"], 0)
        self.assertGreater(feasible, 0)
        self.assertGreater(infeasible, 0)

    def test_skewed_sessions_and_hot_prompt(self):
        rows = [record(str(i), "repeat" if i < 6000 else str(i),
                       guard.SPLITS[i % 3], str(i // 3)) for i in range(9000)]
        candidate, report = guard.repair(rows, lock_near=True)
        self.assertTrue(report["passed"])
        self.assertEqual(report["largest_block"], 6000)
        self.assertEqual(report["components"], 1001)
        self.assertEqual(len(candidate), len(rows))
