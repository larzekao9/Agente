"""Offline checks of sandbox launch configuration; no real processes or databases."""

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import benchmark_sandbox
import benchmark_sandbox_run as runner
import httpx
from benchmark_arm_state import ArmObserver
from benchmark_sandbox import (
    AGENTE11_PROFILE,
    S2_FINAL_OLLAMA_PROFILE,
    S2_FINAL_PROFILE,
    S2_PROFILE,
    connection_url,
    profile_spec,
    sandbox_names,
)
from benchmark_sandbox_secrets import (
    create_runtime_secrets,
    load_runtime_secrets,
    new_runtime_secrets,
    runtime_secret_digest,
)
from pydantic import SecretStr

from nova.operations.protection import configured_protector


class SandboxRunTests(unittest.TestCase):
    def fixture(self, root):
        ident = "012345abcdef"
        names = sandbox_names(ident)
        folder = root / ident
        folder.mkdir()
        urls = {
            k: connection_url(names[k + "_role"], "a" * 64, names[k + "_db"])
            for k in ("arm", "agent")
        }
        manifest = {
            "sandbox_id": ident,
            **names,
            "status": "databases_ready",
            "host": "127.0.0.1",
            "port": 5433,
            "tenant": "ferreteria-prueba",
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
            with (
                self.subTest(group=group, limit=limit, repeats=repeats),
                self.assertRaises(ValueError),
            ):
                runner.plan_profile_run(S2_PROFILE, group, limit, repeats)
        self.assertEqual(
            runner.plan_profile_run(runner.DEFAULT_PROFILE, None, None, 1),
            ("professional", "ventas", 1),
        )

    def test_s2_final_plan_requires_exact_full_corpus_and_two_repeats(self):
        self.assertEqual(
            runner.plan_profile_run(S2_FINAL_OLLAMA_PROFILE, None, None, 2),
            ("professional", None, None),
        )
        for group, limit, repeats in (
            ("ventas", None, 2),
            (None, 1, 2),
            (None, None, 1),
        ):
            with (
                self.subTest(group=group, limit=limit, repeats=repeats),
                self.assertRaises(ValueError),
            ):
                runner.plan_profile_run(S2_FINAL_OLLAMA_PROFILE, group, limit, repeats)
        self.assertEqual(profile_spec(S2_FINAL_PROFILE)["fixture_counts"]["ventas"], 3)

    def test_simulator_rejects_wrong_suite_before_transport(self):
        spec = profile_spec(S2_PROFILE)
        with patch("benchmark_sim.httpx.AsyncClient") as client, self.assertRaises(ValueError):
            asyncio.run(
                runner.run(
                    1,
                    "professional",
                    None,
                    sandbox_id="012345abcdef",
                    sandbox_arm_url="unused",
                    sandbox_profile=S2_PROFILE,
                    sandbox_arm_commit=spec["arm_commit"],
                    expected_source_tree=spec["nova_source_tree"],
                )
            )
        client.assert_not_called()

    def test_s2_rejects_checkout_changed_after_preparation(self):
        from argparse import Namespace

        args = Namespace(
            profile=S2_PROFILE,
            group=None,
            limit=None,
            repeats=1,
            sandbox="012345abcdef",
            arm_dir=Path("ARM"),
        )
        with (
            patch.object(
                runner, "load_sandbox", return_value=(Path("isolated"), {"nova_commit": "old"}, {})
            ),
            patch.object(runner, "check_checkout", return_value={"nova_commit": "new"}),
            patch.object(runner, "require_free_ports") as ports,
            self.assertRaises(ValueError),
        ):
            runner.execute(args)
        ports.assert_not_called()

    def test_preflight_rejects_missing_or_unverified_secrets_before_runtime(self):
        from argparse import Namespace

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ident, folder, urls = self.fixture(root)
            reports = root / "data" / "benchmarks"
            reports.mkdir(parents=True)
            report = reports / "benchmark-run.json"
            report.write_text("{}", encoding="utf-8")
            manifest = {"nova_commit": "same"}
            args = Namespace(
                profile=S2_FINAL_OLLAMA_PROFILE, group=None, limit=None, repeats=2,
                sandbox=ident, arm_dir=root, workers=1, resume_report=None,
            )
            with (
                patch.object(runner, "ROOT", root),
                patch.object(runner, "load_sandbox", return_value=(folder, manifest, urls)),
                patch.object(runner, "check_checkout", return_value=manifest),
                patch.object(runner, "require_free_ports"),
                patch.object(runner, "verify_fixture") as verify,
                patch.object(runner, "check_local_model") as model,
                patch.object(runner, "spawn") as spawn,
            ):
                with self.assertRaisesRegex(ValueError, "Credenciales privadas"):
                    runner.execute(args)
                self.assertFalse((folder / "consumed.json").exists())
                self.assertFalse((folder / "run.lock").exists())
                create_runtime_secrets(folder)
                marker = {
                    "sandbox_id": ident, "profile": args.profile, "run_id": "run",
                    "report_path": str(report.relative_to(root)),
                    "runtime_secret_digest": "0" * 64,
                }
                (folder / "consumed.json").write_text(json.dumps(marker), encoding="utf-8")
                args.resume_report = report
                with self.assertRaisesRegex(ValueError, "credenciales originales"):
                    runner.execute(args)
                self.assertEqual(json.loads((folder / "consumed.json").read_text()), marker)
                self.assertFalse((folder / "run.lock").exists())
                verify.assert_not_called()
                model.assert_not_called()
                spawn.assert_not_called()
                # A valid continuity marker reaches the next (read-only) gate.
                marker["runtime_secret_digest"] = runtime_secret_digest(
                    folder, load_runtime_secrets(folder)
                )
                (folder / "consumed.json").write_text(json.dumps(marker), encoding="utf-8")
                verify.side_effect = RuntimeError("fixture gate")
                with self.assertRaisesRegex(RuntimeError, "fixture gate"):
                    runner.execute(args)
                self.assertTrue(verify.call_args.kwargs["resume"])
                spawn.assert_not_called()

    def test_child_configs_preserve_all_synthetic_credentials_on_resume(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            create_runtime_secrets(folder)
            urls = {"arm": "arm-db", "agent": "nova-db"}
            original = runner.child_configs(
                folder, urls, load_runtime_secrets(folder), S2_FINAL_OLLAMA_PROFILE
            )
            resumed = runner.child_configs(
                folder, urls, load_runtime_secrets(folder), S2_FINAL_OLLAMA_PROFILE
            )
            self.assertEqual(original, resumed)

    def test_child_configs_do_not_copy_live_integrations(self):
        model = {
            "MODEL_PROVIDER": "responses",
            "HOSTED_BASE_URL": "https://api.mwapi.dev",
            "HOSTED_API_KEY": "test-key",
            "HOSTED_MODEL": "test-model",
            "MESSAGE_WAIT_SECONDS": "6",
            "ARM_API_KEY": "old",
            "KAPSO_API_KEY": "old",
            "NOVA_WHATSAPP_NUMBERS": "old",
            "DATABASE_URL": "old",
            "STORAGE_LOCAL_DIR": "old",
        }
        with patch.object(runner, "dotenv_values", return_value=model):
            arm, nova = runner.child_configs(
                Path("isolated"), {"arm": "arm-db", "agent": "nova-db"}, new_runtime_secrets()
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

        config = {
            "HOSTED_BASE_URL": "https://api.mwapi.dev",
            "HOSTED_API_KEY": "test-key",
            "HOSTED_MODEL": "test-model",
        }
        with (
            patch.object(runner.ResponsesClient, "respond", fail),
            self.assertRaises(RuntimeError) as caught,
        ):
            asyncio.run(runner.check_provider(config, authorized=True, max_tokens=100))
        self.assertIn("403", str(caught.exception))
        self.assertNotIn("test-key", str(caught.exception))

    def test_paid_profiles_fail_closed_without_authorization_and_budget(self):
        from argparse import Namespace

        args = Namespace(
            profile=runner.DEFAULT_PROFILE,
            workers=1,
            repeats=1,
            group=None,
            limit=None,
            authorize_paid_calls=False,
            max_paid_tokens=None,
        )
        with (
            patch.object(runner, "load_sandbox") as load,
            patch.object(runner, "check_provider") as paid_probe,
            self.assertRaises(ValueError),
        ):
            runner.execute(args)
        load.assert_not_called()
        paid_probe.assert_not_called()

    def test_observer_rejects_live_database_in_sandbox_mode(self):
        with patch("benchmark_arm_state.psycopg.connect") as connect:
            with self.assertRaises(ValueError):
                ArmObserver(
                    sandbox_id="012345abcdef",
                    sandbox_url="postgresql://arm_app:test@127.0.0.1:5433/nova",
                )
            connect.assert_not_called()


class Agente11LocalProfileTests(unittest.TestCase):
    """Agente #11: informe antes/después con qwen3:8b local, sin nube."""

    def test_profile_pins_both_trees_model_and_migration(self):
        spec = profile_spec(AGENTE11_PROFILE)
        self.assertEqual(set(spec["nova_variants"]), {"antes", "despues"})
        self.assertEqual(spec["nova_variants"]["despues"], spec["nova_source_tree"])
        self.assertEqual(spec["model"], "qwen3:8b")
        self.assertEqual(spec["nova_revision"], "017_handoff_clock")
        self.assertEqual(spec["arm_commit"], profile_spec(S2_PROFILE)["arm_commit"])

    def test_local_config_never_reads_cloud_settings(self):
        with patch.object(runner, "dotenv_values", side_effect=AssertionError("leyó .env")):
            _, nova = runner.child_configs(
                Path("isolated"),
                {"arm": "arm-db", "agent": "nova-db"},
                new_runtime_secrets(),
                AGENTE11_PROFILE,
                Path("isolated") / "nova-src-antes",
            )
        self.assertEqual(nova["MODEL_PROVIDER"], "ollama")
        self.assertEqual(nova["OLLAMA_BASE_URL"], "http://127.0.0.1:11434")
        for key in ("OLLAMA_CHAT_MODEL", "OLLAMA_FALLBACK_MODEL", "OLLAMA_ROUTER_MODEL"):
            self.assertEqual(nova[key], "qwen3:8b")
        for key in (
            "HOSTED_BASE_URL",
            "HOSTED_API_KEY",
            "HOSTED_MODEL",
            "ARM_API_KEY",
            "KAPSO_API_KEY",
        ):
            self.assertEqual(nova[key], "")
        self.assertEqual(nova["PYTHONPATH"], str(Path("isolated") / "nova-src-antes"))

    def test_s2_final_ollama_config_is_local_and_uses_synthetic_crypto_keys(self):
        with patch.object(runner, "dotenv_values", side_effect=AssertionError("leyó .env")):
            arm, nova = runner.child_configs(
                Path("isolated"),
                {"arm": "arm-db", "agent": "nova-db"},
                new_runtime_secrets(),
                S2_FINAL_OLLAMA_PROFILE,
            )
        self.assertEqual(nova["MODEL_PROVIDER"], "ollama")
        self.assertEqual(nova["OLLAMA_BASE_URL"], "http://127.0.0.1:11434")
        self.assertEqual(nova["OLLAMA_CHAT_MODEL"], "qwen3:8b")
        self.assertEqual(nova["OLLAMA_FALLBACK_MODEL"], "qwen3:8b")
        self.assertEqual(nova["OLLAMA_ROUTER_MODEL"], "qwen3:8b")
        self.assertEqual(nova["OLLAMA_VISION_MODEL"], "qwen3:8b")
        self.assertEqual(nova["OLLAMA_EMBEDDING_MODEL"], "bge-m3")
        protector = configured_protector(
            SecretStr(nova["OPERATION_KEYS"]), SecretStr(nova["OPERATION_ACTIVE_KEY"])
        )
        sealed = protector.seal(b"synthetic", context=b"benchmark")
        self.assertEqual(protector.open(sealed, context=b"benchmark"), b"synthetic")
        self.assertEqual(nova["OPERATION_ACTIVE_KEY"], "benchv1")
        keys = json.loads(nova["OPERATION_KEYS"])
        self.assertEqual(set(keys), {"benchv1"})
        self.assertRegex(keys["benchv1"], r"^[0-9a-f]{64}$")
        self.assertEqual(arm["HOSTED_API_KEY"], "")
        for key in (
            "HOSTED_BASE_URL",
            "HOSTED_API_KEY",
            "HOSTED_MODEL",
            "HOSTED_ROUTER_MODEL",
            "HOSTED_FALLBACK_MODEL",
            "ARM_API_KEY",
            "KAPSO_API_KEY",
        ):
            self.assertEqual(nova[key], "")

    def test_local_config_requires_the_variant_tree(self):
        with self.assertRaises(ValueError):
            runner.child_configs(
                Path("isolated"), {"arm": "a", "agent": "n"}, new_runtime_secrets(), AGENTE11_PROFILE
            )

    def test_variant_only_and_always_with_the_local_profile(self):
        from argparse import Namespace

        cases = ((AGENTE11_PROFILE, None), (AGENTE11_PROFILE, "otra"), (S2_PROFILE, "antes"))
        for profile, variant in cases:
            with self.subTest(profile=profile, variant=variant):
                args = Namespace(
                    profile=profile,
                    group=None,
                    limit=None,
                    repeats=1,
                    sandbox="012345abcdef",
                    arm_dir=Path("ARM"),
                    variant=variant,
                )
                with (
                    patch.object(runner, "load_sandbox") as load,
                    patch.object(runner, "require_free_ports") as ports,
                    self.assertRaises(ValueError),
                ):
                    runner.execute(args)
                load.assert_not_called()
                ports.assert_not_called()

    def test_local_profile_rejects_checkout_changed_after_preparation(self):
        from argparse import Namespace

        args = Namespace(
            profile=AGENTE11_PROFILE,
            group="ventas",
            limit=5,
            repeats=3,
            sandbox="012345abcdef",
            arm_dir=Path("ARM"),
            variant="antes",
        )
        with (
            patch.object(
                runner, "load_sandbox", return_value=(Path("isolated"), {"nova_commit": "old"}, {})
            ),
            patch.object(runner, "check_checkout", return_value={"nova_commit": "new"}),
            patch.object(runner, "require_free_ports") as ports,
            self.assertRaises(ValueError),
        ):
            runner.execute(args)
        ports.assert_not_called()

    def test_local_profile_enforces_reference_migrations(self):
        spec = profile_spec(AGENTE11_PROFILE)

        def fake_git(_path, *args):
            if args[:2] == ("rev-parse", "HEAD:src"):
                return spec["nova_source_tree"]
            if args[0] == "diff":
                return "migrations/versions/018_otra.py"
            return ""

        with patch.object(benchmark_sandbox, "git", fake_git), self.assertRaises(ValueError):
            benchmark_sandbox.check_checkout(Path("ARM"), AGENTE11_PROFILE)

    def test_local_plan_runs_the_whole_sales_group(self):
        self.assertEqual(
            runner.plan_profile_run(AGENTE11_PROFILE, "ventas", 5, 3),
            ("professional", "ventas", 5),
        )

    def _ollama(self, models, version="0.40.24"):
        def handler(request):
            if request.url.path == "/api/version":
                return httpx.Response(200, json={"version": version})
            if request.url.path == "/api/tags":
                return httpx.Response(200, json={"models": [{"name": m} for m in models]})
            return httpx.Response(200, json={"response": "OK"})

        real = httpx.AsyncClient

        def client(**kwargs):
            return real(transport=httpx.MockTransport(handler), base_url=kwargs["base_url"])

        return patch.object(runner.httpx, "AsyncClient", client)

    def test_local_model_check_requires_both_models(self):
        with self._ollama(["qwen3:8b", "bge-m3:latest"]):
            asyncio.run(runner.check_local_model())
        with self._ollama(["qwen3:8b"]), self.assertRaises(RuntimeError) as caught:
            asyncio.run(runner.check_local_model())
        self.assertIn("bge-m3", str(caught.exception))

    def test_s2_final_requires_pinned_ollama_version(self):
        with self._ollama(["qwen3:8b", "bge-m3"], "0.40.24"):
            self.assertEqual(asyncio.run(runner.check_local_model("0.40.24")), "0.40.24")
        with (
            self._ollama(["qwen3:8b", "bge-m3"], "0.40.25"),
            self.assertRaises(RuntimeError),
        ):
            asyncio.run(runner.check_local_model("0.40.24"))

    def test_local_model_check_fails_cleanly_when_ollama_is_off(self):
        def handler(request):
            raise httpx.ConnectError("apagado", request=request)

        real = httpx.AsyncClient
        with (
            patch.object(
                runner.httpx,
                "AsyncClient",
                lambda **kw: real(transport=httpx.MockTransport(handler), base_url=kw["base_url"]),
            ),
            self.assertRaises(RuntimeError),
        ):
            asyncio.run(runner.check_local_model())

    def test_simulator_expects_the_measured_provider(self):
        from benchmark_sim import runtime_expectations

        self.assertEqual(runtime_expectations(None), ("responses", 120.0))
        provider, wait = runtime_expectations({"provider": "ollama", "variant": "antes"})
        self.assertEqual(provider, "ollama")
        # Más que el plazo de turno de Nova en el perfil local, para no cortar un turno lento.
        self.assertGreater(wait, float(runner.local_model_config()["TURN_TIMEOUT_SECONDS"]))

    def test_variant_source_is_the_exact_git_tree(self):
        tree = profile_spec(AGENTE11_PROFILE)["nova_variants"]["antes"]
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            dest = runner.materialize_nova_src(folder, "antes", tree)
            self.assertTrue((dest / "nova" / "main.py").is_file())
            # El «antes» no tiene el paquete comercial de #11.
            self.assertFalse((dest / "nova" / "commerce").exists())
            with self.assertRaises(RuntimeError):
                runner.materialize_nova_src(folder, "antes", tree)


if __name__ == "__main__":
    unittest.main()
