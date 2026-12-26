"""Handoff tests use only generated records and the public example files."""
from copy import deepcopy
import json
from pathlib import Path
import random
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import evalsplit_guard as guard


ROOT = Path(__file__).resolve().parents[1]
STRICT = ("--lock-near", "--chronological")


def run_cli(*args):
    return subprocess.run([sys.executable, str(ROOT / "evalsplit_guard.py"), *args],
                          text=True, capture_output=True)


def write_rows(path, rows):
    path.write_text("".join(guard.encode(r) + "\n" for r in rows), encoding="utf-8")


def item(key, split, **fields):
    return {"id": key, "split": split, "text": "query " + key, "group": key, **fields}


class Handoff(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.src = self.folder / "raw.jsonl"
        self.out = self.folder / "candidate.jsonl"
        self.evidence = self.folder / "report.json"

    def prepare(self, rows=None, flags=STRICT, status=0):
        if rows is None:
            rows = guard.read(ROOT / "examples" / "repairable.csv")
        write_rows(self.src, rows)
        result = run_cli("repair", self.src, self.out, *flags, "--json")
        self.assertEqual(result.returncode, status, result.stderr)
        self.evidence.write_text(result.stdout, encoding="utf-8")
        return json.loads(result.stdout)

    def verify(self, code, flags=STRICT, human=False):
        result = run_cli("verify-repair", self.src, self.out, self.evidence,
                         *flags, *([] if human else ["--json"]))
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        self.assertEqual(result.stderr, "")
        if human:
            return result.stdout
        report = json.loads(result.stdout)
        self.assertIs(report["passed"], code == 0)
        return report

    def claim(self, report):
        self.evidence.write_text(json.dumps(report), encoding="utf-8")

    def test_reordered_handoff_is_read_only(self):
        self.prepare()
        write_rows(self.out, reversed(guard.read(self.out)))
        write_rows(self.src, reversed(guard.read(self.src)))

        def snapshot():
            return {f.name: (f.stat().st_mtime_ns, f.read_bytes()) for f in self.folder.iterdir()}

        before = snapshot()
        result = self.verify(0)
        self.assertTrue(result["verified"])
        self.assertEqual((result["before_findings"], result["after_findings"]), (8, 0))
        self.assertEqual((result["moved"], result["from_train"]), (5, 2))
        self.assertIn("Verification gate PASS", self.verify(0, human=True))
        self.assertEqual(snapshot(), before)

    def test_record_mutations(self):
        self.prepare()
        original = guard.read(self.out)
        for rows in (original[1:], original + [dict(original[0], id="extra")],
                     [dict(original[0], id="new")] + original[1:]):
            write_rows(self.out, rows)
            result = self.verify(1)
            self.assertIn("ids", result["failed_checks"])
            self.assertIsNone(result["moved"])
        write_rows(self.out, original + original[:1])
        self.assertEqual(self.verify(2)["error"], "candidate")
        for field, value in (("label", "other"), ("text", "OPEN BAY SEVEN"),
                             ("source", "other"), ("group", "other"),
                             ("time", "2025-04-01T01:00:00+00:00")):
            with self.subTest(field=field):
                write_rows(self.out, [dict(original[0], **{field: value})] + original[1:])
                failed = self.verify(1)["failed_checks"]
                self.assertIn("fields", failed)
                self.assertIn("after_sha256", failed)
        write_rows(self.out, [{k: v for k, v in r.items() if k != "source"} for r in original])
        self.assertIn("fields", self.verify(1)["failed_checks"])

    def test_valid_audit_and_consistent_but_nonoptimal_plan_are_rejected(self):
        # Swap two independent records, then forge every impacted report field.
        rows = [item("p", "train"), item("q", "test")]
        claim = self.prepare(rows, ())
        swapped = [dict(rows[0], split="test"), dict(rows[1], split="train")]
        write_rows(self.out, swapped)
        claim.update(after=guard.audit(swapped), moved=2, from_train=1,
                     transitions={"train": {"test": 1}, "test": {"train": 1}})
        for entry, r in zip(claim["assignment"], swapped):
            entry["to"] = r["split"]
        self.claim(claim)
        self.assertTrue(claim["after"]["passed"])
        self.assertEqual(self.verify(1, ())["failed_checks"], ["replay"])

    def test_tampered_evidence_is_compared_in_full(self):
        clean = self.prepare()
        for key, value in (("moved", 4), ("from_train", 0), ("passed", 1),
                           ("links", []), ("assignment", clean["assignment"][:-1]),
                           ("transitions", {}), ("blocks", 4), ("largest_block", 99),
                           ("components", 7), ("unresolved", [{}]), ("private_extra", True)):
            with self.subTest(key=key):
                self.claim(dict(clean, **{key: value}))
                self.assertFalse(self.verify(1)["verified"])
        for key, field, value in (("before", "sha256", "0" * 64), ("after", "sha256", "f" * 64),
                                  ("before", "passed", True), ("after", "passed", False),
                                  ("after", "max_findings", 5), ("before", "samples", {}),
                                  ("after", "unicode", "different"), ("policy", "seed", 42),
                                  ("policy", "lock_near", 1)):
            changed = deepcopy(clean)
            changed[key][field] = value
            self.claim(changed)
            self.assertIn(key, self.verify(1)["failed_checks"])
        changed = deepcopy(clean)
        changed["assignment"][0]["to"] = "test"
        self.claim(changed)
        self.assertIn("assignment", self.verify(1)["failed_checks"])
        self.evidence.write_text(json.dumps(clean).replace("0.8", "0.8000000000000000001"))
        self.assertIn("policy", self.verify(1)["failed_checks"])

    def test_expected_policy_cannot_be_supplied_by_claim(self):
        self.prepare()
        for flags in [(), ("--chronological",), ("--lock-near",), (*STRICT, "--threshold", ".93")]:
            self.assertIn("policy", self.verify(1, flags)["failed_checks"])
        for threshold in ("nan", "inf", "-1", "1.01", "0"):
            self.assertEqual(self.verify(2, ("--threshold", threshold))["error"], "policy")

    def test_failure_evidence_is_distinct_from_bad_evidence(self):
        claim = self.prepare(flags=(), status=1)
        result = self.verify(1, ())
        self.assertTrue(result["verified"])
        self.assertEqual(result["after_findings"], 4)
        self.claim(dict(claim, passed=True))
        self.assertIn("decision", self.verify(1, ())["failed_checks"])

    def test_unresolved_conflicts_and_privacy(self):
        rows = [item("PRIVATE_ID", "train", text="PRIVATE_PROMPT", label="PRIVATE_LABEL"),
                item("beta", "train", text="private_prompt", label="other"),
                item("gamma", "test", label="third")]
        claim = self.prepare(rows, (), 1)
        self.assertTrue(claim["after"]["passed"])
        result = self.verify(1, ())
        self.assertTrue(result["verified"])
        self.assertEqual(result["unresolved"], 1)
        self.claim(dict(claim, passed=True, unresolved=[], PRIVATE_KEY="PRIVATE_PAYLOAD"))
        self.assertNotIn("PRIVATE", self.verify(1, (), human=True))
        self.assertNotIn("PRIVATE", json.dumps(self.verify(1, ())))
        self.evidence.write_text('{"PRIVATE_KEY":')
        self.assertNotIn("PRIVATE", self.verify(2, (), human=True))

    def test_strict_time_rejects_split_ties_even_when_audit_passes(self):
        rows = [item("a", "train", time="2025-01-01T00:00:00.000000001Z"),
                item("b", "test", time="2025-01-01T01:00:00.0000000010+01:00"),
                item("c", "test", time="2025-01-01T00:00:00.000000002Z")]
        self.prepare(rows)
        self.verify(0)
        self.assertTrue(guard.audit(rows)["passed"])
        write_rows(self.out, rows)
        failed = self.verify(1)["failed_checks"]
        self.assertIn("time", failed)
        self.assertIn("locks", failed)

    def test_group_and_near_locks(self):
        self.prepare()
        rows = guard.read(self.out)
        for i in (3, 4):
            modified = deepcopy(rows)
            modified[i]["split"] = "test"
            write_rows(self.out, modified)
            self.assertIn("locks", self.verify(1)["failed_checks"])
        write_rows(self.out, [dict(r, split="train") for r in rows])
        self.assertIn("splits", self.verify(1)["failed_checks"])

    def test_corrupt_unsupported_and_oversized_reports(self):
        report = self.prepare()
        for raw in (b"[]", b"\xff", b"{}{}", b'{"schema":1,"schema":1}', b'{"value":NaN}',
                    b"[" * 13 + b"]" * 13, b"[" + b"0," * 1000001 + b"1]",
                    json.dumps(dict(report, schema=True)).encode(),
                    json.dumps(dict(report, schema=2)).encode(),
                    json.dumps(report["before"]).encode()):
            self.evidence.write_bytes(raw)
            self.assertEqual(self.verify(2)["error"], "report")
        self.claim(report)
        with self.evidence.open("ab") as dst:
            dst.truncate(guard.MAX_REPORT_BYTES + 1)
        self.assertEqual(self.verify(2)["error"], "report")

    def test_near_only_lock_and_seed_binding(self):
        rows = [item("a", "train", text="abcdefgh"), item("b", "test", text="abcdefgi"),
                item("c", "test", text="other")]
        flags = ("--threshold", ".7", "--lock-near", "--seed", "17")
        self.prepare(rows, flags)
        self.verify(0, flags)
        self.assertIn("policy", self.verify(1, flags[:-1] + ("18",))["failed_checks"])
        write_rows(self.out, rows)
        self.assertIn("locks", self.verify(1, flags)["failed_checks"])

    def test_original_fingerprint_and_duplicate_ids(self):
        self.prepare()
        rows = guard.read(self.src)
        rows[0]["source"] = "modified"
        write_rows(self.src, rows)
        self.assertIn("before_sha256", self.verify(1)["failed_checks"])
        write_rows(self.src, rows + rows[:1])
        self.assertEqual(self.verify(2)["error"], "original")

    def test_infeasible_source_and_missing_inputs(self):
        self.prepare()
        write_rows(self.src, guard.read(ROOT / "examples" / "leaky.csv"))
        self.assertEqual(self.verify(2)["error"], "infeasible")
        self.src = self.folder / "PRIVATE_PATH"
        self.assertEqual(self.verify(2)["error"], "original")
        self.assertNotIn("PRIVATE", self.verify(2, human=True))


class GeneratedCases(unittest.TestCase):
    def test_independent_seeded_partitions_without_writing_a_plan(self):
        rng = random.Random(5011)
        for iteration in range(40):
            # Each three-row group has a unique two-vote winner. Rotate
            # winners across all splits so choosing every majority is feasible.
            rows, expected = [], {}
            for i in range(rng.randrange(3, 12)):
                winner = guard.SPLITS[i % 3]
                other = rng.choice([s for s in guard.SPLITS if s != winner])
                votes = [winner, winner, other]
                rng.shuffle(votes)
                for j, vote in enumerate(votes):
                    key = f"{i:02}{j}"
                    rows.append(item(key, vote, group=f"g{i}"))
                    expected[key] = winner
            candidate, claim = guard.repair(rows, seed=iteration)
            self.assertEqual({r["id"]: r["split"] for r in candidate}, expected)
            with patch.object(guard, "repair", side_effect=AssertionError), \
                    patch.object(guard, "write_candidate", side_effect=AssertionError):
                result = guard.verify_repair(rows, candidate, claim, .8, iteration, False, False)
                self.assertTrue(result["passed"])
                changed = [dict(r) for r in candidate]
                changed[0]["split"] = "test" if changed[0]["split"] != "test" else "train"
                bad = guard.verify_repair(rows, changed, claim, .8, iteration, False, False)
                self.assertFalse(bad["passed"])
                self.assertIn("locks", bad["failed_checks"])

    def test_report_limit_and_near_budget(self):
        with TemporaryDirectory() as folder:
            evidence = Path(folder) / "evidence.json"
            evidence.write_text('{"schema":1,"operation":"repair"}')
            with patch.object(guard, "MAX_REPORT_BYTES", evidence.stat().st_size):
                self.assertEqual(guard.read_report(evidence)["schema"], 1)
                evidence.write_text(evidence.read_text() + " ")
                with self.assertRaises(ValueError):
                    guard.read_report(evidence)
        rows = guard.read(ROOT / "examples" / "repairable.csv")
        candidate, claim = guard.repair(rows, lock_near=True, chronological=True)
        with patch.object(guard, "MAX_HITS", 0), self.assertRaisesRegex(ValueError, "budget"):
            guard.verify_repair(rows, candidate, claim, .8, 42, True, True)
