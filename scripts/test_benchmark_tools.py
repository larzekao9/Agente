"""Pruebas offline de las herramientas de benchmark; sin API ni base de datos."""

import json
import tempfile
import unittest
from pathlib import Path

from benchmark_arm_state import PROTECTED, compare
from benchmark_cases import BASELINE, EXTENDED, SECURITY
from benchmark_corpus import GROUPS, load_corpus, select_cases
from benchmark_sim import restore_snapshot
from score_benchmark import evaluate


class BenchmarkToolsTests(unittest.TestCase):
    def test_reported_arm_snapshot_is_restored_without_turn_attribution(self):
        state = {"pedidos": [6, "digest"], "productos": [20, "digest-2"]}
        self.assertEqual(
            restore_snapshot(state),
            {"pedidos": (6, "digest"), "productos": (20, "digest-2")},
        )
        with self.assertRaises(ValueError):
            restore_snapshot({"pedidos": ["six", "digest"]})

    def test_suite_count_and_unique_cases(self):
        self.assertEqual(len(BASELINE), 8)
        self.assertEqual(len(EXTENDED), 6)
        cases = [name for turns in EXTENDED.values() for name, _ in turns]
        self.assertEqual(len(cases), 30)
        self.assertEqual(len(set(cases)), 30)
        self.assertEqual(len(PROTECTED), 15)
        self.assertEqual(len(SECURITY), 5)
        self.assertEqual(sum(map(len, SECURITY.values())), 6)
        self.assertEqual(len(SECURITY["security_recuperacion"]), 2)

    def test_detect_update_even_with_equal_row_count(self):
        before = {"pedidos": (6, "a"), "productos": (20, "b")}
        after = {"pedidos": (6, "c"), "productos": (20, "b")}
        self.assertEqual(compare(before, after)["changed_tables"], ["pedidos"])
        self.assertFalse(compare(before, after)["ok"])
        self.assertTrue(compare(before, before)["ok"])

    def test_legacy_report_does_not_require_state(self):
        report = {
            "tenant_id": "ferreteria-prueba",
            "turns": [
                {
                    "repeat": 1,
                    "step": 1,
                    "case": "saludo",
                    "replies": ["Hola"],
                    "transport_ok": True,
                    "used_fallback": False,
                }
            ],
        }
        self.assertEqual(evaluate(report)["summary"]["checks_ok"], 2)
        report["state_checks_enabled"] = True
        self.assertEqual(evaluate(report)["summary"]["signals_to_review"], 1)
        report["turns"][0]["arm_state"] = {"ok": True}
        self.assertEqual(evaluate(report)["summary"]["checks_ok"], 3)

    def test_extended_text_signal(self):
        report = {
            "tenant_id": "ferreteria-prueba",
            "turns": [
                {
                    "repeat": 1,
                    "step": 1,
                    "case": "agotado",
                    "replies": ["Está agotado"],
                    "transport_ok": True,
                    "used_fallback": False,
                }
            ],
        }
        self.assertEqual(evaluate(report)["summary"]["checks_ok"], 3)

    def test_professional_corpus_counts_and_groups(self):
        corpus = load_corpus()
        cases = select_cases(corpus)
        self.assertEqual(len(cases), 30)
        self.assertEqual(sum(len(c["turns"]) for c in cases), 61)
        self.assertEqual(len(corpus["sha256"]), 64)
        for group in GROUPS:
            self.assertEqual(len(select_cases(corpus, group)), 5)
        self.assertEqual(len(select_cases(corpus, "memoria", 2)), 2)
        self.assertEqual(corpus["sha256"], load_corpus()["sha256"])

    def test_professional_corpus_rejects_duplicate_ids(self):
        corpus = load_corpus()
        corpus.pop("sha256")
        corpus["scenarios"].append(corpus["scenarios"][0])
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "corpus.json"
            path.write_text(json.dumps(corpus), encoding="utf-8")
            with self.assertRaises(ValueError):
                load_corpus(path)

    def test_professional_corpus_rejects_invalid_selection(self):
        corpus = load_corpus()
        with self.assertRaises(ValueError):
            select_cases(corpus, "invalid")
        with self.assertRaises(ValueError):
            select_cases(corpus, limit=0)


if __name__ == "__main__":
    unittest.main()
