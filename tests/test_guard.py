import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import evalsplit_guard as guard

ROOT = Path(__file__).resolve().parents[1]
EX = ROOT / "examples"


def cli(*args):
    return subprocess.run([sys.executable, str(ROOT / "evalsplit_guard.py"), *args],
                          capture_output=True, text=True)


class Audit(unittest.TestCase):
    def test_unicode(self):
        self.assertEqual(guard.normalize(" Ａ\tStraße  "), "a strasse")

    def test_conflict_beyond_first_row(self):
        rows = [dict(id=str(i), split=s, text="abc", label=l)
                for i, (s, l) in enumerate([("train", "x"), ("test", "x"),
                                             ("test", "y")])]
        self.assertEqual(guard.audit(rows)["counts"], {"label_conflict": 1, "exact": 1})

    def test_timezones(self):
        rows = [dict(id="a", split="train", text="abc", time="2024-06-01T08:00:00+08:00"),
                dict(id="b", split="test", text="efg", time="2024-06-01T00:00:00Z")]
        self.assertTrue(guard.audit(rows)["passed"])
        with self.assertRaises(ValueError):
            guard.instant("2024-06-01T00:00:00")

    def test_near_boundary(self):
        rows = [dict(id="a", split="train", text="abcdefgh"),
                dict(id="b", split="test", text="abcdefgi")]
        self.assertEqual(guard.audit(rows, 5/7)["counts"], {"near": 1})
        self.assertTrue(guard.audit(rows, .72)["passed"])

    def test_near_order_and_work_across_thresholds(self):
        # Eight common trigrams, one rare trigram per suffix. Insertion order
        # differs from the lexical order required for witnesses and repair.
        rows = [dict(id=c, split="train", text="abcdefghij" + c) for c in "zbxaq"]
        rows.append(dict(id="last", split="test", text="abcdefghij"))
        for threshold, locks in [(0.8, 15), (0.81, 5)]:
            seen = []
            report = guard.audit(rows, threshold, on_near=lambda k, a, b, s: seen.append(b["id"]))
            self.assertEqual(report["work"], {"grams": 53, "posting_hits": 120})
            self.assertEqual(len(seen), locks)
            self.assertEqual(seen[-5:], list("abqxz"))
            self.assertEqual([item["ids"][1] for item in report["samples"]["near"]], seen[-5:])
        with patch.object(guard, "MAX_HITS", 120):
            self.assertTrue(guard.audit(rows, 1.0)["passed"])
        with patch.object(guard, "MAX_HITS", 119), self.assertRaises(guard.NearLimit):
            guard.audit(rows, 1.0)

    def test_limits(self):
        for limit in ("MAX_GRAMS", "MAX_HITS"):
            with patch.object(guard, limit, 0), self.assertRaises(ValueError):
                guard.audit(guard.read(EX / "leaky.csv"))

    def test_seed(self):
        rows = guard.read(EX / "tasks.jsonl", True)
        self.assertNotEqual(guard.assign(rows, 42), guard.assign(rows, 17))
        with self.assertRaises(ValueError):
            guard.assign(rows[:2], 1)


class EndToEnd(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "input.jsonl"

    def test_negative(self):
        result = cli("audit", EX / "leaky.csv", "--json")
        self.assertEqual(result.returncode, 1)
        report = json.loads(result.stdout)
        self.assertEqual(report["counts"], dict(near=1, group=1, exact=1, normalized=2,
                                               time_inversion=3, source_conflict=2,
                                               label_conflict=2))
        self.assertNotIn("lantern", result.stdout)
        self.assertEqual(cli("audit", EX / "leaky.csv", "--max-findings", "12").returncode, 0)

    def test_round_trip(self):
        self.path.write_bytes(b"".join(reversed((EX / "tasks.jsonl").read_bytes().splitlines(True))))
        out = self.path.with_name("assigned.jsonl")
        result = cli("split", self.path, out, "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        # Git can check out the fixture as CRLF. Keep the CLI bytes untouched.
        expected = (EX / "clean.jsonl").read_bytes().replace(b"\r\n", b"\n")
        self.assertEqual(out.read_bytes(), expected)
        again = cli("audit", out, "--json")
        self.assertEqual(again.returncode, 0)
        self.assertEqual(json.loads(result.stdout)["sha256"], json.loads(again.stdout)["sha256"])
        self.assertEqual(cli("split", self.path, out).returncode, 2)

    def test_rejected_assignment(self):
        self.path.write_text("".join(json.dumps(dict(id=g, group=g, text="clone")) + "\n"
                                     for g in "abc"))
        out = self.path.with_name("out.jsonl")
        self.assertEqual(cli("split", self.path, out).returncode, 1)
        self.assertEqual(cli("audit", out).returncode, 1)

    def test_bad_data(self):
        for data in ["", "[]", '{"id":"x","id":"a"}', "{", '{"id":5,"text":"x","split":"test"}',
                     (EX / "clean.jsonl").read_text(encoding="utf-8") * 2]:
            self.path.write_text(data, encoding="utf-8")
            self.assertEqual(cli("audit", self.path).returncode, 2)

    def test_partial_group(self):
        path = self.path.with_suffix(".csv")
        path.write_text("id,text,split,group\na,x,test,g\nb,y,train,\n")
        self.assertEqual(cli("audit", path).returncode, 2)


if __name__ == "__main__":
    unittest.main()
