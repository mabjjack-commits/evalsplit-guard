"""Run the public CLI from a different directory, without importing it."""
import codecs
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest


ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "evalsplit_guard.py"
EX = ROOT / "examples"
STRICT = ("--lock-near", "--chronological")


class PortableCLI(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name) / "flight 观测"
        self.work.mkdir()

    def cli(self, status, *args, capture=None):
        proc = subprocess.run([sys.executable, CLI, *args, "--json"], cwd=self.work,
                              capture_output=True, timeout=30)
        self.assertEqual(proc.returncode, status, (args, proc.stderr[:500]))
        self.assertNotIn(b"Traceback", proc.stderr)
        if status == 2 and args[0] != "verify-repair":
            self.assertEqual(proc.stdout, b"")
            self.assertTrue(proc.stderr)
            return
        self.assertEqual(proc.stderr, b"")
        if capture is not None:
            capture.write_bytes(proc.stdout)
        return json.loads(proc.stdout.decode("utf-8"))

    def snapshot(self):
        return {p.name: (p.stat().st_mtime_ns, p.read_bytes()) for p in self.work.iterdir()}

    def test_examples_and_split(self):
        self.assertEqual(self.cli(1, "audit", EX / "leaky.csv")["findings"], 12)
        clean = self.cli(0, "audit", EX / "clean.jsonl")
        name = "新 tasks.JSONL"
        report = self.cli(0, "split", EX / "tasks.jsonl", name, "--seed", "42")
        self.assertEqual(report["sha256"], clean["sha256"])
        self.assertEqual(self.cli(0, "audit", name), clean)
        before = self.snapshot()
        self.cli(2, "split", EX / "tasks.jsonl", name, "--seed", "17")
        self.assertEqual(self.snapshot(), before)

    def test_unicode_handoff_and_nanosecond_order(self):
        # A quoted CRLF is data, even when the record separators are LF.
        lines = [
            "id,text,split,group,time",
            'a雪,"cafe\u0301,\r\n雾",train,组一,2025-01-01T05:30:00.000000002+05:30',
            "b🌙,北极,test,组二,2024-12-31T20:00:00.000000001-04:00",
        ]
        original = self.work / "原始 data.CSV"
        candidate = self.work / "候选 data.jsonl"
        evidence = self.work / "交接 report.json"
        original.write_bytes(("\n".join(lines) + "\n").encode("utf-8"))
        audit = self.cli(1, "audit", original.name)
        self.assertEqual(audit["counts"], {"time_inversion": 1})
        original.write_bytes(("\r\n".join(lines) + "\r\n").encode("utf-8-sig"))
        report = self.cli(0, "repair", original.name, candidate.name, *STRICT, capture=evidence)
        self.assertEqual(report["before"], audit)
        self.assertEqual((report["moved"], report["from_train"]), (2, 1))
        raw = candidate.read_bytes()
        self.assertFalse(raw.startswith(codecs.BOM_UTF8))
        self.assertNotIn(b"\r", raw)
        self.assertTrue(raw.endswith(b"\n"))
        self.assertIn("b🌙".encode("utf-8"), raw)
        a, b = [json.loads(line) for line in raw.splitlines()]
        self.assertEqual((a["id"], a["text"], a["split"]), ("a雪", "cafe\u0301,\r\n雾", "test"))
        self.assertEqual((b["id"], b["split"]), ("b🌙", "train"))
        self.assertEqual(self.cli(0, "audit", candidate.name), report["after"])

        args = ("verify-repair", original.name, candidate.name, evidence.name, *STRICT)
        self.assertTrue(self.cli(0, *args)["passed"])

        # Transfer candidate and evidence as CRLF with BOM. Verification must
        # be read-only and must still catch changes inside a field.
        candidate.write_bytes(codecs.BOM_UTF8 + raw.replace(b"\n", b"\r\n"))
        encoded = json.dumps(report, ensure_ascii=False, indent=2).replace("\n", "\r\n")
        evidence.write_bytes(encoded.encode("utf-8-sig"))
        before = self.snapshot()
        self.assertTrue(self.cli(0, *args)["verified"])
        self.assertEqual(self.snapshot(), before)
        candidate.write_bytes(raw.replace(b"\\r\\n", b"\\n"))
        self.assertIn("fields", self.cli(1, *args)["failed_checks"])
        evidence.write_bytes(b"\xff")
        self.assertEqual(self.cli(2, *args)["error"], "report")

    def test_failure_paths_and_existing_links(self):
        src = self.work / "源 file.jsonl"
        src.write_bytes((EX / "clean.jsonl").read_bytes())
        alias = self.work / "副本.jsonl"
        # Create the alias on the runner's actual filesystem.
        os.link(src, alias)
        before = self.snapshot()
        for path in (src.name, alias.name, Path("missing") / "file.jsonl"):
            with self.subTest(output=path):
                self.cli(2, "repair", src.name, path)
                self.assertEqual(self.snapshot(), before)
        for data in (b"\xff", b"id,text,group,split,time\r\na,abc,g,train,2025-01-01T00:00:00+00:60\r\n"
                     b"b,xyz,h,test,2025-01-02T00:00:00Z\r\n"):
            (self.work / "bad.csv").write_bytes(data)
            before = self.snapshot()
            self.cli(2, "repair", "bad.csv", "new.jsonl")
            self.assertEqual(self.snapshot(), before)


if __name__ == "__main__":
    unittest.main()
