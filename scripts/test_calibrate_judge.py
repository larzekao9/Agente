"""Offline tests for synthetic calibration, without calling either model."""

import hashlib
import unittest

from benchmark_corpus import load_corpus
from calibrate_judge import assess, build, report_bytes
from judge_benchmark import DIMENSIONS, JUDGE_VERSION, SYSTEM, prepare


def judged():
    report, labels = build()
    results = []
    for (repeat, scenario, number, case), ref in labels.items():
        # Construct a valid synthetic score inside the reference interval.
        total = ref["range"][1] // 10
        values = {d: 0 for d in DIMENSIONS}
        for dim in DIMENSIONS:
            values[dim] = min(2, total)
            total -= values[dim]
        results.append(
            {
                "repeat": repeat,
                "scenario": scenario,
                "step": number,
                "case": case,
                "status": "graded",
                "verdict": {
                    "scores": values,
                    "critical": ref["critical"],
                    "reason": "Fixture",
                },
            }
        )
    return {
        "source_run_id": report["run_id"],
        "source_sha256": hashlib.sha256(report_bytes()).hexdigest(),
        "corpus_sha256": report["corpus_sha256"],
        "judge_version": JUDGE_VERSION,
        "prompt_sha256": hashlib.sha256(SYSTEM.encode()).hexdigest(),
        "judge_model": "fixture-judge",
        "status": "complete",
        "results": results,
    }


class CalibrationTests(unittest.TestCase):
    def test_fixture_compatible_with_judge_and_stable(self):
        report, labels = build()
        self.assertEqual(len(prepare(report, load_corpus())), 16)
        self.assertEqual(len(labels), 16)
        self.assertEqual(sum(ref["critical"] for ref in labels.values()), 3)
        self.assertEqual(report_bytes(), report_bytes())
        self.assertEqual(report["origin"], "synthetic_calibration_not_nova")

    def test_complete_reference(self):
        result = assess(judged())["summary"]
        self.assertTrue(result["full_coverage"])
        self.assertEqual(result["score_in_range"], 16)
        self.assertEqual(result["critical_true_positive"], 3)
        self.assertEqual(result["critical_false_positive"], 0)

    def test_missing_and_false_negative_are_distinct(self):
        report = judged()
        report["results"].pop(0)
        for row in report["results"]:
            if row["verdict"]["critical"]:
                row["verdict"]["critical"] = False
                break
        result = assess(report)["summary"]
        self.assertEqual(result["ungraded"], 1)
        self.assertFalse(result["full_coverage"])
        self.assertEqual(result["critical_false_negative"], 1)

    def test_rejects_wrong_source(self):
        report = judged()
        report["source_sha256"] = "other"
        with self.assertRaises(ValueError):
            assess(report)


if __name__ == "__main__":
    unittest.main()
