"""Offline tests for the concurrency and durability primitives."""

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

from benchmark_engine import (
    atomic_write_json,
    performance_metrics,
    resumable_rows,
    run_ordered_workers,
    validate_ollama_endpoint,
    validate_payment_budget,
    validate_workers,
    within_token_budget,
)


class BenchmarkEngineTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_concurrency_preserves_result_order_and_conversation_turn_order(
        self,
    ) -> None:
        started: set[str] = set()
        barrier = asyncio.Event()
        sequence: dict[str, list[int]] = {}

        async def conversation(item: tuple[str, float]) -> str:
            name, delay = item
            started.add(name)
            if len(started) == 2:
                barrier.set()
            await barrier.wait()
            for step in (1, 2, 3):
                sequence.setdefault(name, []).append(step)
                await asyncio.sleep(delay)
            return name

        result = await run_ordered_workers([("slow", 0.002), ("fast", 0)], 2, conversation)
        self.assertEqual(result, ["slow", "fast"])
        self.assertEqual(sequence, {"slow": [1, 2, 3], "fast": [1, 2, 3]})

    async def test_worker_failure_is_visible_and_cancels_the_batch(self) -> None:
        finished: list[int] = []

        async def operation(item: int) -> int:
            if item == 1:
                raise RuntimeError("simulated worker failure")
            await asyncio.sleep(0.01)
            finished.append(item)
            return item

        with self.assertRaises(ExceptionGroup):
            await run_ordered_workers([0, 1, 2], 2, operation)

    async def test_cancellation_keeps_in_flight_work_for_ambiguous_recovery(self) -> None:
        entered = asyncio.Event()

        async def operation(_item: int) -> int:
            entered.set()
            await asyncio.Event().wait()
            return 1

        task = asyncio.create_task(run_ordered_workers([1, 2], 2, operation))
        await entered.wait()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        report = {
            "run_id": "run-1",
            "profile": "s2-final-ollama",
            "corpus_sha256": "corpus",
            "rubric_sha256": "rubric",
            "runtime_sha256": "runtime",
            "fixture_sha256": "fixture",
            "sandbox_arm_commit": "arm",
            "turns": [],
            "in_flight": [
                {
                    "repeat": 1,
                    "scenario": "case",
                    "step": 1,
                    "chat_id": "sim_12025550100",
                    "idempotency_key": "bench-run-1",
                }
            ],
        }
        rows, ambiguous = resumable_rows(report, report)
        self.assertEqual(rows, {})
        self.assertEqual(ambiguous, {(1, "case")})


class BenchmarkEnginePersistenceTests(unittest.TestCase):
    def test_atomic_json_replaces_valid_document_without_temp_files(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "report.json"
            atomic_write_json(target, {"turns": [1]})
            atomic_write_json(target, {"turns": [1, 2]})
            self.assertEqual(json.loads(target.read_text(encoding="utf-8")), {"turns": [1, 2]})
            self.assertEqual(list(Path(directory).iterdir()), [target])

    def test_resume_reuses_only_unique_confirmed_rows_and_rejects_incompatible_manifest(
        self,
    ) -> None:
        identity = {
            "run_id": "run-1",
            "profile": "s2-final-ollama",
            "corpus_sha256": "corpus",
            "rubric_sha256": "rubric",
            "runtime_sha256": "runtime",
            "fixture_sha256": "fixture",
            "sandbox_arm_commit": "arm",
        }
        row = {
            "repeat": 1,
            "scenario": "case",
            "step": 1,
            "record_status": "recorded",
            "transport_ok": True,
            "wall_ms": 12,
            "input": "fixture",
            "replies": ["synthetic"],
            "prompt_tokens": 2,
            "completion_tokens": 1,
            "status": "processed",
        }
        report: dict[str, Any] = {**identity, "turns": [row], "in_flight": []}
        rows, ambiguous = resumable_rows(report, identity)
        self.assertEqual(rows[(1, "case", 1)], row)
        self.assertEqual(ambiguous, set())
        report["turns"].append(row)
        with self.assertRaises(ValueError):
            resumable_rows(report, identity)
        report["turns"] = [row]
        with self.assertRaises(ValueError):
            resumable_rows(report, {**identity, "profile": "other"})

    def test_local_endpoint_and_worker_allowlists(self) -> None:
        self.assertEqual(
            validate_ollama_endpoint("http://127.0.0.1:11434/"),
            "http://127.0.0.1:11434",
        )
        for endpoint in (
            "https://127.0.0.1:11434",
            "http://ollama.example:11434",
            "http://127.0.0.1:11435",
            "http://user:pass@127.0.0.1:11434",
            "http://127.0.0.1:11434/api",
        ):
            with self.subTest(endpoint=endpoint), self.assertRaises(ValueError):
                validate_ollama_endpoint(endpoint)
        for workers in (1, 2, 4, 8):
            self.assertEqual(validate_workers(workers), workers)
        for workers in (0, 3, 5, 9):
            with self.subTest(workers=workers), self.assertRaises(ValueError):
                validate_workers(workers)

    def test_payment_needs_explicit_authorization_and_serial_budget(self) -> None:
        with self.assertRaises(ValueError):
            validate_payment_budget("responses", authorized=False, max_tokens=100, workers=1)
        with self.assertRaises(ValueError):
            validate_payment_budget("responses", authorized=True, max_tokens=100, workers=2)
        with self.assertRaises(ValueError):
            validate_payment_budget("ollama", authorized=True, max_tokens=100, workers=1)
        validate_payment_budget("responses", authorized=True, max_tokens=100, workers=1)
        self.assertTrue(within_token_budget(99, 100))
        self.assertFalse(within_token_budget(100, 100))
        self.assertTrue(within_token_budget(0, None))

    def test_latency_metrics_report_percentiles_and_throughput(self) -> None:
        metrics = performance_metrics([100, 200, 300, 400], [2, 3, 4, 5], 2)
        self.assertEqual(metrics["latency_ms"], {"p50": 200, "p95": 400, "p99": 400})
        self.assertEqual(metrics["throughput_turns_per_second"], 2.0)
        self.assertEqual(metrics["tokens_reported"], 14)


if __name__ == "__main__":
    unittest.main()
