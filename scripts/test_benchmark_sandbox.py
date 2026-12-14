"""Offline checks for sandbox provisioning. No actual database or model calls."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from benchmark_sandbox import connection_url, node_bin, safe_env, sandbox_names


class SandboxTests(unittest.TestCase):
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
        with patch.dict(os.environ, {
            "PATH": "path", "DATABASE_URL": "old", "HOSTED_API_KEY": "private",
            "NODE_OPTIONS": "--env-file=old", "ARM_DEV_TOKEN": "old",
            "PGHOST": "other-host", "PGPASSWORD": "old",
        }, clear=True):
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
            (pkg / "package.json").write_text(
                json.dumps({"bin": "../other.js"}), encoding="utf-8"
            )
            with self.assertRaises(ValueError):
                node_bin(root, "tsx")


if __name__ == "__main__":
    unittest.main()
