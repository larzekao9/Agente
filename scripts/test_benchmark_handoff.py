"""Offline regression of the real scheduler; fake HTTP and ARM snapshots only."""
import asyncio
from argparse import Namespace
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import benchmark_sim as sim
import benchmark_sandbox_run as runner
from benchmark_sandbox_secrets import new_runtime_secrets


class HandoffTests(unittest.TestCase):
    def simulate(self, path, *, handoff=True, failure=None, resume=False, workers=2,
                 budget=None, integrity=False, last_handoff=False):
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
            if message == "handoff" and workers == 2:
                await asyncio.sleep(0)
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
                    "handoff_requested": (handoff and message == "handoff")
                    or (last_handoff and message == "last")}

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

    def test_legacy_partial_resume_preserves_rows_and_runs_pending(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "report.json"
            _, original, _ = self.simulate(path, workers=1)
            # Synthetic copy of the legacy partial shape, never a real report.
            original["turns"] = [row for row in original["turns"] if row["scenario"] == "early"]
            original.pop("campaign_exhausted")
            original["conversation_results"] = [
                {"scenario": "early", "repeat": 1, "status": "stopped"}
            ]
            path.write_text(json.dumps(original), encoding="utf-8")
            _, resumed, sent = self.simulate(path, resume=True, workers=1)
        self.assertEqual(sent, ["safe", "next", "last"])
        self.assertEqual(resumed["turns"][0], original["turns"][0])
        for field in ("runtime_sha256", "corpus_sha256", "fixture_sha256",
                      "effective_config_sha256", "rubric_sha256", "run_id"):
            self.assertEqual(resumed[field], original[field])
        self.assertTrue(resumed["campaign_exhausted"])

    def test_handoff_on_final_step_does_not_reduce_coverage(self):
        with tempfile.TemporaryDirectory() as tmp:
            rc, report, sent = self.simulate(
                Path(tmp) / "report.json", handoff=False, last_handoff=True)
        self.assertEqual(rc, 0)
        self.assertEqual(len(sent), 5)
        self.assertEqual(report["status"], "complete")
        self.assertTrue(report["campaign_exhausted"])
        self.assertEqual(report["summary"]["handoff_omitted_turns"], 0)

    def test_resume_rejects_changed_fingerprint_or_plan(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "report.json"
            _, original, _ = self.simulate(path, workers=1)
            for change in ({"runtime_sha256": "changed"}, {"expected_turns": 999},
                           {"sandbox_id": "wrong"}):
                with self.subTest(change=change):
                    path.write_text(json.dumps({**original, **change}), encoding="utf-8")
                    before = path.read_bytes()
                    with self.assertRaises(ValueError):
                        self.simulate(path, resume=True, workers=1)
                    self.assertEqual(path.read_bytes(), before)

    def test_ambiguous_resume_does_not_replay(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "report.json"
            self.simulate(path, failure="ambiguous", workers=1)
            _, report, sent = self.simulate(path, resume=True, workers=1)
        self.assertEqual(sent, ["safe", "next", "last"])
        self.assertEqual(report["conversation_results"][0]["status"], "ambiguous")
        self.assertFalse(report["campaign_exhausted"])

    def test_original_run_fingerprints_recomputed(self):
        spec = runner.profile_spec(runner.S2_FINAL_OLLAMA_PROFILE)
        _, cfg = runner.child_configs(Path("synthetic"), {"arm": "fake", "agent": "fake"},
                                      new_runtime_secrets(), runner.S2_FINAL_OLLAMA_PROFILE)
        models = {
            "provider": "ollama", "agent_model": spec["agent_model"],
            "router_model": spec["agent_model"], "fallback_model": spec["agent_model"],
            "embedding_model": spec["embedding_model"], "ollama_version": spec["ollama_version"],
            "hardware_target": spec["hardware_target"], "model_endpoint": None,
            "ollama_base_url": spec["ollama_base_url"],
        }
        fixture = {"arm_counts": spec["fixture_counts"], "nova_revision": spec["nova_revision"],
                   "pgvector": "0.8.6", "nova_inbox_messages": 0}
        fingerprints = {
            "runtime": sim.canonical_sha256({"source_tree": spec["nova_source_tree"],
                                              "expected_source_tree": spec["nova_source_tree"]}),
            "fixture": sim.canonical_sha256(fixture),
            "config": sim.canonical_sha256({"models": models, "settings": {
                k: cfg[k] for k in runner.FINGERPRINT_FIELDS if k in cfg}}),
            "models": sim.canonical_sha256(models),
        }
        self.assertEqual(fingerprints, {
            "runtime": "247c43c46530e093ac1069ff9034ca5d373038f75c262b7a7600f33d04371fa9",
            "fixture": "f581d01e9cbe4c5c944aa493d55f5dc6854ea60a6bd5b7c77cea8ae29cc5dc7f",
            "config": "290a2650eff872ca2ab4e37aa7f58dba8317a1f3aa13002ceb8f0469aa2760e9",
            "models": "87c168f6a7449db9350eb63bcc6c64e13abe5deaf2bcb56ab47cffc1259b5088",
        })
        self.assertEqual(sim.load_corpus()["sha256"], spec["corpus_sha256"])

    def test_reviewed_resume_transition_fails_closed(self):
        base = runner.BENCH05_RESUME_BASE
        args = Namespace(profile=runner.S2_FINAL_OLLAMA_PROFILE, sandbox="012345abcdef",
                         allow_bench_bug_05_resume=True)
        manifest = {"nova_commit": base}
        checkout = {"nova_commit": "new", "nova_source_tree": "tree"}
        consumed = {"run_id": "run"}
        original = {"report_version": 2, "run_id": "run", "sandbox_id": args.sandbox,
                    "profile": args.profile, "status": "partial", "local_checkout": {
                        "commit": base, "source_tree": "tree", "source_dirty": False}}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "report.json"
            path.write_text(json.dumps(original), encoding="utf-8")
            with patch.object(runner, "git", side_effect=[base, "scripts/benchmark_sim.py"]):
                runner.require_compatible_bench05_resume(
                    args, manifest, checkout, consumed, path)
            for git_results in ([base, "src/nova/main.py"], ["unrelated"], [base, ""]):
                with patch.object(runner, "git", side_effect=git_results), self.assertRaises(ValueError):
                    runner.require_compatible_bench05_resume(
                        args, manifest, checkout, consumed, path)
            args.allow_bench_bug_05_resume = False
            with self.assertRaises(ValueError):
                runner.require_compatible_bench05_resume(args, manifest, checkout, consumed, path)
            self.assertEqual(json.loads(path.read_text()), original)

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
