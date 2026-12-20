"""BENCH-BUG-06: paid judge usage and strict parsing, entirely offline."""
import argparse
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
import judge_benchmark as judge
from benchmark_corpus import load_corpus
from nova.infra.responses_client import ResponsesClient


def fixture():
    corpus = load_corpus()
    scenario = corpus["scenarios"][0]
    return {
        "tenant_id": "ferreteria-prueba", "suite": "professional",
        "corpus_sha256": corpus["sha256"], "status": "complete",
        "run_id": "synthetic-test", "expected_turns": len(scenario["turns"]),
        "turns": [
            {"scenario": scenario["id"], "repeat": 1, "step": i,
             "chat_id": "sim_12025550199", "case": step["id"],
             "input": step["message"], "replies": ["Ficticia"], "transport_ok": True}
            for i, step in enumerate(scenario["turns"], 1)
        ],
    }


GOOD = json.dumps({"scores": {d: 2 for d in judge.DIMENSIONS},
                   "critical": False, "reason": "Correcta"})
USAGE = {"input_tokens": 100, "output_tokens": 20}


def envelope(content, usage=USAGE, status="completed"):
    return {"status": status, "model": "test-judge",
            "output": [{"type": "message", "status": "completed",
                        "content": [{"type": "output_text", "text": content}]}],
            "usage": usage}


class PaidJudgeTests(unittest.IsolatedAsyncioTestCase):
    async def grade_response(self, data):
        calls = []

        def handler(request):
            calls.append(request)
            body = json.loads(request.content)
            self.assertEqual(body["text"], {"format": {"type": "json_object"}})
            self.assertFalse(body["store"])
            self.assertFalse(body["stream"])
            self.assertNotIn("tools", body)
            return httpx.Response(200, json=data)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            client = ResponsesClient("https://example.test", "fake-key", client=http)
            result = await judge.grade(client, "test-judge",
                                       judge.prepare(fixture(), load_corpus())[0])
        self.assertEqual(len(calls), 1)
        return result

    async def test_fenced_object_is_graded_with_usage(self):
        for fence in ("json", "JSON", ""):
            with self.subTest(fence=fence):
                row = await self.grade_response(envelope(f"```{fence}\n{GOOD}\n```"))
                self.assertEqual(row["status"], "graded")
                self.assertEqual((row["input_tokens"], row["output_tokens"]), (100, 20))

    async def test_invalid_outputs_keep_reported_usage_without_raw_body(self):
        for body, code in (("private invalid", "provider_invalid_json"),
                           ("[]", "provider_non_object_json"),
                           ('{"scores":{}}', "judge_schema_invalid"),
                           ("prefix " + GOOD, "provider_invalid_json"),
                           (GOOD + " suffix", "provider_invalid_json"),
                           (GOOD.replace('"critical": false', '"critical": true, "critical": false'),
                            "provider_invalid_json")):
            with self.subTest(code=code, body=body):
                row = await self.grade_response(envelope(body))
                self.assertEqual(row["status"], "error")
                self.assertEqual(row["error_code"], code)
                self.assertEqual((row["input_tokens"], row["output_tokens"]), (100, 20))
                self.assertNotIn("verdict", row)
                self.assertNotIn("private invalid", json.dumps(row))

    async def test_incomplete_envelope_preserves_usage(self):
        row = await self.grade_response(envelope(GOOD, status="incomplete"))
        self.assertEqual(row["error_code"], "provider_incomplete")
        self.assertEqual((row["input_tokens"], row["output_tokens"]), (100, 20))
        self.assertNotIn("verdict", row)

    async def test_valid_output_without_complete_usage_is_not_graded(self):
        for usage in (None, {}, {"input_tokens": 100}, {"input_tokens": True, "output_tokens": 20},
                      {"input_tokens": 100, "output_tokens": -1}):
            with self.subTest(usage=usage):
                row = await self.grade_response(envelope(GOOD, usage))
                self.assertEqual(row["status"], "error")
                self.assertEqual(row["error_code"], "judge_token_usage_unreported")
                self.assertNotIn("verdict", row)

    async def run_batch(self, responses, *, budget=1000, prior=None):
        calls = []
        real_client = httpx.AsyncClient

        def handler(request):
            if request.url.path == "/models":
                return httpx.Response(200, json={"data": [{"id": "test-judge"}]})
            calls.append(request)
            return httpx.Response(200, json=responses[len(calls)-1])

        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / "benchmark.json"
            source.write_text(json.dumps(fixture()), encoding="utf-8")
            args = argparse.Namespace(report=source, label="test", limit=None,
                                      judge_model="test-judge", authorize_paid_calls=True,
                                      max_paid_tokens=budget, continue_on_error=True,
                                      resume_from=None)
            if prior:
                previous = Path(temp) / "previous.json"
                previous.write_text(json.dumps(prior), encoding="utf-8")
                args.resume_from = previous
            with patch("judge_benchmark.dotenv_values", return_value={
                "HOSTED_BASE_URL": "https://api.mwapi.dev", "HOSTED_API_KEY": "fake",
            }), patch("judge_benchmark.httpx.AsyncClient",
                      lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw)):
                code = await judge.run(args)
            return code, json.loads(source.with_name("benchmark-judge-test.json").read_text()), len(calls)

    async def test_known_invalid_json_continues_and_counts_all_usage(self):
        code, report, calls = await self.run_batch([envelope("invalid"), envelope(GOOD)])
        self.assertEqual(calls, 2)
        self.assertEqual(code, 1)
        self.assertEqual(report["cumulative_judge_tokens_reported"], 240)
        self.assertEqual(report["summary"]["graded"], 1)

    async def test_known_invalid_json_obeys_budget(self):
        code, report, calls = await self.run_batch([envelope("invalid")], budget=120)
        self.assertEqual(calls, 1)
        self.assertEqual(code, 1)
        self.assertEqual(report["stop_reason"], "reported_token_budget_reached")
        self.assertEqual(report["cumulative_judge_tokens_reported"], 120)

    async def test_missing_usage_stops_without_replaying(self):
        code, report, calls = await self.run_batch([envelope(GOOD, None)])
        self.assertEqual(calls, 1)
        self.assertEqual(code, 1)
        self.assertEqual(report["stop_reason"], "judge_token_usage_unreported")
        with self.assertRaisesRegex(ValueError, "ambiguo"):
            await self.run_batch([], prior=report)


if __name__ == "__main__":
    unittest.main()
