"""Offline checks for sandbox provisioning. No actual database or model calls."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from benchmark_sandbox import (
    ARM_COMMIT,
    DEFAULT_PROFILE,
    NOVA_V2_ARM_COMMIT,
    NOVA_V2_COMMIT,
    NOVA_V2_SOURCE_TREE,
    PROFESSIONAL_V1_SHA256,
    ROOT,
    S2_FINAL_OLLAMA_PROFILE,
    S2_FINAL_PROFILE,
    S2_PROFILE,
    SEMANTIC_V1_PROMPT_SHA256,
    SOURCE_TREE,
    check_checkout,
    connection_url,
    node_bin,
    profile_spec,
    safe_env,
    sandbox_names,
    validate_fixture_snapshot,
    verify_profile_corpus,
)


class SandboxTests(unittest.TestCase):
    def test_profiles_pin_distinct_references(self):
        historical = profile_spec(DEFAULT_PROFILE)
        self.assertEqual(historical["nova_source_tree"], SOURCE_TREE)
        self.assertEqual(historical["arm_commit"], ARM_COMMIT)
        s2 = profile_spec(S2_PROFILE)
        self.assertNotEqual(s2["nova_source_tree"], SOURCE_TREE)
        self.assertNotEqual(s2["arm_commit"], ARM_COMMIT)
        self.assertEqual(s2["suite"], "security")
        final = profile_spec(S2_FINAL_PROFILE)
        ollama = profile_spec(S2_FINAL_OLLAMA_PROFILE)
        self.assertEqual(final["nova_reference"], NOVA_V2_COMMIT)
        self.assertEqual(final["nova_source_tree"], NOVA_V2_SOURCE_TREE)
        self.assertEqual(final["arm_commit"], NOVA_V2_ARM_COMMIT)
        self.assertEqual(final["corpus_sha256"], PROFESSIONAL_V1_SHA256)
        self.assertEqual(final["judge_prompt_sha256"], SEMANTIC_V1_PROMPT_SHA256)
        self.assertEqual(
            (final["corpus_scenarios"], final["corpus_turns"], final["repeats"]), (30, 61, 2)
        )
        self.assertEqual(ollama["execution"], "ollama")
        self.assertEqual(ollama["model_provider"], "ollama")
        self.assertEqual(ollama["agent_model"], "qwen3:8b")
        self.assertEqual(ollama["embedding_model"], "bge-m3")
        with self.assertRaises(ValueError):
            profile_spec("arbitrary")

    def test_s2_final_corpus_integrity_and_exact_coverage(self):
        verified = verify_profile_corpus(S2_FINAL_OLLAMA_PROFILE)
        self.assertEqual(
            verified,
            {
                "corpus_sha256": PROFESSIONAL_V1_SHA256,
                "scenarios": 30,
                "turns": 61,
            },
        )

    def test_s2_final_fixture_and_migration_contract(self):
        counts = {
            "productos": 20,
            "pedidos": 6,
            "clientes": 5,
            "comprobantes": 4,
            "ventas": 3,
        }
        spec = profile_spec(S2_FINAL_OLLAMA_PROFILE)
        validate_fixture_snapshot(
            counts,
            spec["fixture_counts"],
            spec["nova_revision"],
            "026_provisional_media",
            "0.8.6",
            0,
        )
        with self.assertRaises(RuntimeError):
            validate_fixture_snapshot(
                {**counts, "pedidos": 5},
                spec["fixture_counts"],
                spec["nova_revision"],
                "026_provisional_media",
                "0.8.6",
                0,
            )
        with self.assertRaises(RuntimeError):
            validate_fixture_snapshot(
                counts,
                spec["fixture_counts"],
                "017_handoff_clock",
                "026_provisional_media",
                "0.8.6",
                0,
            )

    def test_resume_accepts_evolved_fixture_but_still_checks_revision(self):
        expected = {"productos": 20, "pedidos": 6}
        changed = {"productos": 20, "pedidos": 7}
        validate_fixture_snapshot(changed, expected, "026", "026", "0.8.6", 4, resume=True)
        with self.assertRaises(RuntimeError):
            validate_fixture_snapshot(changed, expected, "026", "026", "0.8.6", 4)
        with self.assertRaises(RuntimeError):
            validate_fixture_snapshot(changed, expected, "025", "026", "0.8.6", 4, resume=True)

    def test_s2_checkout_rejects_wrong_source_arm_and_dependencies(self):
        spec = profile_spec(S2_PROFILE)
        arm = Path("ARM")

        def result(path, *args):
            if args == ("rev-parse", "HEAD:src"):
                return spec["nova_source_tree"]
            if args == ("rev-parse", "HEAD"):
                return spec["arm_commit"] if path == arm else "nova-current"
            return ""

        with patch("benchmark_sandbox.git", side_effect=result):
            self.assertEqual(check_checkout(arm, S2_PROFILE)["arm_commit"], spec["arm_commit"])
            with self.assertRaises(ValueError):
                check_checkout(arm, DEFAULT_PROFILE)

        def wrong_arm(path, *args):
            if path == arm and args == ("rev-parse", "HEAD"):
                return ARM_COMMIT
            return result(path, *args)

        with patch("benchmark_sandbox.git", side_effect=wrong_arm), self.assertRaises(ValueError):
            check_checkout(arm, S2_PROFILE)

        def changed_dependencies(path, *args):
            if path == ROOT and args[0] == "diff":
                return "uv.lock"
            return result(path, *args)

        with (
            patch("benchmark_sandbox.git", side_effect=changed_dependencies),
            self.assertRaises(ValueError),
        ):
            check_checkout(arm, S2_PROFILE)

    def test_reserved_names_are_distinct(self):
        names = sandbox_names("012345abcdef")
        self.assertEqual(len(set(names.values())), 4)
        self.assertTrue(all(name.startswith("nova_eval_") for name in names.values()))
        self.assertNotIn("nova", names.values())
        self.assertNotIn("nova_whatsapp", names.values())

    def test_invalid_id_rejected(self):
        for run_id in ("nova", "../database", "123", "0" * 13, "x" * 12):
            with self.subTest(run_id=run_id), self.assertRaises(ValueError):
                sandbox_names(run_id)

    def test_child_environment_does_not_inherit_application_secrets(self):
        with patch.dict(
            os.environ,
            {
                "PATH": "path",
                "DATABASE_URL": "old",
                "HOSTED_API_KEY": "private",
                "NODE_OPTIONS": "--env-file=old",
                "ARM_DEV_TOKEN": "old",
                "PGHOST": "other-host",
                "PGPASSWORD": "old",
            },
            clear=True,
        ):
            env = safe_env({"DATABASE_URL": "isolated"})
        self.assertEqual(env["DATABASE_URL"], "isolated")
        self.assertEqual(env["PGGSSENCMODE"], "disable")
        for key in ("HOSTED_API_KEY", "NODE_OPTIONS", "ARM_DEV_TOKEN", "PGHOST", "PGPASSWORD"):
            self.assertNotIn(key, env)

    def test_connection_url_local_and_distinct(self):
        names = sandbox_names("012345abcdef")
        password = "a" * 64
        arm = connection_url(names["arm_role"], password, names["arm_db"])
        agent = connection_url(names["agent_role"], password, names["agent_db"])
        self.assertNotEqual(arm, agent)
        self.assertIn("@127.0.0.1:5433/nova_eval_arm_", arm)
        with self.assertRaises(ValueError):
            connection_url("role", "unsafe:password", "database")

    def test_resolve_node_binary_from_package_metadata(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pkg = root / "node_modules" / "tsx"
            pkg.mkdir(parents=True)
            (pkg / "cli.mjs").write_text("", encoding="utf-8")
            (pkg / "package.json").write_text(
                json.dumps({"bin": {"tsx": "./cli.mjs"}}), encoding="utf-8"
            )
            self.assertEqual(node_bin(root, "tsx"), (pkg / "cli.mjs").resolve())

    def test_reject_node_binary_outside_package(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pkg = root / "node_modules" / "tsx"
            pkg.mkdir(parents=True)
            (pkg.parent / "other.js").write_text("", encoding="utf-8")
            (pkg / "package.json").write_text(json.dumps({"bin": "../other.js"}), encoding="utf-8")
            with self.assertRaises(ValueError):
                node_bin(root, "tsx")


if __name__ == "__main__":
    unittest.main()
