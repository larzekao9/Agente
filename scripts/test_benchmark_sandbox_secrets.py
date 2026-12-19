"""Offline sandbox secret lifecycle and actual AES-GCM regressions."""

import json
import os
import tempfile
import unittest
from pathlib import Path

from benchmark_sandbox_secrets import (
    FIELDS,
    SECRET_FILE,
    create_runtime_secrets,
    load_runtime_secrets,
    operation_config,
    require_resume_secrets,
    runtime_secret_digest,
    validate_crypto,
)
from cryptography.exceptions import InvalidTag
from pydantic import SecretStr

from nova.operations.protection import configured_protector


def protector(values):
    config = operation_config(values)
    return configured_protector(
        SecretStr(config["OPERATION_KEYS"]), SecretStr(config["OPERATION_ACTIVE_KEY"])
    )


class SandboxSecretsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.folder = Path(self.tmp.name) / "012345abcdef"
        self.folder.mkdir()

    def test_valid_id_and_real_crypto_preflight(self):
        create_runtime_secrets(self.folder)
        values = load_runtime_secrets(self.folder)
        config = operation_config(values)
        self.assertEqual(config["OPERATION_ACTIVE_KEY"], "benchv1")
        validate_crypto(config)
        with self.assertRaises(ValueError):
            validate_crypto({
                "OPERATION_KEYS": json.dumps({"bench-v1": values["operation_key"]}),
                "OPERATION_ACTIVE_KEY": "bench-v1",
            })

    def test_reopen_original_and_isolate_other_sandbox(self):
        create_runtime_secrets(self.folder)
        first = load_runtime_secrets(self.folder)
        other = self.folder.parent / "abcdef012345"
        other.mkdir()
        create_runtime_secrets(other)
        independent = load_runtime_secrets(other)
        for name in FIELDS:
            self.assertNotEqual(first[name], independent[name])
        sealed = protector(first).seal(b"operation", context=b"resume")
        self.assertEqual(protector(load_runtime_secrets(self.folder)).open(
            sealed, context=b"resume"
        ), b"operation")
        with self.assertRaises(InvalidTag):
            protector(independent).open(sealed, context=b"resume")

    def test_exclusive_and_no_regeneration(self):
        create_runtime_secrets(self.folder)
        original = (self.folder / SECRET_FILE).read_bytes()
        with self.assertRaises(FileExistsError):
            create_runtime_secrets(self.folder)
        self.assertEqual((self.folder / SECRET_FILE).read_bytes(), original)
        (self.folder / SECRET_FILE).unlink()
        (self.folder / "consumed.json").write_text("{}", encoding="utf-8")
        with self.assertRaises(ValueError):
            create_runtime_secrets(self.folder)
        with self.assertRaises(ValueError):
            load_runtime_secrets(self.folder)
        self.assertFalse((self.folder / SECRET_FILE).exists())

    def test_resume_requires_all_original_credentials(self):
        create_runtime_secrets(self.folder)
        original = load_runtime_secrets(self.folder)
        marker = {"runtime_secret_digest": runtime_secret_digest(self.folder, original)}
        require_resume_secrets(self.folder, load_runtime_secrets(self.folder), marker)
        for name in FIELDS:
            wrong = {**original, name: "a" * 64 if original[name] != "a" * 64 else "b" * 64}
            with self.subTest(name=name), self.assertRaises(ValueError):
                require_resume_secrets(self.folder, wrong, marker)
        for bad in ({}, {"runtime_secret_digest": "é" * 64}, {"runtime_secret_digest": None}):
            with self.assertRaises(ValueError):
                require_resume_secrets(self.folder, original, bad)

    def test_missing_corrupt_duplicate_and_wrong_sandbox_fail_closed(self):
        with self.assertRaises(ValueError):
            load_runtime_secrets(self.folder)
        create_runtime_secrets(self.folder)
        path = self.folder / SECRET_FILE
        original = json.loads(path.read_text(encoding="utf-8"))
        invalid = (
            "{",
            json.dumps({**original, "sandbox_id": "abcdef012345"}),
            json.dumps({**original, "values": {**original["values"], "operation_key": "bad"}}),
            json.dumps(original).replace('"version": 1', '"version": 1, "version": 1'),
        )
        for raw in invalid:
            path.write_text(raw, encoding="utf-8")
            with self.assertRaises(ValueError) as caught:
                load_runtime_secrets(self.folder)
            self.assertNotIn(original["values"]["operation_key"], str(caught.exception))
            self.assertEqual(path.read_text(encoding="utf-8"), raw)

    @unittest.skipIf(os.name == "nt", "POSIX mode test")
    def test_private_permissions(self):
        create_runtime_secrets(self.folder)
        path = self.folder / SECRET_FILE
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        path.chmod(0o644)
        with self.assertRaises(ValueError):
            load_runtime_secrets(self.folder)


if __name__ == "__main__":
    unittest.main()
