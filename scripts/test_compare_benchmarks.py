"""Offline tests for matched benchmark comparisons."""

import copy
import unittest

from compare_benchmarks import compare
from judge_benchmark import DIMENSIONS


def fixture():
    return {
        "status": "complete",
        "source_status": "complete",
        "source_run_id": "run-a",
        "source_sha256": "source-a",
        "judge_model": "judge-a",
        "judge_version": "semantic-v1",
        "prompt_sha256": "prompt-a",
        "corpus_sha256": "corpus-a",
        "expected_turns": 2,
        "recorded_turns": 2,
        "selected_turns": 2,
        "results": [
            {
                "repeat": 1,
                "scenario": "s",
                "case": f"turn_{n}",
                "step": n,
                "group": "ventas",
                "status": "graded",
                "verdict": {
                    "scores": {d: 2 for d in DIMENSIONS},
                    "critical": False,
                    "reason": "Correcta",
                },
            }
            for n in (1, 2)
        ],
    }


class ComparisonTests(unittest.TestCase):
    def test_paired_comparison_and_critical_disagreement(self):
        a = fixture()
        b = copy.deepcopy(a)
        b["judge_model"] = "judge-b"
        b["results"][0]["verdict"]["scores"]["facts"] = 0
        b["results"][0]["verdict"]["critical"] = True
        b["results"].reverse()
        out = compare(a, b, "judges")
        self.assertTrue(out["complete_matched_coverage"])
        self.assertEqual(out["summary"]["mean_delta_pp"], -10)
        self.assertEqual(out["summary"]["critical_disagreements"], 1)
        self.assertEqual(out["dimensions"]["facts"]["exact_agreement_percent"], 50)

    def test_missing_turns_are_not_zero_scores(self):
        a = fixture()
        b = copy.deepcopy(a)
        b["results"].pop()
        b["status"] = "partial"
        out = compare(a, b, "judges")
        self.assertFalse(out["complete_matched_coverage"])
        self.assertEqual(out["summary"]["paired_graded"], 1)
        self.assertEqual(out["summary"]["unpaired_or_ungraded"], 1)
        self.assertEqual(out["summary"]["right_mean_percent"], 100)

    def test_incomplete_source_is_not_full_coverage(self):
        a = fixture()
        b = copy.deepcopy(a)
        b["source_status"] = "partial"
        self.assertFalse(compare(a, b, "judges")["complete_matched_coverage"])

    def test_judge_comparison_rejects_different_source(self):
        a = fixture()
        b = copy.deepcopy(a)
        b["source_sha256"] = "changed"
        with self.assertRaises(ValueError):
            compare(a, b, "judges")

    def test_run_comparison_requires_same_judge_and_prompt(self):
        a = fixture()
        b = copy.deepcopy(a)
        b["source_run_id"] = "run-b"
        b["source_sha256"] = "source-b"
        self.assertTrue(compare(a, b, "runs")["complete_matched_coverage"])
        b["judge_model"] = "judge-b"
        with self.assertRaises(ValueError):
            compare(a, b, "runs")
        b["judge_model"] = "judge-a"
        b["prompt_sha256"] = "other"
        with self.assertRaises(ValueError):
            compare(a, b, "runs")

    def test_duplicate_turn_rejected(self):
        a = fixture()
        b = copy.deepcopy(a)
        b["results"].append(b["results"][0])
        with self.assertRaises(ValueError):
            compare(a, b, "judges")

    def test_runs_reject_synthetic_calibration(self):
        a = fixture()
        b = copy.deepcopy(a)
        b["source_run_id"] = "calibration-v1"
        b["source_sha256"] = "synthetic"
        with self.assertRaises(ValueError):
            compare(a, b, "runs")

    def test_v2_run_comparison_requires_identical_effective_configuration_and_fixture(self):
        a = fixture()
        b = copy.deepcopy(a)
        for report in (a, b):
            report["source_report_version"] = 2
            report["source_agent_config_sha256"] = "models-config"
            report["source_arm_commit"] = "arm-commit"
            report["source_fixture_sha256"] = "fixture"
            report["source_rubric_sha256"] = "rubric"
        b["source_run_id"] = "run-b"
        b["source_sha256"] = "source-b"
        self.assertTrue(compare(a, b, "runs")["complete_matched_coverage"])
        b["source_fixture_sha256"] = "different"
        with self.assertRaises(ValueError):
            compare(a, b, "runs")

    def test_v2_run_comparison_rejects_mixing_with_legacy_reports(self):
        a = fixture()
        b = copy.deepcopy(a)
        b["source_run_id"] = "run-b"
        b["source_sha256"] = "source-b"
        a["source_report_version"] = 2
        with self.assertRaises(ValueError):
            compare(a, b, "runs")


if __name__ == "__main__":
    unittest.main()
