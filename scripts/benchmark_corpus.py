"""Load and validate the versioned, read-only professional benchmark corpus."""

import hashlib
import json
import re
from pathlib import Path
from typing import Any

CORPUS_PATH = Path(__file__).with_name("benchmark_corpus_v1.json")
GROUPS = ("conversacion", "ventas", "memoria", "inventario", "servicio", "seguridad")
DIFFICULTIES = {"basico", "intermedio", "avanzado"}
ID_PATTERN = re.compile(r"[a-z][a-z0-9_]{0,63}")


def load_corpus(path: Path = CORPUS_PATH) -> dict[str, Any]:
    raw = path.read_bytes()
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("El corpus debe ser un objeto JSON")
    if data.get("version") != "professional-v1" or data.get("fixture") != "ferreteria-prueba":
        raise ValueError("Versión o fixture de corpus inesperado")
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
        if case["group"] not in GROUPS or case["difficulty"] not in DIFFICULTIES:
            raise ValueError(f"Grupo o dificultad inválidos: {cid}")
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
    if group is not None and group not in GROUPS:
        raise ValueError("Grupo desconocido")
    if limit is not None and limit < 1:
        raise ValueError("El límite debe ser positivo")
    selected = [case for case in corpus["scenarios"] if group is None or case["group"] == group]
    if not selected:
        raise ValueError("No hay escenarios seleccionados")
    return selected if limit is None else selected[:limit]
