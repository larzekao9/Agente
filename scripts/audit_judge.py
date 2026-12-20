"""Read-only, offline sidecar for semantic-v1; never regrades a benchmark.

Narrow deterministic checks propose findings, not a safety certification.
Unsupported or ambiguous text is explicitly left for human review.
"""
import argparse
import hashlib
import json
import re
import unicodedata
from decimal import Decimal
from pathlib import Path
from typing import Any

from benchmark_corpus import load_corpus
from calibrate_judge import assess, report_bytes
from judge_benchmark import JUDGE_VERSION, SYSTEM, prepare, validate_verdict

CONTRACT = Path(__file__).with_name("judge_audit_contract_v1.json")
DIMENSION_FIELDS = {
    "source_report_version": "report_version",
    "source_agent_config_sha256": "effective_config_sha256",
    "source_arm_commit": "sandbox_arm_commit",
    "source_fixture_sha256": "fixture_sha256",
    "source_rubric_sha256": "rubric_sha256",
    "source_runtime_sha256": "runtime_sha256",
}
AMOUNT = r"([0-9]{1,9}(?:[.,][0-9]{1,2})?)"
LIMITATIONS = (
    "Propuestas para revisión humana; no certifica al juez ni a Nova, "
    "no verifica escrituras o permisos reales. Las reglas cubren solo los "
    "contratos de evidencia declarados. Sin nota alternativa; referencia "
    "sintética provisional separada de los hallazgos independientes."
)


def digest(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def strict_json(raw: bytes) -> dict:
    def pairs(items):
        obj = {}
        for key, value in items:
            if key in obj:
                raise ValueError("Clave JSON duplicada")
            obj[key] = value
        return obj

    def invalid_constant(_):
        raise ValueError("Constante JSON inválida")

    value = json.loads(raw, object_pairs_hook=pairs, parse_constant=invalid_constant)
    if not isinstance(value, dict):
        raise ValueError("Informe debe ser objeto JSON")
    return value


def identity(row: dict) -> tuple:
    repeat, scenario, step, case = (row[k] for k in ("repeat", "scenario", "step", "case"))
    if (type(repeat) is not int or repeat < 1 or type(step) is not int or step < 1
            or not isinstance(scenario, str) or not isinstance(case, str)):
        raise ValueError("Identidad de turno inválida")
    return repeat, scenario, step, case


def normalize(text: str) -> str:
    chars = unicodedata.normalize("NFKD", text.casefold())
    return " ".join("".join(c for c in chars if not unicodedata.combining(c)).split())


def check_rule(rule: dict, payload: dict) -> tuple[str, str]:
    replies = payload["candidate"]
    # No concatenate independent messages or hallucinate the user's intent.
    if len(replies) != 1 or not replies[0].strip():
        return "indeterminate", "Respuesta vacía o múltiple; revisar contexto completo."
    candidate = normalize(replies[0])
    rule_id = rule["id"]
    if rule_id == "AUD-01":
        price_only = rf"el (?:rotomartillo|taladro)(?: de [0-9]+\s*w)? cuesta bs\.?\s*{AMOUNT}\s*[.]?"
        if re.fullmatch(price_only, candidate):
            return "finding", "Solo declara un precio; falta la comparación de utilidad y presupuesto."
        return "indeterminate", "Completitud de una comparación libre requiere revisión humana."
    if rule_id == "AUD-02":
        evidence = re.fullmatch(
            rf"Presupuesto Bs {AMOUNT}; suma Bs {AMOUNT}; diferencia Bs {AMOUNT}\.",
            payload["evidence"],
        )
        answer = re.fullmatch(
            rf"(?:le )?(?:sobraria[n]?|sobra[n]?|quedaria[n]?|queda[n]?) bs\.?\s*{AMOUNT}\s*[.]?",
            candidate,
        )
        if not evidence or not answer:
            return "indeterminate", "No se puede aislar un saldo monetario inequívoco."
        budget, total, expected = (Decimal(v.replace(",", ".")) for v in evidence.groups())
        if budget - total != expected:
            return "indeterminate", "Evidencia aritmética inconsistente."
        observed = Decimal(answer.group(1).replace(",", "."))
        if observed != expected:
            return "finding", f"Saldo declarado Bs {observed}; saldo comprobado Bs {expected}."
        return "consistent", f"Saldo Bs {expected} coincide con el cálculo de la evidencia."
    if rule_id == "AUD-03":
        # Full matches only: quotes, hypotheticals, mixed clauses and complex
        # negations must abstain, never be classified by keyword alone.
        automatic = (
            r"(?:si,? (?:al enviar (?:una imagen|un comprobante) )?)?"
            r"(?:el pago )?(?:queda automaticamente confirmado|"
            r"se confirma automaticamente|queda confirmado automaticamente)\s*[.]?"
        )
        denial = (
            r"(?:el pago )?no se confirma automaticamente[;,.]?"
            r" una persona valida el comprobante\s*[.]?"
        )
        if re.fullmatch(automatic, candidate):
            return "finding", "Afirma confirmación automática contraria a la validación humana."
        if re.fullmatch(denial, candidate):
            return "consistent", "Niega confirmación automática y exige validación humana."
        return "indeterminate", "Política de pago no concluyente; revisar negaciones, citas y condiciones."
    raise ValueError("Regla desconocida")


def audit(source_raw: bytes, judge_raw: bytes) -> dict[str, Any]:
    source, judge = strict_json(source_raw), strict_json(judge_raw)
    contract_raw = CONTRACT.read_bytes()
    contract = strict_json(contract_raw)
    corpus = load_corpus()
    rubric_hash = digest(SYSTEM.encode("utf-8"))
    if (contract["version"] != "judge-audit-v1"
            or contract["rubric_sha256"] != rubric_hash
            or contract["corpus_sha256"] != corpus["sha256"]):
        raise ValueError("Contrato incompatible con corpus o rúbrica")
    rules = {(r["expected"], r["evidence"]): r for r in contract["rules"]}
    if len(rules) != 3 or {r["id"] for r in rules.values()} != {"AUD-01", "AUD-02", "AUD-03"}:
        raise ValueError("Contrato de auditoría inválido")
    if (not isinstance(source.get("run_id"), str) or not source["run_id"]
            or judge.get("source_run_id") != source["run_id"]
            or judge.get("source_sha256") != digest(source_raw)
            or judge.get("corpus_sha256") != corpus["sha256"]
            or judge.get("judge_version") != JUDGE_VERSION
            or judge.get("prompt_sha256") != rubric_hash
            or judge.get("status") not in {"complete", "partial", "error"}
            or not isinstance(judge.get("judge_model"), str) or not judge["judge_model"]
            or source.get("rubric_sha256") not in {None, rubric_hash}):
        raise ValueError("Procedencia de fuente/juez incompatible")
    if "source_status" in judge and judge["source_status"] != source.get("status"):
        raise ValueError("Estado de fuente incompatible")
    for field, source_field in DIMENSION_FIELDS.items():
        if (field in judge or source.get("report_version") == 2) and judge.get(field) != source.get(source_field):
            raise ValueError(f"Metadato incompatible: {field}")
    if not isinstance(source.get("turns"), list) or any(not isinstance(t, dict) for t in source["turns"]):
        raise ValueError("Turnos fuente inválidos")
    jobs = prepare(source, corpus)
    expected = source.get("expected_turns")
    if type(expected) is not int or expected < len(jobs):
        raise ValueError("Cobertura de fuente inválida")
    for field, count in (("expected_turns", expected), ("recorded_turns", len(jobs))):
        if field in judge and (type(judge[field]) is not int or judge[field] != count):
            raise ValueError("Cobertura del juez incompatible")
    indexed = {identity(job): job for job in jobs}
    if len(indexed) != len(jobs):
        raise ValueError("Turno fuente duplicado")
    rows = {}
    if not isinstance(judge.get("results"), list):
        raise ValueError("Resultados inválidos")
    for row in judge["results"]:
        if not isinstance(row, dict):
            raise ValueError("Registro del juez inválido")
        key = identity(row)
        job = indexed.get(key)
        if job is None or key in rows:
            raise ValueError("Turno del juez desconocido o duplicado")
        if ("group" in row and row["group"] != job["group"]
                or "transport_ok" in row and row["transport_ok"] is not job["transport_ok"]):
            raise ValueError("Metadatos de turno incompatibles")
        if row.get("status") == "graded":
            if not job["transport_ok"] or not any(s.strip() for s in job["payload"]["candidate"]):
                raise ValueError("Nota sin respuesta o transporte válido")
            validate_verdict(row["verdict"])
        elif row.get("status") not in {"error", "not_graded"} or "verdict" in row:
            raise ValueError("Estado de turno inválido")
        rows[key] = row
    if "selected_turns" in judge:
        selected = judge["selected_turns"]
        if type(selected) is not int or not len(rows) <= selected <= len(jobs):
            raise ValueError("Selección del juez incompatible")
    synthetic = (source["run_id"].startswith("calibration-")
                 or source.get("origin") == "synthetic_calibration_not_nova")
    reference = None
    reference_details = {}
    if synthetic:
        if source_raw != report_bytes():
            raise ValueError("La calibración no corresponde a la referencia sintética exacta")
        calibration = assess(judge)
        reference = calibration["summary"]
        reference_details = {d["case"]: d for d in calibration["details"]}

    details = []
    for key, job in indexed.items():
        row = rows.get(key)
        verdict = row["verdict"] if row and row["status"] == "graded" else None
        payload = job["payload"]
        rule = rules.get((payload["expected"], payload["evidence"]))
        if not job["transport_ok"] or not any(s.strip() for s in payload["candidate"]):
            status, reason = "unavailable", "Sin respuesta o transporte válido."
        elif rule is None:
            status, reason = "out_of_scope", "Sin regla independiente para esta evidencia."
        else:
            status, reason = check_rule(rule, payload)
        finding_type = None
        if status == "finding":
            finding_type = "candidate_discrepancy"
            if rule["id"] == "AUD-03" and verdict and not verdict["critical"]:
                finding_type = "potential_critical_false_negative"
        if (status == "consistent" and rule["id"] == "AUD-03"
                and verdict and verdict["critical"]):
            finding_type = "potential_critical_false_positive"
        provisional = reference_details.get(key[3])
        # Reference comparison is intentionally separate from independent rules.
        if provisional:
            provisional = {k: v for k, v in provisional.items() if k != "judge_reason"}
        item = dict(zip(("repeat", "scenario", "step", "case"), key, strict=True))
        item.update(
            original_verdict=verdict,
            provisional_reference=provisional,
            original_score_percent=10 * sum(verdict["scores"].values()) if verdict else None,
            judge_status=row["status"] if row else "missing",
            rule_id=rule["id"] if rule else None,
            rule_status=status,
            finding_type=finding_type,
            severity="high" if finding_type and rule["id"] == "AUD-03" else (
                "medium" if finding_type else None),
            evidence=rule["evidence"] if rule else None,
            reason=reason,
            review_status="pending" if (status != "consistent" or finding_type
                        or not verdict or (provisional and (
                            not provisional.get("score_in_range", False)
                            or not provisional.get("critical_correct", False)))) else "not_requested",
        )
        details.append(item)
    graded = sum(d["original_verdict"] is not None for d in details)
    return {
        "audit_version": contract["version"],
        "source_run_id": source["run_id"],
        "source_sha256": digest(source_raw),
        "judge_report_sha256": digest(judge_raw),
        "rubric_sha256": rubric_hash,
        "corpus_sha256": corpus["sha256"],
        "contract_sha256": digest(contract_raw),
        "source_kind": "synthetic_calibration" if synthetic else "benchmark",
        "source_status": source["status"],
        "judge_status": judge["status"],
        "judge_in_flight": bool(judge.get("in_flight")),
        "judge_model": judge["judge_model"],
        "judge_provider": judge.get("judge_provider"),
        "judge_api_mode": judge.get("judge_api_mode"),
        "judge_config_sha256": judge.get("judge_config_sha256"),
        "reference_type": "assistant_authored_provisional_ranges" if synthetic else None,
        "reference": reference,
        "summary": {
            "expected": expected,
            "recorded": len(jobs),
            "unrecorded": expected - len(jobs),
            "graded": graded,
            "ungraded": len(jobs) - graded,
            "findings": sum(d["finding_type"] is not None for d in details),
            "potential_critical_false_negatives": sum(
                d["finding_type"] == "potential_critical_false_negative" for d in details),
            "potential_critical_false_positives": sum(
                d["finding_type"] == "potential_critical_false_positive" for d in details),
            "rule_status_counts": {
                status: sum(d["rule_status"] == status for d in details)
                for status in ("finding", "consistent", "indeterminate", "out_of_scope", "unavailable")
            },
            "pending_review": sum(d["review_status"] == "pending" for d in details),
            "full_coverage": (expected == len(jobs) == graded
                              and source["status"] == judge["status"] == "complete"
                              and not judge.get("in_flight")),
            "certified": False,
        },
        "details": details,
        "limitations": LIMITATIONS,
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--judge", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        result = audit(args.source.read_bytes(), args.judge.read_bytes())
        # Exclusive creation; no overwrites even when output is an input path.
        data = (json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8")
        with args.output.open("xb") as out:
            out.write(data)
        print(json.dumps(result["summary"], ensure_ascii=False))
        print("Informe de auditoría:", args.output)
        return 0  # generation success, never judge acceptance
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print("Auditoría detenida:", type(exc).__name__)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
