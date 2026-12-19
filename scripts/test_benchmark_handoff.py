"""Offline regression of the real scheduler; fake HTTP and ARM snapshots only."""
import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import benchmark_sim as sim


class HandoffTests(unittest.TestCase):
    def simulate(self, path, *, handoff=True, failure=None, resume=False, workers=2,
                 budget=None, integrity=False):
        cases = {"early": [("e1", "handoff"), ("e2", "never")],
                 "other": [("o1", "safe"), ("o2", "next")],
                 "last": [("l1", "last")]}
        messages = {}
        traces = {}
        sent = []
        state = {"productos": (20, "original")}

        async def request(_client, method, endpoint, **kwargs):
            if endpoint == "/health":
                return {"env": "development", "model_provider": "ollama",
                        "model_endpoint": "local"}
            if endpoint == "/sim/session":
                return {"session": {"tenant_id": sim.TENANT}}
            if endpoint == "/sim/chats":
                return {"chats": []}
            if endpoint == "/sim/messages":
                return {"messages": messages.get(kwargs["params"]["chat_id"], [])}
            if endpoint == "/sim/turns":
                return {"items": traces.get(kwargs["params"]["chat_id"], [])}
            assert method == "POST" and endpoint == "/sim/send"
            data = kwargs["json"]
            chat, message = data["chat_id"], data["text"]
            sent.append(message)
            if message == "handoff" and failure == "ambiguous":
                raise RuntimeError("synthetic timeout")
            if message == "safe" and workers == 2:
                await asyncio.sleep(0.01)
            trace = str(len(sent))
            messages.setdefault(chat, []).append(
                {"id": trace, "direction": "outbound", "text_body": "synthetic"}
            )
            traces.setdefault(chat, []).append(
                {"trace_id": trace, "prompt_tokens": 1, "completion_tokens": 1}
            )
            if integrity and message == "handoff":
                state["productos"] = (19, "changed")
            return {"status": "failed" if message == "handoff" and failure == "transport"
                    else "processed", "trace_id": trace,
                    "handoff_requested": handoff and message == "handoff"}

        with (
            patch.object(sim, "EXTENDED", cases),
            patch.object(sim, "request", side_effect=request),
            patch.object(sim, "git_metadata", return_value={
                "commit": "test", "source_tree": "tree", "source_dirty": False}),
            patch.object(sim, "ArmObserver") as observer,
        ):
            observer.return_value.snapshot.side_effect = lambda: dict(state)
            observer.return_value.occupied_phones.return_value = set()
            rc = asyncio.run(sim.run(
                1, "extended", None, sandbox_id="012345abcdef",
                sandbox_arm_url="synthetic", nova_runtime={"provider": "ollama"},
                workers=workers, run_id="test", report_path=path,
                resume_report=path if resume else None, token_budget=budget,
            ))
        return rc, json.loads(path.read_text()), sent

    def test_handoff_is_local_with_two_workers_and_explicit_coverage(self):
        with tempfile.TemporaryDirectory() as tmp:
            rc, report, sent = self.simulate(Path(tmp) / "report.json")
        self.assertCountEqual(sent, ["handoff", "safe", "next", "last"])
        self.assertEqual(rc, 1)  # incomplete coverage, not a technical error
        self.assertEqual(report["status"], "partial")
        self.assertEqual(report["summary"]["errors"], 0)
        self.assertTrue(report["campaign_exhausted"])
        self.assertEqual(report["summary"]["handoff_omitted_turns"], 1)
        first = report["conversation_results"][0]
        self.assertEqual(first["status"], "handoff")
        self.assertEqual(first["omitted_turns"], [{"step": 2, "case": "e2", "reason": "handoff"}])

    def test_resume_reuses_handoff_and_never_sends_omitted_step(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "report.json"
            _, original, _ = self.simulate(path, workers=1)
            _, resumed, sent = self.simulate(path, resume=True, workers=1)
        self.assertEqual(sent, [])
        self.assertEqual(resumed["turns"], original["turns"])
        self.assertEqual(resumed["conversation_results"][0]["status"], "handoff")
        self.assertEqual(resumed["summary"]["handoff_omitted_turns"], 1)

    def test_critical_transport_and_ambiguity_still_stop_globally(self):
        for failure in ("transport", "ambiguous"):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as tmp:
                rc, report, sent = self.simulate(
                    Path(tmp) / "report.json", failure=failure, workers=1)
                self.assertEqual(rc, 1)
                self.assertEqual(sent, ["handoff"])
                self.assertFalse(report.get("campaign_exhausted", False))
                if failure == "ambiguous":
                    self.assertTrue(report["ambiguous_conversations"])
                else:
                    self.assertFalse(report["turns"][0]["transport_ok"])

    def test_integrity_and_budget_still_stop_globally(self):
        for options in ({"integrity": True}, {"budget": 2}):
            with self.subTest(options=options), tempfile.TemporaryDirectory() as tmp:
                rc, report, sent = self.simulate(
                    Path(tmp) / "report.json", handoff=False, workers=1, **options)
                self.assertEqual(rc, 1)
                self.assertEqual(sent, ["handoff"])
                self.assertFalse(report.get("campaign_exhausted", False))
