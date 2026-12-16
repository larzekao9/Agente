"""Offline checks of sandbox launch configuration; no real processes or databases."""
import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import benchmark_sandbox_run as runner
from benchmark_arm_state import ArmObserver
from benchmark_sandbox import connection_url, sandbox_names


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
