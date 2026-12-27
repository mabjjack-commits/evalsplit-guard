"""Real CLI handoffs plus an independent all-pairs oracle on tiny datasets."""
import hashlib
from itertools import combinations
import json
import os
from pathlib import Path
import random
import subprocess
import sys
from tempfile import TemporaryDirectory
import unicodedata
import unittest
from unittest.mock import patch

import compare_leaks as delta
import evalsplit_guard as guard


ROOT = Path(__file__).resolve().parents[1]
EX = ROOT / "examples" / "incremental"
BASE = EX / "reviewed.csv"


def oracle(rows, threshold):
    """Test data uses only UTC on the same day with nine fractional digits."""
    result = set()
    order = ["train", "validation", "test"]

    def norm(text):
        return " ".join(unicodedata.normalize("NFKC", text).casefold().split())

    def grams(text):
        return {text[i:i + 3] for i in range(len(text) - 2)}

    for a, b in combinations(rows, 2):
        if a["split"] == b["split"]:
            continue
        first, last = sorted((a, b), key=lambda row: order.index(row["split"]))
        kinds = []
        if first["time"] > last["time"]:
            kinds.append("time_inversion")
        if a["group"] == b["group"]:
            kinds.append("group")
        x, y = norm(a["text"]), norm(b["text"])
        if x == y:
            kinds.append("exact" if a["text"] == b["text"] else "normalized")
            for key in ("label", "source"):
                if a[key] != b[key]:
                    kinds.append(key + "_conflict")
        elif min(len(x), len(y)) >= 8:
            if len(grams(x) & grams(y)) / len(grams(x) | grams(y)) >= threshold:
                kinds.append("near")
        for kind in kinds:
            result.add((kind, *sorted((a["id"], b["id"]))))
    return result


class PairEvidence(unittest.TestCase):
    def test_all_rules_against_independent_oracle(self):
        rng = random.Random(1703)
        seen = set()
        for _ in range(150):
            rows = [dict(id=f"row-{i:02}", split=("test", "validation", "train")[i % 3],
                         group=str(rng.randrange(6)), label=rng.choice("xyz"), source=rng.choice("ab"),
                         time=f"2025-01-01T00:00:00.{rng.randrange(10):09}Z",
                         text=rng.choice(("Ａ bc", "a  BC", "abcdefgh", "abcdefgi",
                                          "ABCDEFGH", "abcdefghijk", "solo")))
                    for i in range(rng.randrange(3, 20))]
            threshold = rng.choice((.55, 5 / 7, .8, 1.0))
            summary, pairs = delta.scan(rows, threshold)
            self.assertEqual(pairs, oracle(rows, threshold))
            self.assertEqual(summary["passed"], not pairs)
            seen.update(kind for kind, _, _ in pairs)
        self.assertEqual(seen, {"exact", "normalized", "group", "label_conflict",
                                "source_conflict", "near", "time_inversion"})

    def test_pair_limit_inclusive(self):
        rows = guard.read(BASE)
        with patch.object(delta, "PAIR_LIMIT", 5):
            self.assertEqual(len(delta.scan(rows, .8)[1]), 5)
        with patch.object(delta, "PAIR_LIMIT", 4), self.assertRaisesRegex(delta.Incomplete, "pair_limit"):
            delta.scan(rows, .8)


class ComparisonCLI(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name) / "lab 样本"
        self.folder.mkdir()
        self.path = self.folder / "input file.JSONL"

    def write(self, rows):
        text = "".join(json.dumps(r, ensure_ascii=False) + "\r\n" for r in rows)
        self.path.write_bytes(text.encode("utf-8-sig"))

    def run_cli(self, code, *args, script="compare_leaks.py", seed=1, usage=False):
        proc = subprocess.run([sys.executable, ROOT / script, *args], cwd=self.folder,
                              env=dict(os.environ, PYTHONHASHSEED=str(seed)), capture_output=True)
        self.assertEqual(proc.returncode, code, (proc.stdout[:300], proc.stderr[:300]))
        self.assertNotIn(b"Traceback", proc.stderr)
        if usage:
            self.assertEqual(proc.stdout, b"")
            return
        self.assertEqual(proc.stderr, b"")
        report = json.loads(proc.stdout)
        if script == "compare_leaks.py":
            self.assertIs(report["gate_passed"], code == 0)
        return report

    def pin(self, path=BASE):
        return self.run_cli(1, path, path)["review_sha256"]

    def test_review_digest_can_be_checked_from_private_evidence(self):
        report = self.run_cli(1, BASE, BASE, "--show-ids")
        payload = [report["contract"], report["baseline"], report["pairs"]["historical"]]
        data = json.dumps(payload, separators=(",", ":"), sort_keys=True, ensure_ascii=False)
        self.assertEqual(hashlib.sha256(data.encode("utf-8")).hexdigest(), report["review_sha256"])
        pin = report["review_sha256"]
        self.assertEqual(self.run_cli(2, BASE, BASE, "--allow-existing", report["baseline"]["sha256"])
                         ["error"], "review_mismatch")
        self.assertEqual(self.run_cli(2, "--allow-existing=" + pin, "--", BASE, "--help")
                         ["error"], "current")

    def test_new_conflict_and_edited_historical_pair_both_block(self):
        rows = [dict(id="a", split="train", text="ice", label="x", source="A"),
                dict(id="b", split="test", text="ice", label="x", source="A")]
        self.write(rows)
        prior = self.folder / "old.jsonl"
        prior.write_bytes(self.path.read_bytes())
        self.write([rows[0], dict(rows[1], label="y", source="B")])
        report = self.run_cli(1, prior, self.path, "--allow-existing", self.pin(prior))
        self.assertEqual(report["pair_counts"]["changed"], {"exact": 1})
        self.assertEqual(report["pair_counts"]["introduced"], {"label_conflict": 1, "source_conflict": 1})
        self.assertEqual(report["new_or_changed"], 3)

    def test_explicit_review_never_changes_strict_result(self):
        partial = EX / "partial.csv"
        report = self.run_cli(1, BASE, partial)
        self.assertEqual(report["gate"], "strict")
        self.assertEqual(report["pair_counts"]["resolved"], {"group": 1})
        self.assertEqual(report["pair_counts"]["historical"], {"exact": 2, "group": 2})
        pin = self.pin()
        approved = self.run_cli(0, BASE, partial, "--allow-existing", pin)
        self.assertEqual(approved["gate"], "no-new")
        self.assertFalse(approved["strict_passed"])
        self.assertFalse(approved["current"]["passed"])
        self.assertEqual(approved["new_or_changed"], 0)
        clean = self.run_cli(0, BASE, EX / "clean.csv")
        self.assertTrue(clean["strict_passed"])
        self.assertEqual(clean["current_pairs"], 0)
        self.assertEqual(clean["pair_counts"]["resolved"], {"exact": 2, "group": 3})
        # Reusing the old snapshot can hide a reintroduction. Ratchet after review.
        self.assertEqual(self.run_cli(1, partial, BASE, "--allow-existing", self.pin(partial))
                         ["new_or_changed"], 1)

    def test_equal_counts_and_samples_can_hide_renamed_members(self):
        changed = EX / "renamed.csv"
        reports = [self.run_cli(0, "audit", p, "--max-findings", "3", "--json",
                                script="evalsplit_guard.py") for p in (BASE, changed)]
        for key in ("counts", "samples"):
            self.assertEqual(reports[0][key], reports[1][key])
        result = self.run_cli(1, BASE, changed, "--allow-existing", self.pin(), "--show-ids")
        self.assertEqual(result["baseline_pairs"], result["current_pairs"])
        self.assertEqual(result["new_or_changed"], 2)
        self.assertEqual((result["ids_added"], result["ids_removed"]), (1, 1))
        self.assertEqual(result["pairs"]["resolved"], [])
        ids = result["ids"]
        actual = [(k, ids[i], ids[j]) for k, i, j in result["pairs"]["introduced"]]
        self.assertEqual(actual, [("exact", "b", "zz"), ("group", "b", "zz")])
        self.assertEqual(result["pair_counts"]["retired"], {"exact": 1, "group": 1})

    def test_changes_beyond_five_sample_groups_and_cluster_growth(self):
        rows = [dict(id=f"{i}-{s}", text=f"t{i}", group=f"g{i}", split=s)
                for i in range(9) for s in ("train", "test")]
        self.write(rows)
        before = self.path.with_name("snapshot.jsonl")
        before.write_bytes(self.path.read_bytes())
        rows[-1]["id"] = "renamed"
        rows.append(dict(rows[0], id="growth"))
        self.write(rows)
        result = self.run_cli(1, before, self.path, "--allow-existing", self.pin(before))
        self.assertEqual(result["pair_counts"]["historical"], {"exact": 8, "group": 8})
        self.assertEqual(result["pair_counts"]["introduced"], {"exact": 2, "group": 2})
        self.assertEqual(result["new_or_changed"], 4)
        self.assertEqual(result["baseline"]["counts"], result["current"]["counts"])

    def test_stable_ids_cannot_cover_rewritten_records(self):
        rows = guard.read(BASE)
        self.write([dict(r, text="New job") if r["id"] == "d" else r for r in rows])
        result = self.run_cli(1, BASE, self.path, "--allow-existing", self.pin())
        self.assertEqual(result["pair_counts"]["changed"], {"group": 1})
        self.assertEqual(result["new_or_changed"], 1)
        self.assertEqual(result["ids_modified"], 1)
        self.assertNotIn("pairs", result)
        self.assertNotIn("ids", result)
        self.assertNotIn("New job", json.dumps(result))

    def test_time_interior_and_near_membership(self):
        rows = [dict(id="PRIVATE_A", text="ABCDEFGHIJKL", split="train", time="2025-01-01T00:00:00.000000003Z"),
                dict(id="PRIVATE_B", text="abcdefghijkm", split="test", time="2025-01-01T05:30:00.000000001+05:30")]
        self.write(rows)
        prior = self.folder / "prior.jsonl"
        prior.write_bytes(self.path.read_bytes())
        self.write(rows + [dict(rows[0], id="PRIVATE_C", time="2025-01-01T00:00:00.000000002Z")])
        result = self.run_cli(1, prior, self.path, "--allow-existing", self.pin(prior))
        self.assertEqual(result["pair_counts"]["introduced"], {"time_inversion": 1, "near": 1})
        self.assertEqual(result["pair_counts"]["historical"], result["pair_counts"]["introduced"])
        self.assertNotIn("PRIVATE", json.dumps(result))
        self.assertNotIn("ABCDEFGHIJKL", json.dumps(result))

    def test_pin_binds_policy_and_entire_snapshot_but_not_line_endings(self):
        pin = self.pin()
        rows = guard.read(BASE)
        self.write(reversed(rows))
        before = self.path.read_bytes()
        args = (self.path, BASE, "--allow-existing=" + pin, "--show-ids", "--threshold=8e-1")
        self.assertEqual(self.run_cli(0, *args), self.run_cli(0, *args, seed=999))
        self.assertEqual(before, self.path.read_bytes())
        for flags in (["--threshold=.9", "--allow-existing", pin], ["--allow-existing", ""],
                      ["--allow-existing", "0" * 64]):
            self.assertEqual(self.run_cli(2, BASE, BASE, *flags)["error"], "review_mismatch")
        self.write(rows + [dict(id="fresh", split="train", text="ok", group="unused")])
        self.assertEqual(self.run_cli(2, *args)["error"], "review_mismatch")

    def test_fail_closed(self):
        rows = guard.read(BASE)
        for invalid in (rows + rows[:1], [], [dict(r, time="2025-01-01T00:00:00+00:60") for r in rows]):
            self.write(invalid)
            self.assertEqual(self.run_cli(2, BASE, self.path)["error"], "current")
        for drift in ([{k: v for k, v in r.items() if k != "group"} for r in rows],
                      [dict(rows[0], split="validation")] + rows[1:]):
            self.write(drift)
            self.assertEqual(self.run_cli(2, BASE, self.path)["error"], "coverage_changed")
        self.assertEqual(self.run_cli(2, BASE, BASE, "--threshold=1.0000000000000001")["error"], "threshold")
        for flags in (["--allow-ex", self.pin()], ["--show-ids", "--show-ids"],
                      ["--threshold=.8", "--threshold", "1"], ["--allow-existing", "x", "--allow-existing=y"]):
            self.run_cli(2, BASE, BASE, *flags, usage=True)
        self.write(dict(id=str(i), text="copy", group="g", split=("train", "test")[i % 2])
                   for i in range(700))
        self.assertEqual(self.run_cli(2, BASE, self.path)["error"], "pair_limit")
        self.write(dict(id=str(i), text=f"xyz{i:05}", group=str(i), split=("train", "test")[i % 2])
                   for i in range(2500))
        self.assertEqual(self.run_cli(2, BASE, self.path, "--threshold=1")["error"], "near_budget")
