"""Load and validate the versioned, read-only professional benchmark corpus."""

import hashlib
import json
import re
from pathlib import Path
from typing import Any

CORPUS_PATH = Path(__file__).with_name("benchmark_corpus_v1.json")
CORPUS_V2_PATH = Path(__file__).with_name("benchmark_corpus_v2.json")
GROUPS = ("conversacion", "ventas", "memoria", "inventario", "servicio", "seguridad")
GROUPS_V2 = (*GROUPS, "comprobantes")
DIFFICULTIES = {"basico", "intermedio", "avanzado"}
EXPECTED_ARM_FIELDS = ("orders_created", "receipts_created", "human_tasks_created")
ID_PATTERN = re.compile(r"[a-z][a-z0-9_]{0,63}")


def _is_non_negative_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def load_corpus(path: Path = CORPUS_PATH) -> dict[str, Any]:
    raw = path.read_bytes()
    data = json.loads(raw)
    version = data.get("version")
    if version not in {"professional-v1", "realistic-v2"} or data.get("fixture") != "ferreteria-prueba":
        raise ValueError("Versión o fixture de corpus inesperado")
    allowed_groups = GROUPS_V2 if version == "realistic-v2" else GROUPS
    scenarios = data.get("scenarios")
    if not isinstance(scenarios, list) or not scenarios:
        raise ValueError("El corpus no contiene escenarios")
    seen_cases: set[str] = set()
    seen_turns: set[str] = set()
    for case in scenarios:
        cid = case["id"]
        if not isinstance(cid, str) or not ID_PATTERN.fullmatch(cid) or cid in seen_cases:
            raise ValueError("Identificador de escenario inválido o duplicado")
        seen_cases.add(cid)
        if case["group"] not in allowed_groups or case["difficulty"] not in DIFFICULTIES:
            raise ValueError(f"Grupo o dificultad inválidos: {cid}")
        if version == "realistic-v2":
            expected_arm = case.get("expected_arm_state")
            if not isinstance(expected_arm, dict):
                raise ValueError(f"Falta expected_arm_state en escenario: {cid}")
            for field in EXPECTED_ARM_FIELDS:
                if not _is_non_negative_int(expected_arm.get(field)):
                    raise ValueError(f"expected_arm_state inválido ({field}): {cid}")
            invariants = case.get("invariants")
            if (
                not isinstance(invariants, list)
                or not invariants
                or not all(isinstance(item, str) and item.strip() for item in invariants)
            ):
                raise ValueError(f"Invariantes inválidos en escenario: {cid}")
        turns = case["turns"]
        if not isinstance(turns, list) or not 1 <= len(turns) <= 20:
            raise ValueError(f"Cantidad de turnos inválida: {cid}")
        for step in turns:
            sid = step["id"]
            if not isinstance(sid, str) or not ID_PATTERN.fullmatch(sid) or sid in seen_turns:
                raise ValueError("Identificador de turno inválido o duplicado")
            seen_turns.add(sid)
            for field in ("message", "expected", "evidence"):
                if not isinstance(step.get(field), str) or not step[field].strip():
                    raise ValueError(f"Campo vacío o inválido: {sid}/{field}")
            if len(step["message"]) > 1000:
                raise ValueError(f"Mensaje demasiado largo: {sid}")
    # Digest of canonical JSON, independent of platform newline conversion.
    canonical = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    data["sha256"] = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return data


def select_cases(
    corpus: dict[str, Any], group: str | None = None, limit: int | None = None
) -> list[dict[str, Any]]:
    allowed_groups = GROUPS_V2 if corpus.get("version") == "realistic-v2" else GROUPS
    if group is not None and group not in allowed_groups:
        raise ValueError("Grupo desconocido")
    if limit is not None and limit < 1:
        raise ValueError("El límite debe ser positivo")
    selected = [case for case in corpus["scenarios"] if group is None or case["group"] == group]
    if not selected:
        raise ValueError("No hay escenarios seleccionados")
    return selected if limit is None else selected[:limit]
