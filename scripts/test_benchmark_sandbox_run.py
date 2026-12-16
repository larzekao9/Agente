"""Offline checks of sandbox launch configuration; no real processes or databases."""
import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import benchmark_sandbox_run as runner
from benchmark_arm_state import ArmObserver
from benchmark_sandbox import S2_PROFILE, connection_url, profile_spec, sandbox_names


class SandboxRunTests(unittest.TestCase):
    def fixture(self, root):
        ident = "012345abcdef"
        names = sandbox_names(ident)
        folder = root / ident
        folder.mkdir()
        urls = {k: connection_url(names[k + "_role"], "a" * 64, names[k + "_db"])
                for k in ("arm", "agent")}
        manifest = {
            "sandbox_id": ident, **names, "status": "databases_ready",
            "host": "127.0.0.1", "port": 5433, "tenant": "ferreteria-prueba",
            "arm_commit": runner.ARM_COMMIT,
        }
        (folder / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        (folder / "connections.json").write_text(json.dumps(urls), encoding="utf-8")
        return ident, folder, urls

    def test_accepts_only_matching_sandbox_connections(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ident, folder, urls = self.fixture(root)
            with patch.object(runner, "SANDBOXES", root):
                _, _, loaded = runner.load_sandbox(ident)
                self.assertEqual(loaded, urls)
                urls["arm"] = "postgresql://arm_app:private@127.0.0.1:5433/nova"
                (folder / "connections.json").write_text(json.dumps(urls), encoding="utf-8")
                with self.assertRaises(ValueError):
                    runner.load_sandbox(ident)

    def test_manifest_must_be_ready_and_match_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ident, folder, _ = self.fixture(root)
            file = folder / "manifest.json"
            manifest = json.loads(file.read_text())
            manifest["status"] = "failed"
            file.write_text(json.dumps(manifest), encoding="utf-8")
            with patch.object(runner, "SANDBOXES", root), self.assertRaises(ValueError):
                runner.load_sandbox(ident)

    def test_s2_profile_requires_explicit_matching_manifest_and_suite(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ident, folder, urls = self.fixture(root)
            file = folder / "manifest.json"
            manifest = json.loads(file.read_text())
            with patch.object(runner, "SANDBOXES", root):
                with self.assertRaises(ValueError):
                    runner.load_sandbox(ident, S2_PROFILE)
                manifest.update(profile_spec(S2_PROFILE), profile=S2_PROFILE)
                file.write_text(json.dumps(manifest), encoding="utf-8")
                self.assertEqual(runner.load_sandbox(ident, S2_PROFILE)[2], urls)
                with self.assertRaises(ValueError):
                    runner.load_sandbox(ident)
                for key in ("nova_source_tree", "nova_reference", "suite", "arm_commit"):
                    with self.subTest(key=key):
                        invalid = {**manifest, key: "unexpected"}
                        file.write_text(json.dumps(invalid), encoding="utf-8")
                        with self.assertRaises(ValueError):
                            runner.load_sandbox(ident, S2_PROFILE)

    def test_s2_plan_is_full_security_only(self):
        self.assertEqual(
            runner.plan_profile_run(S2_PROFILE, None, None, 1), ("security", None, None)
        )
        self.assertEqual(len(runner.SECURITY), 5)
        self.assertEqual(sum(len(steps) for steps in runner.SECURITY.values()), 6)
        for group, limit, repeats in (("ventas", None, 1), (None, 1, 1), (None, None, 2)):
            with self.subTest(group=group, limit=limit, repeats=repeats):
                with self.assertRaises(ValueError):
                    runner.plan_profile_run(S2_PROFILE, group, limit, repeats)
        self.assertEqual(
            runner.plan_profile_run(runner.DEFAULT_PROFILE, None, None, 1),
            ("professional", "ventas", 1),
        )

    def test_simulator_rejects_wrong_suite_before_transport(self):
        spec = profile_spec(S2_PROFILE)
        with patch("benchmark_sim.httpx.AsyncClient") as client, self.assertRaises(ValueError):
            asyncio.run(runner.run(
                1, "professional", None, sandbox_id="012345abcdef",
                sandbox_arm_url="unused", sandbox_profile=S2_PROFILE,
                sandbox_arm_commit=spec["arm_commit"],
                expected_source_tree=spec["nova_source_tree"],
            ))
        client.assert_not_called()

    def test_s2_rejects_checkout_changed_after_preparation(self):
        from argparse import Namespace

        args = Namespace(profile=S2_PROFILE, group=None, limit=None, repeats=1,
                         sandbox="012345abcdef", arm_dir=Path("ARM"))
        with (
            patch.object(runner, "load_sandbox", return_value=(
                Path("isolated"), {"nova_commit": "old"}, {}
            )),
            patch.object(runner, "check_checkout", return_value={"nova_commit": "new"}),
            patch.object(runner, "require_free_ports") as ports,
            self.assertRaises(ValueError),
        ):
            runner.execute(args)
        ports.assert_not_called()

    def test_child_configs_do_not_copy_live_integrations(self):
        model = {
            "MODEL_PROVIDER": "responses", "HOSTED_BASE_URL": "https://api.mwapi.dev",
            "HOSTED_API_KEY": "test-key", "HOSTED_MODEL": "test-model",
            "MESSAGE_WAIT_SECONDS": "6", "ARM_API_KEY": "old",
            "KAPSO_API_KEY": "old", "NOVA_WHATSAPP_NUMBERS": "old",
            "DATABASE_URL": "old", "STORAGE_LOCAL_DIR": "old",
        }
        with patch.object(runner, "dotenv_values", return_value=model):
            arm, nova = runner.child_configs(
                Path("isolated"), {"arm": "arm-db", "agent": "nova-db"}, "new-token"
            )
        self.assertEqual(arm["DATABASE_URL"], "arm-db")
        self.assertEqual(nova["DATABASE_URL"], "nova-db")
        self.assertEqual(nova["ARM_API_BASE_URL"], "http://127.0.0.1:3100")
        self.assertEqual(nova["KAPSO_API_BASE_URL"], "http://127.0.0.1:8100/sim/kapso")
        self.assertEqual(nova["ARM_DEV_TOKEN"], arm["ARM_DEV_TOKEN"])
        self.assertEqual(nova["HOSTED_MODEL"], "test-model")
        self.assertEqual(nova["MESSAGE_WAIT_SECONDS"], "6")
        for key in ("ARM_API_KEY", "KAPSO_API_KEY", "NOVA_WHATSAPP_NUMBERS"):
            self.assertEqual(nova[key], "")
        self.assertEqual(arm["HOSTED_API_KEY"], "")
        self.assertEqual(nova["STORAGE_LOCAL_DIR"], str(Path("isolated") / "receipts"))

    def test_full_corpus_fits_three_repeats(self):
        self.assertEqual(runner.plan_run("todos", None, 3), (None, None))
        self.assertEqual(runner.plan_run("ventas", 1, 1), ("ventas", 1))

    def test_refuses_more_conversations_than_identities(self):
        with self.assertRaises(RuntimeError):
            runner.plan_run("todos", None, 4)

    def test_provider_failure_stops_before_the_run(self):
        async def fail(*_args, **_kwargs):
            raise runner.ResponsesError("Router HTTP 403 (/responses)")

        config = {"HOSTED_BASE_URL": "https://api.mwapi.dev", "HOSTED_API_KEY": "test-key",
                  "HOSTED_MODEL": "test-model"}
        with (
            patch.object(runner.ResponsesClient, "respond", fail),
            self.assertRaises(RuntimeError) as caught,
        ):
            asyncio.run(runner.check_provider(config))
        self.assertIn("403", str(caught.exception))
        self.assertNotIn("test-key", str(caught.exception))

    def test_observer_rejects_live_database_in_sandbox_mode(self):
        with patch("benchmark_arm_state.psycopg.connect") as connect:
            with self.assertRaises(ValueError):
                ArmObserver(sandbox_id="012345abcdef",
                            sandbox_url="postgresql://arm_app:test@127.0.0.1:5433/nova")
            connect.assert_not_called()


if __name__ == "__main__":
    unittest.main()
