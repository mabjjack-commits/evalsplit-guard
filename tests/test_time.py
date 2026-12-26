"""Exact UTC ordering and validation, from parsing through CLI publication."""
from datetime import date, timedelta
from fractions import Fraction
import json
from pathlib import Path
import random
import subprocess
import sys
import tempfile
import unittest

import evalsplit_guard as guard

CLI = Path(__file__).resolve().parents[1] / "evalsplit_guard.py"
BASE = "2025-01-01T00:00:00"


class TimeContract(unittest.TestCase):
    def test_equivalent_input_forms_and_week_boundary(self):
        midnight = guard.instant(BASE + "Z")
        for stamp in (
            "2025-01-01T00:00Z", "2025-01-01T00+00", "20250101T000000Z",
            "2025-01-01t00:00:00.000000000-00:00", "2025-01-01 05:30:00+05:30",
            "20250101T054500+0545", "2025-W01-3T00:00Z", "2025W013T0000Z",
            "2024-12-31T23:30-00:30", "2025-01-01T23:59:59+23:59:59",
            "2024-12-31T00:00:01-23:59:59", "2025-01-01T00:00:00,1+00:00:00.10",
        ):
            with self.subTest(stamp=stamp):
                self.assertEqual(guard.instant(stamp), midnight)
        self.assertEqual(guard.instant("2025-W01T00Z"), guard.instant("2024-12-30T00Z"))
        self.assertEqual(guard.instant("2024-03-01T00:01:00+00:02"),
                         guard.instant("2024-02-29T23:59:00Z"))

    def test_arbitrary_precision_and_trailing_zeros(self):
        prefix = BASE + "."
        places = 256 - len(prefix) - 1
        smallest = prefix + "0" * (places - 1) + "1Z"
        self.assertLess(guard.instant(BASE + "Z"), guard.instant(smallest))
        self.assertLess(guard.instant(smallest), guard.instant(prefix + "000000001Z"))
        self.assertEqual(guard.instant(prefix + "12Z"), guard.instant(prefix + "12000000000Z"))
        self.assertLess(guard.instant(prefix + "999999999999999999999Z"),
                        guard.instant("2025-01-01T00:00:01Z"))
        with self.assertRaises(ValueError):
            guard.instant(smallest[:-1] + "0Z")

    def test_malformed_dates_clocks_and_offsets(self):
        invalid = [
            "2025-02-29T00Z", "0000-01-01T00Z", "2025-W54-2T00Z", "2025-W01-8T00Z",
            "2025-01-01T24:00Z", "2025-01-01T00:60Z", "2025-01-01T00:00:60Z",
            "2025-01-01T00.1Z", "2025-01-01T00:00,5Z", "2025-01-01T00:0000Z",
            "202501-01T00Z", "2025-01-01X00Z", "2025-01-01T０１Z",
            "0001-01-01T00:00+00:01", "9999-12-31T23:59:59.9-00:00:00.1",
        ]
        invalid.extend(BASE + suffix for suffix in (
            "", "Z ", ".Z", ".1.2Z", ".1e2Z", "Z+00", "+0", "+-01", "+24", "-24:00",
            "+00:60", "-00:60", "+0060", "-2360", "+01:70", "-11:00:60",
            "+00:00:60.25", "+000060", "+00:0001", "+0000:30", "+01:02.4", "+٠٠:٠١",
        ))
        for value in invalid:
            with self.subTest(value=value), self.assertRaises(ValueError):
                guard.instant(value)

    def test_supported_utc_year_bounds(self):
        self.assertEqual(guard.instant("0001-01-01T00Z"), guard.instant("0001-01-01T01+01"))
        self.assertGreater(guard.instant("9999-12-31T23:59:59.999999999Z"),
                           guard.instant("9999-12-31T23:59:59.999999998Z"))

    def test_generated_order_against_rational_arithmetic(self):
        # Vary local representation around midnight while keeping exact UTC
        # fractions independently for the oracle. Include true ties.
        rng = random.Random(7341)
        pairs = []
        epoch = date(2025, 1, 1)
        for _ in range(300):
            digits = rng.choice((1, 3, 6, 7, 9, 12, 37, 100))
            fraction = rng.randrange(10 ** digits)
            whole = rng.randrange(-2, 3)
            for _ in range(2):
                offset = rng.randint(-1439, 1439)
                days, seconds = divmod(whole + 60 * offset, 86400)
                day = epoch + timedelta(days=days)
                hours, remain = divmod(seconds, 3600)
                minutes, seconds = divmod(remain, 60)
                sign = "+" if offset >= 0 else "-"
                hh, mm = divmod(abs(offset), 60)
                value = (f"{day}T{hours:02}:{minutes:02}:{seconds:02}.{fraction:0{digits}d}"
                         f"{sign}{hh:02}:{mm:02}")
                pairs.append((whole + Fraction(fraction, 10 ** digits), guard.instant(value)))
        ordered = sorted(pairs)
        for (first, a), (second, b) in zip(ordered, ordered[1:]):
            self.assertEqual(first < second, a < b)
            self.assertEqual(first == second, a == b)


def row(key, split, time, group=None):
    return dict(id=key, text=key, group=group or key, split=split, time=time)


class TemporalCLI(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.src = Path(directory.name) / "input.jsonl"
        self.out = self.src.with_name("candidate.jsonl")

    def write(self, rows):
        self.src.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")

    def invoke(self, status, *args):
        proc = subprocess.run([sys.executable, str(CLI), *args, "--json"],
                              capture_output=True, text=True)
        self.assertEqual(proc.returncode, status, proc.stderr or proc.stdout)
        if status == 2:
            self.assertEqual(proc.stdout, "")
            self.assertFalse(self.out.exists())
            return proc.stderr
        return json.loads(proc.stdout)

    def test_nanosecond_inversion_and_strict_repair(self):
        rows = [row("a", "train", BASE + ".000000002Z"),
                row("b", "test", BASE + ".000000001Z")]
        self.write(rows)
        before = self.invoke(1, "audit", self.src)
        self.assertEqual(before["counts"], {"time_inversion": 1})
        self.assertEqual(before["samples"]["time_inversion"][0]["ids"], ["a", "b"])
        result = self.invoke(0, "repair", self.src, self.out, "--chronological")
        self.assertEqual(result["before"], before)
        self.assertEqual(result["after"], self.invoke(0, "audit", self.out))
        self.assertEqual(result["blocks"], 2)
        self.assertEqual(result["moved"], 2)
        self.assertEqual(guard.read(self.out), [dict(rows[0], split="test"),
                                                dict(rows[1], split="train")])

    def test_invalid_offset_rejected_for_all_commands(self):
        rows = [row("a", "train", "2025-01-01T01:00:00+00:60"),
                row("b", "test", BASE + "Z")]
        self.write(rows)
        self.assertIn("record 1", self.invoke(2, "audit", self.src))
        self.assertIn("record 1", self.invoke(2, "repair", self.src, self.out, "--chronological"))
        rows.append(row("c", "validation", "2025-01-02T00:00:00Z"))
        self.write([{k: v for k, v in r.items() if k != "split"} for r in rows])
        self.assertIn("record 1", self.invoke(2, "split", self.src, self.out))

    def test_utc_tie_allows_audit_but_blocks_strict_cut(self):
        self.write([row("a", "train", "2024-12-31T23:30:00.0000000010-00:30"),
                    row("b", "test", BASE + ".000000001Z")])
        self.invoke(0, "audit", self.src)
        self.assertIn("infeasible", self.invoke(2, "repair", self.src, self.out, "--chronological"))

    def test_fractional_extrema_drive_all_three_partition_pairs(self):
        # Interleaved component a..c also traps b. Just one nanosecond
        # separates this interval from d, which must stay independent.
        rows = [row(key, split, BASE + f".00000000{n}Z", group)
                for key, split, n, group in [
                    ("a", "test", 1, "span"), ("b", "validation", 2, "inner"),
                    ("c", "train", 3, "span"), ("d", "validation", 4, "next"),
                    ("e", "test", 5, "last")]]
        self.write(rows)
        before = self.invoke(1, "audit", self.src)
        self.assertEqual(before["counts"], {"group": 1, "time_inversion": 3})
        plan = self.invoke(0, "repair", self.src, self.out, "--chronological")
        self.assertEqual([r["block"] for r in plan["assignment"]], [0, 0, 0, 1, 2])
        self.assertEqual(plan["after"]["counts"], {})
