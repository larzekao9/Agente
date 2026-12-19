"""Private, synthetic credentials for a single benchmark sandbox."""

import hashlib
import hmac
import json
import os
import re
import secrets
import stat
import subprocess
from pathlib import Path

from pydantic import SecretStr

from nova.operations.protection import configured_protector

SECRET_FILE = "runtime-secrets.json"
KEY_ID = "benchv1"
FIELDS = (
    "ARM_DEV_TOKEN",
    "PANEL_CLAVE",
    "PANEL_SECRET",
    "ARM_EVENTS_SECRET",
    "KAPSO_WEBHOOK_SECRET",
    "operation_key",
)


def new_runtime_secrets() -> dict[str, str]:
    return {name: secrets.token_hex(32) for name in FIELDS}


def operation_config(values: dict[str, str]) -> dict[str, str]:
    if set(values) != set(FIELDS) or any(
        not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value)
        for value in values.values()
    ):
        raise ValueError("Credenciales sintéticas del sandbox inválidas")
    config = {
        "OPERATION_KEYS": json.dumps({KEY_ID: values["operation_key"]}),
        "OPERATION_ACTIVE_KEY": KEY_ID,
    }
    validate_crypto(config)
    return config


def validate_crypto(config: dict[str, str]) -> None:
    """Use the actual protector, not just a string/length assertion."""
    protector = configured_protector(
        SecretStr(config.get("OPERATION_KEYS", "")),
        SecretStr(config.get("OPERATION_ACTIVE_KEY", "")),
    )
    context = b"benchmark-preflight"
    sample = b"synthetic-operation"
    if protector.open(protector.seal(sample, context=context), context=context) != sample:
        raise ValueError("Preflight criptográfico fallido")


def _windows_acl(path: Path, *, restrict: bool) -> None:
    # Windows chmod(0600) does not remove inherited NTFS permissions.
    # Restrict the empty file before writing credentials, then verify on each read.
    script = r"""
$ErrorActionPreference = 'Stop'
$sid = [System.Security.Principal.WindowsIdentity]::GetCurrent().User
$p = $env:NOVA_BENCH_PRIVATE_FILE
if ($env:NOVA_BENCH_RESTRICT -eq '1') {
    $acl = New-Object System.Security.AccessControl.FileSecurity
    $acl.SetOwner($sid)
    $acl.SetAccessRuleProtection($true, $false)
    $rule = [System.Security.AccessControl.FileSystemAccessRule]::new(
        $sid, [System.Security.AccessControl.FileSystemRights]::FullControl,
        [System.Security.AccessControl.AccessControlType]::Allow)
    $acl.AddAccessRule($rule)
    Set-Acl -LiteralPath $p -AclObject $acl
}
$acl = Get-Acl -LiteralPath $p
$rules = @($acl.GetAccessRules($true, $true, [System.Security.Principal.SecurityIdentifier]))
if (-not $acl.AreAccessRulesProtected -or
    $acl.GetOwner([System.Security.Principal.SecurityIdentifier]).Value -ne $sid.Value -or
    $rules.Count -ne 1 -or $rules[0].IdentityReference.Value -ne $sid.Value -or
    $rules[0].AccessControlType -ne 'Allow' -or
    $rules[0].FileSystemRights -ne 'FullControl') { exit 1 }
"""
    try:
        executable = (
            Path(os.environ["SystemRoot"]) / "System32" / "WindowsPowerShell" / "v1.0"
            / "powershell.exe"
        )
        result = subprocess.run(
            [str(executable), "-NoProfile", "-NonInteractive", "-Command", script],
            env={
                **os.environ,
                "NOVA_BENCH_PRIVATE_FILE": str(path),
                "NOVA_BENCH_RESTRICT": "1" if restrict else "0",
            },
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError, KeyError):
        raise ValueError("No se pudo verificar el ACL privado del sandbox") from None
    if result.returncode:
        raise ValueError("ACL privado del sandbox inválido")


def _check_private(path: Path, *, restrict: bool = False) -> None:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or path.is_symlink():
        raise ValueError("Archivo privado del sandbox inválido")
    if os.name == "nt":
        _windows_acl(path, restrict=restrict)
    elif info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("Permisos privados del sandbox inválidos")


def create_runtime_secrets(folder: Path) -> None:
    """Only called by the provisioner for a freshly created directory."""
    if (folder / "consumed.json").exists():
        raise ValueError("No se regeneran credenciales de un sandbox consumido")
    values = new_runtime_secrets()
    operation_config(values)
    write_private_json(folder / SECRET_FILE, {"version": 1, "sandbox_id": folder.name, "values": values})


def write_private_json(path: Path, value: dict) -> None:
    # Exclusive creation; no overwrite or repair of missing historical keys.
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        _check_private(path, restrict=True)
        with os.fdopen(fd, "w", encoding="utf-8") as output:
            fd = -1
            json.dump(value, output)
            output.flush()
            os.fsync(output.fileno())
    finally:
        if fd != -1:
            os.close(fd)


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicado")
        result[key] = value
    return result


def load_runtime_secrets(folder: Path) -> dict[str, str]:
    path = folder / SECRET_FILE
    try:
        _check_private(path)
        raw = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique)
        if (
            not isinstance(raw, dict)
            or set(raw) != {"version", "sandbox_id", "values"}
            or type(raw["version"]) is not int
            or raw["version"] != 1
            or raw["sandbox_id"] != folder.name
            or not isinstance(raw["values"], dict)
        ):
            raise ValueError
        values = raw["values"]
        operation_config(values)
    except (OSError, ValueError, TypeError, UnicodeError):
        raise ValueError(
            "Credenciales privadas ausentes o inválidas; conserva el sandbox y prepara otro"
        ) from None
    return values


def runtime_secret_digest(folder: Path, values: dict[str, str]) -> str:
    """Private continuity marker only; never include in reports or fingerprints."""
    payload = json.dumps(
        {"sandbox_id": folder.name, "values": values}, sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def require_resume_secrets(folder: Path, values: dict[str, str], consumed: dict) -> None:
    expected = consumed.get("runtime_secret_digest")
    if not isinstance(expected, str) or not re.fullmatch(r"[0-9a-f]{64}", expected) or not hmac.compare_digest(
        expected, runtime_secret_digest(folder, values)
    ):
        raise ValueError("No se verificaron las credenciales originales; no se puede reanudar")
