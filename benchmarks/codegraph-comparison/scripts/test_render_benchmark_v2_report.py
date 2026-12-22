"""Exercise both timing columns using synthetic v2 reports."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

RENDERER = Path(__file__).with_name("render_benchmark_v2_report.py")


class TimingTests(unittest.TestCase):
    def test_timing_coverage_in_both_tables(self):
        timed = {
            "status": "success", "seconds": 2,
            "score": {"found": 1, "total": 2},
            "usage": {"status": "available", "total_tokens": 42},
            "cost": {"status": "available", "amount": 0.25},
        }
        failed = {"status": "failed", "seconds": None}
        zero = {"status": "success", "seconds": 0}
        for results, expected in (
            ([], "unavailable（0/0）"),
            ([failed], "unavailable（0/1）"),
            ([zero], "0.00 秒"),
            ([timed, failed], "2.00 秒（1/2 可得）"),
            ([timed, zero], "2.00 秒"),
        ):
            with self.subTest(results=results):
                # Keep a repository row even when RepoBrain made no attempts.
                records = [self.record("codegraph", 1, zero)]
                records.extend(
                    self.record("repobrain", i, result)
                    for i, result in enumerate(results, 1)
                )
                lines = self.render(records)
                for prefix in ("| repobrain |", "| demo | repobrain |"):
                    (row,) = [line for line in lines if line.startswith(prefix)]
                    cells = row.rstrip("|").split(" | ")
                    self.assertEqual(cells[-3].strip(), expected)
                    if results == [timed, failed]:
                        self.assertIn("1/2（50.0%）", row)
                        self.assertIn("42（1/2 可得）", row)
                        self.assertIn("$0.250000（1/2 可得）", row)

    @staticmethod
    def record(product, repeat, result):
        return {
            "repository": "demo", "question_id": "q", "repeat": repeat,
            "product": product, "result": result,
        }

    @staticmethod
    def render(records):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "input.json"
            output = Path(tmp) / "report.md"
            payload = {"schema_version": 2, "run_id": "test", "records": records}
            source.write_text(json.dumps(payload), encoding="utf-8")
            subprocess.run([sys.executable, str(RENDERER), str(source), str(output)], check=True)
            return output.read_text(encoding="utf-8").splitlines()
