"""Offline acceptance tests for BENCH-ENH-01 (no external requests)."""
import argparse
import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
import judge_benchmark as judge
from benchmark_corpus import load_corpus
from compare_benchmarks import compare
from judge_providers import select_gateway
from test_benchmark_judge_paid import fixture, GOOD, envelope
from test_compare_benchmarks import fixture as comparison_fixture


class NodusTests(unittest.IsolatedAsyncioTestCase):
    async def batch(self, mode, responses, *, prior=None, overrides=None, env_overrides=None):
        calls = []
        env = {"NODUS_API_KEY": "fake-nodus", "HOSTED_API_KEY": "fake-mwapi",
               "HOSTED_BASE_URL": "https://api.mwapi.dev", "JUDGE_PROVIDER": "nodusroute",
               "JUDGE_API_MODE": mode, **(env_overrides or {})}
        real_client = httpx.AsyncClient
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "benchmark.json"
            src.write_text(json.dumps(fixture()), encoding="utf-8")
            target = src.with_name("benchmark-judge-enh.json")
            def handler(request):
                calls.append((request, json.loads(request.content) if request.content else None))
                self.assertEqual(request.url.host, "nodusroute.cloud")
                self.assertEqual(request.headers.get("authorization"), "Bearer fake-nodus")
                if request.url.path == "/v1/models":
                    return httpx.Response(200, json={"data": [{"id": "test-judge"}]})
                self.assertTrue(json.loads(target.read_text())["in_flight"])
                reply = responses[sum(r.method == "POST" for r, _ in calls)-1]
                if isinstance(reply, Exception):
                    raise reply
                if isinstance(reply, tuple):
                    status, body = reply
                    return httpx.Response(status, json=body, headers={"Location":"https://evil.test"})
                return httpx.Response(200, json=reply)
            args = argparse.Namespace(report=src, label="enh", limit=None, judge_model="test-judge",
                authorize_paid_calls=True, max_paid_tokens=1000, continue_on_error=True,
                resume_from=None, **(overrides or {}))
            if prior is not None:
                path = src.with_name("prior.json")
                path.write_text(json.dumps(prior))
                args.resume_from = path
            with patch("judge_benchmark.dotenv_values", return_value=env), patch(
                "judge_benchmark.httpx.AsyncClient",
                lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw)
            ):
                code = await judge.run(args)
            return code, json.loads(target.read_text()), calls

    async def test_responses_uses_explicit_destination_and_reports_identity(self):
        code, r, calls = await self.batch("responses", [envelope(GOOD), envelope(GOOD)])
        self.assertEqual(code, 0)
        self.assertEqual([x.url.path for x,_ in calls], ["/v1/models", "/v1/responses", "/v1/responses"])
        self.assertEqual(r["judge_provider"], "nodusroute")
        self.assertEqual(r["judge_api_mode"], "responses")
        self.assertEqual(r["judge_endpoint"], "https://nodusroute.cloud/v1")
        self.assertTrue(r["judge_config_sha256"])
        self.assertEqual(r["cumulative_judge_tokens_reported"], 240)
        self.assertIsNone(r["in_flight"])
        body = calls[1][1]
        self.assertEqual(body["max_output_tokens"], 1024)
        self.assertFalse(body["store"])
        self.assertEqual(calls[1][0].headers["x-nodus-speed"], "standard")
        self.assertNotIn("fake-nodus", json.dumps(r))

    async def test_chat_normalizes_usage_and_billing_even_invalid_verdict(self):
        def chat(content):
            return {"model":"test-judge", "choices":[{"finish_reason":"stop",
                    "message":{"role":"assistant","content":content}}],
                    "usage":{"prompt_tokens":100,"completion_tokens":20,"total_tokens":120},
                    "nodus_billing":{"billing_source":"token_grant","tokens_billed":120,
                    "credit_multiplier":1.0,"total_cost_usd":0.0,"pass_label":"private-label"}}
        code,r,calls = await self.batch("chat-completions",[chat("bad"),chat(GOOD)])
        self.assertEqual(code,1)
        self.assertEqual(r["summary"]["graded"],1)
        self.assertEqual(r["cumulative_judge_tokens_reported"],240)
        self.assertEqual(r["results"][0]["billing"]["tokens_billed"],120)
        self.assertNotIn("private-label",json.dumps(r))
        self.assertEqual(calls[1][0].url.path,"/v1/chat/completions")
        self.assertEqual(calls[1][1]["response_format"],{"type":"json_object"})
        self.assertEqual(calls[1][1]["max_tokens"],1024)
        self.assertNotIn("tools",calls[1][1])

    async def test_model_mismatch_stops_with_usage(self):
        data = {**envelope(GOOD),"model":"other"}
        code,r,calls = await self.batch("responses",[data])
        self.assertEqual(code,1)
        self.assertEqual(len(calls),2)
        self.assertEqual(r["results"][0]["error_code"],"provider_model_mismatch")
        self.assertEqual(r["cumulative_judge_tokens_reported"],120)

    async def test_priority_stops_with_usage(self):
        data = {**envelope(GOOD),"nodus_billing":{"credit_multiplier":5}}
        code,r,calls = await self.batch("responses",[data])
        self.assertEqual(code,1)
        self.assertEqual(len(calls),2)
        self.assertEqual(r["results"][0]["error_code"],"provider_speed_mismatch")

    async def test_missing_usage_and_cross_protocol_resume_fail_closed(self):
        code,r,calls = await self.batch("responses",[envelope(GOOD,None)])
        self.assertEqual(code,1)
        self.assertEqual(r["stop_reason"],"judge_token_usage_unreported")
        with self.assertRaises(ValueError):
            await self.batch("responses",[],prior=r)
        with self.assertRaises(ValueError):
            await self.batch("chat-completions",[],prior=r)

    async def test_invalid_destination_or_missing_key_never_calls(self):
        for env in ({"NODUS_BASE_URL":"https://evil.test/v1"},{"NODUS_API_KEY":""}):
            with self.subTest(env=env),self.assertRaises(ValueError):
                await self.batch("responses",[],env_overrides=env)

    async def test_resume_rejects_in_flight_and_allows_same_config(self):
        code,r,_ = await self.batch("responses",[envelope(GOOD),envelope(GOOD)])
        self.assertEqual(code,0)
        code,resumed,calls = await self.batch("responses",[],prior=r)
        self.assertEqual(code,0)
        self.assertEqual(len(calls),1)
        self.assertEqual(resumed["reused_grades"],2)
        with self.assertRaises(ValueError):
            await self.batch("responses",[],prior={**r,"in_flight":{"case":"ambiguous"}})

    async def test_http_errors_redirects_and_timeouts_never_fallback(self):
        for reply, error in [
            *(( (status, {"secret": "private-body"}), f"provider_http_{status}")
              for status in (302, 400, 401, 402, 403, 422, 429, 503)),
            (httpx.ReadTimeout("private timeout"), "provider_read_timeout"),
        ]:
            with self.subTest(error=error):
                code,r,calls = await self.batch("chat-completions",[reply])
                self.assertEqual(code,1)
                self.assertEqual(len(calls),2)
                self.assertEqual(r["results"][0]["error_code"],error)
                self.assertEqual(r["stop_reason"],"judge_token_usage_unreported")
                self.assertNotIn("private",json.dumps(r))

    async def test_chat_rejects_incomplete_tool_output_and_bad_usage(self):
        base = {"model":"test-judge","choices":[{"finish_reason":"stop",
                "message":{"role":"assistant","content":GOOD}}],
                "usage":{"prompt_tokens":100,"completion_tokens":20,"total_tokens":120}}
        for mutate in ("length","tool_calls","invalid_total"):
            data = copy.deepcopy(base)
            if mutate == "length":
                data["choices"][0]["finish_reason"]="length"
                expected="provider_incomplete"
            elif mutate == "tool_calls":
                data["choices"][0]["message"]["tool_calls"]=[{"id":"synthetic"}]
                expected="provider_incomplete"
            else:
                data["usage"]["total_tokens"]=999
                expected="judge_token_usage_unreported"
            with self.subTest(case=mutate):
                # Incomplete with known usage follows existing format policy.
                code,r,_ = await self.batch("chat-completions",[data, data])
                self.assertEqual(code,1)
                self.assertEqual(r["results"][0]["error_code"],expected)
                self.assertNotIn("verdict",r["results"][0])

    def test_registry_preserves_mwapi_and_never_reuses_its_key_for_nodus(self):
        env = {"HOSTED_BASE_URL":"https://api.mwapi.dev","HOSTED_API_KEY":"old",
               "NODUS_API_KEY":"new"}
        self.assertEqual(select_gateway(env).provider,"mwapi")
        self.assertEqual(select_gateway(env,"nodusroute").api_key,"new")
        self.assertNotIn("new",repr(select_gateway(env,"nodusroute")))
        self.assertNotIn("new",json.dumps(select_gateway(env,"nodusroute").identity("test-judge")))
        for provider,mode in (("unknown","responses"),("mwapi","chat-completions"),
                              ("nodusroute","unknown")):
            with self.subTest(provider=provider,mode=mode),self.assertRaises(ValueError):
                select_gateway(env,provider,mode)
        with self.assertRaises(ValueError):
            select_gateway({**env,"NODUS_API_KEY":""},"nodusroute")

    def test_compare_provider_changes_not_silently_equivalent(self):
        a = comparison_fixture()
        b = copy.deepcopy(a)
        b.update(source_run_id="run-b",source_sha256="b",judge_provider="nodusroute")
        a["judge_provider"]="mwapi"
        with self.assertRaises(ValueError):
            compare(a,b,"runs")
        b.update(source_run_id=a["source_run_id"],source_sha256=a["source_sha256"])
        self.assertTrue(compare(a,b,"judges")["complete_matched_coverage"])


if __name__ == "__main__":
    unittest.main()
