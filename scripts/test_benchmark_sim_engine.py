"""Exercise the conversation scheduler against an entirely simulated Nova API."""

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import benchmark_sim
import httpx


class BenchmarkSimulationTests(unittest.IsolatedAsyncioTestCase):
    async def test_parallel_sends_are_isolated_and_turns_remain_sequential(self) -> None:
        messages: dict[str, list[dict[str, object]]] = {}
        traces: dict[str, list[dict[str, object]]] = {}
        conversation_order: dict[str, list[str]] = {}
        active_posts = 0
        max_active_posts = 0
        post_lock = asyncio.Lock()
        both_started = asyncio.Event()
        next_message_id = 0
        next_trace_id = 0
        external_urls: list[str] = []

        async def handler(request: httpx.Request) -> httpx.Response:
            nonlocal active_posts, max_active_posts, next_message_id, next_trace_id
            external_urls.append(str(request.url))
            if request.url.path == "/health":
                return httpx.Response(
                    200,
                    json={
                        "env": "development",
                        "model_provider": "ollama",
                        "model_endpoint": "local",
                    },
                )
            if request.url.path == "/sim/session":
                return httpx.Response(200, json={"session": {"tenant_id": "ferreteria-prueba"}})
            if request.url.path == "/sim/chats":
                return httpx.Response(200, json={"chats": []})
            if request.url.path == "/sim/messages":
                chat_id = request.url.params["chat_id"]
                return httpx.Response(200, json={"messages": messages.get(chat_id, [])})
            if request.url.path == "/sim/turns":
                chat_id = request.url.params["chat_id"]
                return httpx.Response(200, json={"items": traces.get(chat_id, [])})
            if request.method == "POST" and request.url.path == "/sim/send":
                payload = json.loads(request.content)
                chat_id = payload["chat_id"]
                async with post_lock:
                    active_posts += 1
                    max_active_posts = max(max_active_posts, active_posts)
                    if active_posts >= 2:
                        both_started.set()
                await both_started.wait()
                conversation_order.setdefault(chat_id, []).append(payload["text"])
                next_message_id += 1
                messages.setdefault(chat_id, []).append(
                    {
                        "id": next_message_id,
                        "direction": "inbound",
                        "text_body": payload["text"],
                    }
                )
                next_message_id += 1
                messages[chat_id].append(
                    {
                        "id": next_message_id,
                        "direction": "outbound",
                        "sender_role": "agent",
                        "text_body": "Respuesta ficticia",
                    }
                )
                next_trace_id += 1
                trace_id = f"trace-{next_trace_id}"
                traces.setdefault(chat_id, []).append(
                    {
                        "trace_id": trace_id,
                        "latency_ms": 10,
                        "prompt_tokens": 11,
                        "completion_tokens": 7,
                        "model_used": "qwen3:8b",
                    }
                )
                async with post_lock:
                    active_posts -= 1
                return httpx.Response(
                    200,
                    json={"status": "processed", "trace_id": trace_id, "model_used": "qwen3:8b"},
                )
            return httpx.Response(404, json={"detail": "unknown mocked route"})

        real_client = httpx.AsyncClient

        def fake_client(
            *,
            base_url: str | httpx.URL = "",
            timeout: float | httpx.Timeout | None = None,
            trust_env: bool = True,
            follow_redirects: bool = False,
        ) -> httpx.AsyncClient:
            return real_client(
                base_url=base_url,
                timeout=timeout,
                trust_env=trust_env,
                follow_redirects=follow_redirects,
                transport=httpx.MockTransport(handler),
            )

        runtime = {
            "provider": "ollama",
            "model": "qwen3:8b",
            "agent_model": "qwen3:8b",
            "embedding_model": "bge-m3",
            "ollama_base_url": "http://127.0.0.1:11434",
        }
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "benchmark-run-1.json"
            with patch.object(httpx, "AsyncClient", fake_client):
                result = await benchmark_sim.run(
                    1,
                    "professional",
                    None,
                    limit=2,
                    expected_source_tree=None,
                    nova_runtime=runtime,
                    workers=2,
                    run_id="run-1",
                    report_path=target,
                )
            self.assertEqual(result, 0)
            report = json.loads(target.read_text(encoding="utf-8"))
        self.assertEqual(max_active_posts, 2)
        self.assertEqual(report["status"], "complete")
        self.assertEqual(report["worker_count"], 2)
        self.assertEqual(report["summary"]["recorded_turns"], 4)
        self.assertIsNotNone(report["metrics"]["latency_ms"]["p50"])
        self.assertTrue(all(turn["processing_ms"] == 10 for turn in report["turns"]))
        self.assertEqual(report["effective_models"]["agent_model"], "qwen3:8b")
        self.assertEqual(len(set(turn["chat_id"] for turn in report["turns"])), 2)
        self.assertEqual(
            report["turns"],
            sorted(report["turns"], key=lambda row: (row["repeat"], row["scenario"], row["step"])),
        )
        expected_order: dict[str, list[str]] = {}
        for turn in report["turns"]:
            expected_order.setdefault(turn["chat_id"], []).append(turn["input"])
        self.assertEqual(conversation_order, expected_order)
        self.assertTrue(all(url.startswith("http://127.0.0.1:8000/") for url in external_urls))
        self.assertEqual(
            report["state_check_scope"],
            "run-level aggregate; concurrent turns are not attributed",
        )


if __name__ == "__main__":
    unittest.main()
