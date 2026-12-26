"""CLI policy values must be explicit, unique and reproducible in schema 1."""
from fractions import Fraction
import json
from pathlib import Path
import random
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

import evalsplit_guard as guard

ROOT = Path(__file__).resolve().parents[1]
CLEAN = ROOT / "examples" / "clean.jsonl"
TASKS = ROOT / "examples" / "tasks.jsonl"


class ThresholdContract(unittest.TestCase):
    def test_round_trip_boundaries(self):
        for token in (".8", "+0.800", "8e-1", "0.08E+1", "1", "1.", "1.0000", "5e-324",
                      "0.9999999999999999", "0.8000000000000002", ".8" + "0" * 254):
            with self.subTest(token=token):
                number = guard.parse_threshold(token)
                self.assertEqual(Fraction(token), Fraction(json.dumps(number)))

    def test_reject_range_loss_and_ambiguous_spellings(self):
        for token in ("0", "-0", "-.1", "1.0000000000000001", "0.99999999999999999",
                      "0.80000000000000001", "1e-324", "4e-324", "1e-99999999999999999999",
                      "1e99999999999999999999", "1e309", "nan", "Inf", ".", "0.8 ",
                      " 0.8", "０.８", ".8_0", ".8" + "0" * 255):
            with self.subTest(token=token), self.assertRaises(ValueError):
                guard.parse_threshold(token)

    def test_rational_oracle(self):
        # Check the documented decimal-to-report round trip with an independent
        # exact rational representation, including values near the endpoints.
        rng = random.Random(1138)
        for _ in range(512):
            digits = rng.randrange(1, 40)
            base = rng.choice((0, 10 ** digits, 8 * 10 ** (digits - 1)))
            token = f"{base + rng.randrange(-100, 101)}e-{digits}"
            ratio = Fraction(token)
            allowed = 0 < ratio <= 1 and Fraction(json.dumps(float(ratio))) == ratio
            with self.subTest(token=token):
                if allowed:
                    self.assertEqual(guard.parse_threshold(token), float(ratio))
                else:
                    with self.assertRaises(ValueError):
                        guard.parse_threshold(token)


class CommandPolicy(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.dir = Path(folder.name)
        self.out = self.dir / "out.jsonl"
        self.report = self.dir / "report.json"
        self.near = self.dir / "near.csv"
        self.near.write_text("id,text,split,group\na,abcdefghijkl,train,x\n"
                             "b,abcdefghijkm,test,y\n", encoding="utf-8")

    def cli(self, code, *args):
        proc = subprocess.run([sys.executable, ROOT / "evalsplit_guard.py", *args],
                              capture_output=True, text=True)
        self.assertEqual(proc.returncode, code, (args, proc.stdout[:300], proc.stderr))
        self.assertNotIn("Traceback", proc.stderr)
        return proc.stdout

    def prepare(self, threshold="1"):
        output = self.cli(0, "repair", CLEAN, self.out, "--threshold", threshold, "--json")
        self.report.write_text(output, encoding="utf-8")
        return output

    def test_cli_rounding_on_all_commands(self):
        self.prepare()
        self.cli(0, "verify-repair", CLEAN, self.out, self.report, "--threshold=1.0000")
        unused = self.dir / "unused.jsonl"
        for token in ("1.0000000000000001", "0.99999999999999999", "8.0000000000000001e-1"):
            for command in (("audit", CLEAN), ("split", TASKS, unused),
                            ("repair", CLEAN, unused), ("verify-repair", CLEAN, self.out, self.report)):
                with self.subTest(token=token, verb=command[0]):
                    output = self.cli(2, *command, "--threshold", token, "--json")
                    if command[0] == "verify-repair":
                        self.assertEqual(json.loads(output)["error"], "policy")
                    self.assertFalse(unused.exists())

    def test_threshold_and_budget_cannot_hide_a_real_finding(self):
        # Ten trigrams each, nine shared. The clean and rejected cases differ
        # by policy alone, so accepting a second flag would bypass the gate.
        self.cli(1, "audit", self.near, "--threshold", ".8")
        self.cli(0, "audit", self.near, "--threshold=1")
        self.cli(0, "audit", self.near, "--max-findings", "1")
        self.cli(2, "audit", "--threshold", "0.8", self.near, "--threshold=1")
        self.cli(2, "audit", "--max-findings=0", self.near, "--max-findings", "1")

    def test_duplicates_and_prefixes_across_all_commands(self):
        self.prepare(".8")
        unused = self.dir / "unused.jsonl"
        for verb, paths, options in (
            ("audit", [CLEAN], ["threshold", "max-findings"]),
            ("split", [TASKS, unused], ["threshold", "seed", "max-findings"]),
            ("repair", [CLEAN, unused], ["threshold", "seed"]),
            ("verify-repair", [CLEAN, self.out, self.report], ["threshold", "seed"]),
        ):
            for option in options:
                flag = "--" + option
                value = {"threshold": ".8", "max-findings": "0", "seed": "42"}[option]
                with self.subTest(verb=verb, option=option):
                    self.cli(2, verb, f"{flag}=1", *paths, flag, value)
                    self.cli(2, verb, flag, value, *paths, f"{flag}={value}")
                    self.cli(2, verb, *paths, flag[:4], value)
                    self.cli(2, verb, *paths, flag, value, f"{flag[:4]}=1")
                    self.assertFalse(unused.exists())

    def test_switches_and_explicit_default_seed(self):
        self.cli(2, "audit", CLEAN, "--json", "--json")
        for flag in ("--lock-near", "--chronological"):
            self.cli(2, "repair", ROOT / "examples" / "repairable.csv", self.out, flag, flag)
        for args in (("--seed=42", "--chronological"), ("--chronological", "--seed", "42")):
            self.cli(2, "repair", ROOT / "examples" / "repairable.csv", self.out, "--lock-near", *args)
        self.assertFalse(self.out.exists())

    def test_report_thresholds_and_nested_duplicate_keys(self):
        raw = self.prepare(".8")
        for section in ("policy", "before", "after"):
            for token in ("1.0000000000000001", "0.80000000000000001", "0", "true"):
                with self.subTest(section=section, token=token):
                    obj = json.loads(raw)
                    obj[section]["threshold"] = "PLACEHOLDER"
                    self.report.write_text(json.dumps(obj).replace('"PLACEHOLDER"', token))
                    result = json.loads(self.cli(1, "verify-repair", CLEAN, self.out, self.report, "--json"))
                    self.assertIn("thresholds", result["failed_checks"])
        for key in ("threshold", "seed", "max_findings"):
            prefix = f'"{key}":'
            self.assertIn(prefix, raw)
            self.report.write_text(raw.replace(prefix, prefix + "1," + prefix, 1))
            result = json.loads(self.cli(2, "verify-repair", CLEAN, self.out, self.report, "--json"))
            self.assertEqual(result["error"], "report")
