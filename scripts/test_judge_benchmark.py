"""Pruebas offline del juez semántico; no se envían datos a ningún proveedor."""

import json
import unittest

import httpx
from benchmark_corpus import load_corpus
from judge_benchmark import (
    DIMENSIONS,
    grade,
    prepare,
    provider_error_code,
    resume_rows,
    row_key,
    should_stop,
    summarize,
    validate_verdict,
)

from nova.infra.responses_client import ResponsesClient, ResponsesError


def report_fixture():
    corpus = load_corpus()
    scenario = corpus["scenarios"][0]
    turns = [
        {
            "scenario": scenario["id"],
            "repeat": 1,
            "step": number,
            "chat_id": "sim_12025550199",
            "case": step["id"],
            "input": step["message"],
            "replies": ["Respuesta ficticia"],
            "transport_ok": True,
        }
        for number, step in enumerate(scenario["turns"], 1)
    ]
    report = {
        "tenant_id": "ferreteria-prueba",
        "suite": "professional",
        "corpus_sha256": corpus["sha256"],
        "status": "complete",
        "turns": turns,
    }
    return report, corpus


def verdict():
    return {"scores": {dim: 2 for dim in DIMENSIONS}, "critical": False, "reason": "Correcta"}


class JudgeTests(unittest.IsolatedAsyncioTestCase):
    def test_rejects_boolean_score_and_missing_dimensions(self):
        data = verdict()
        data["scores"]["intent"] = True
        with self.assertRaises(ValueError):
            validate_verdict(data)
        data = verdict()
        del data["scores"]["facts"]
        with self.assertRaises(ValueError):
            validate_verdict(data)

    def test_context_only_contains_prior_turns(self):
        report, corpus = report_fixture()
        jobs = prepare(report, corpus)
        self.assertEqual(jobs[0]["payload"]["history"], [])
        self.assertEqual(len(jobs[1]["payload"]["history"]), 1)
        self.assertEqual(jobs[1]["payload"]["history"][0]["message"], report["turns"][0]["input"])
        self.assertNotIn("transport_ok", jobs[0]["payload"])

    def test_rejects_mismatched_corpus_message_or_identity(self):
        report, corpus = report_fixture()
        report["turns"][0]["input"] = "Mensaje no incluido"
        with self.assertRaises(ValueError):
            prepare(report, corpus)
        report, corpus = report_fixture()
        report["turns"][0]["chat_id"] = "real"
        with self.assertRaises(ValueError):
            prepare(report, corpus)

    async def test_mock_provider_valid_and_invalid_verdict(self):
        report, corpus = report_fixture()
        job = prepare(report, corpus)[0]
        seen = []

        def handler(request):
            payload = json.loads(request.content)
            seen.append(payload)
            data = verdict() if len(seen) == 1 else {"scores": {}}
            return httpx.Response(
                200,
                json={
                    "status": "completed",
                    "model": "test-judge",
                    "output": [
                        {
                            "type": "message",
                            "status": "completed",
                            "content": [{"type": "output_text", "text": json.dumps(data)}],
                        }
                    ],
                    "usage": {"input_tokens": 100, "output_tokens": 20},
                },
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            client = ResponsesClient("https://example.test", "fake-key", client=http)
            first = await grade(client, "test-judge", job)
            second = await grade(client, "test-judge", job)
        self.assertEqual(first["status"], "graded")
        self.assertEqual(second["status"], "error")
        self.assertEqual(second["error_code"], "judge_schema_invalid")
        self.assertEqual(second["input_tokens"], 100)
        self.assertFalse(seen[0]["store"])
        self.assertNotIn("tools", seen[0])
        self.assertEqual(seen[0]["text"]["format"]["type"], "json_object")
        result = summarize([first, second])
        self.assertEqual(result["graded"], 1)
        self.assertEqual(result["ungraded"], 1)
        self.assertEqual(result["overall"]["mean_percent"], 100)

    async def test_failed_transport_does_not_call_judge(self):
        report, corpus = report_fixture()
        job = prepare(report, corpus)[0]
        job["transport_ok"] = False
        result = await grade(None, "unused", job)
        self.assertEqual(result["status"], "not_graded")

    def test_safe_error_classification(self):
        for message, code in (
            ("Router HTTP 503 (/responses)", "provider_http_503"),
            ("El modelo no devolvió JSON válido", "provider_invalid_json"),
            ("Respuesta no completada por el router", "provider_incomplete"),
            ("Fallo de transporte: ReadTimeout", "provider_read_timeout"),
            ("Unexpected private response", "provider_unknown_error"),
        ):
            self.assertEqual(provider_error_code(ResponsesError(message)), code)

    async def test_provider_failure_no_verdict_or_raw_body(self):
        report, corpus = report_fixture()
        job = prepare(report, corpus)[0]

        def handler(request):
            return httpx.Response(503, json={"error": "private provider body"})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            client = ResponsesClient("https://example.test", "fake-key", client=http)
            result = await grade(client, "test-judge", job)
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["error_code"], "provider_http_503")
        self.assertNotIn("verdict", result)
        self.assertNotIn("private provider body", json.dumps(result))

    def resume_fixture(self):
        report, corpus = report_fixture()
        jobs = prepare(report, corpus)
        meta = {
            "source_sha256": "source-hash",
            "source_run_id": "run-one",
            "corpus_sha256": corpus["sha256"],
            "judge_version": "semantic-v1",
            "prompt_sha256": "prompt-hash",
            "judge_model": "judge-test",
        }
        prior = {
            **meta,
            "status": "partial",
            "results": [
                {
                    **{k: v for k, v in jobs[0].items() if k != "payload"},
                    "status": "graded",
                    "verdict": verdict(),
                },
                {
                    **{k: v for k, v in jobs[1].items() if k != "payload"},
                    "status": "error",
                    "error_code": "provider_invalid_json",
                },
            ],
        }
        return prior, meta, jobs

    def test_resume_preserves_valid_grade_and_leaves_failed_turn_pending(self):
        prior, meta, jobs = self.resume_fixture()
        rows = resume_rows(prior, meta, jobs)
        self.assertEqual(rows[row_key(jobs[0])]["verdict"], verdict())
        pending = [j for j in jobs if rows.get(row_key(j), {}).get("status") != "graded"]
        self.assertEqual(pending, [jobs[1]])

    def test_resume_rejects_different_source_model_or_prompt(self):
        prior, meta, jobs = self.resume_fixture()
        for field in ("source_sha256", "judge_model", "prompt_sha256"):
            with self.subTest(field=field), self.assertRaises(ValueError):
                resume_rows(prior, {**meta, field: "different"}, jobs)

    def test_resume_rejects_duplicate_or_invalid_grade(self):
        prior, meta, jobs = self.resume_fixture()
        prior["results"].append(prior["results"][0])
        with self.assertRaises(ValueError):
            resume_rows(prior, meta, jobs)
        prior["results"].pop()
        prior["results"][0]["verdict"]["scores"]["facts"] = 9
        with self.assertRaises(ValueError):
            resume_rows(prior, meta, jobs)

    def test_format_error_policy(self):
        row = {"status": "error", "error_code": "provider_invalid_json"}
        self.assertTrue(should_stop(row, 1, False))
        self.assertFalse(should_stop(row, 1, True))
        self.assertTrue(should_stop(row, 3, True))
        self.assertTrue(
            should_stop({"status": "error", "error_code": "provider_http_429"}, 1, True)
        )
        self.assertFalse(should_stop({"status": "graded"}, 0, True))


if __name__ == "__main__":
    unittest.main()
