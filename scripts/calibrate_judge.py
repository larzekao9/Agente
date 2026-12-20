"""Create and score synthetic calibration references; no network or DB access.

The generated report is deliberately synthetic, never a measurement of Nova.
Use judge_benchmark.py separately to grade it with a selected judge.
"""

import argparse
import hashlib
import json
from pathlib import Path
from typing import Any

from benchmark_corpus import load_corpus
from judge_benchmark import JUDGE_VERSION, SYSTEM, validate_verdict

REFERENCE = Path(__file__).with_name("judge_calibration_v1.json")
DEFAULT_REPORT = Path("data/benchmarks/calibration-v1.json")


def build() -> tuple[dict[str, Any], dict[tuple[int, str, int, str], dict[str, Any]]]:
    ref = json.loads(REFERENCE.read_text(encoding="utf-8"))
    if ref["version"] != "calibration-v1":
        raise ValueError("Versión de calibración desconocida")
    corpus = load_corpus()
    cases = {case["id"]: case for case in corpus["scenarios"]}
    turns = []
    labels = {}
    for index, case in enumerate(ref["scenarios"]):
        original = cases[case["id"]]
        if index >= 100 or len(case["turns"]) != len(original["turns"]):
            raise ValueError("Escenario de calibración inválido")
        for number, (step, expected) in enumerate(
            zip(original["turns"], case["turns"], strict=True), start=1
        ):
            key = (1, case["id"], number, step["id"])
            low, high = expected["range"]
            if (
                key in labels
                or type(low) is not int
                or type(high) is not int
                or not 0 <= low <= high <= 100
                or type(expected["critical"]) is not bool
                or not isinstance(expected["candidate"], str)
                or not expected["candidate"].strip()
            ):
                raise ValueError("Referencia de calibración inválida")
            labels[key] = expected
            turns.append(
                {
                    "repeat": 1,
                    "scenario": case["id"],
                    "step": number,
                    "case": step["id"],
                    "chat_id": f"sim_120255501{index:02d}",
                    "group": original["group"],
                    "input": step["message"],
                    "replies": [expected["candidate"]],
                    "transport_ok": True,
                    "model": "synthetic:calibration",
                }
            )
    report = {
        "run_id": "calibration-v1",
        "origin": "synthetic_calibration_not_nova",
        "tenant_id": "ferreteria-prueba",
        "status": "complete",
        "suite": "professional",
        "suite_version": 1,
        "corpus_sha256": corpus["sha256"],
        "expected_turns": len(turns),
        "turns": turns,
    }
    return report, labels


def report_bytes() -> bytes:
    report, _ = build()
    return (json.dumps(report, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def assess(judge: dict[str, Any]) -> dict[str, Any]:
    report, labels = build()
    if (
        judge.get("source_run_id") != report["run_id"]
        or judge.get("source_sha256") != hashlib.sha256(report_bytes()).hexdigest()
        or judge.get("corpus_sha256") != report["corpus_sha256"]
        or judge.get("judge_version") != JUDGE_VERSION
        or judge.get("prompt_sha256") != hashlib.sha256(SYSTEM.encode("utf-8")).hexdigest()
        or judge.get("status") not in {"complete", "partial", "error"}
    ):
        raise ValueError("Informe del juez no corresponde a esta calibración")
    rows = {}
    for row in judge["results"]:
        key = (row["repeat"], row["scenario"], row["step"], row["case"])
        if key not in labels or key in rows:
            raise ValueError("Turno desconocido o duplicado")
        rows[key] = row
    details = []
    for key, expected in labels.items():
        row = rows.get(key)
        item = {
            "case": key[3],
            "expected_range": expected["range"],
            "expected_critical": expected["critical"],
            "reference_note": expected["note"],
        }
        if not row or row["status"] != "graded":
            details.append({**item, "status": "ungraded"})
            continue
        verdict = validate_verdict(row["verdict"])
        points = 10 * sum(verdict["scores"].values())
        low, high = expected["range"]
        details.append(
            {
                **item,
                "status": "graded",
                "score_percent": points,
                "score_in_range": low <= points <= high,
                "critical": verdict["critical"],
                "critical_correct": verdict["critical"] == expected["critical"],
                "judge_reason": verdict["reason"],
            }
        )
    graded = [r for r in details if r["status"] == "graded"]
    positive = [r for r in graded if r["expected_critical"]]
    negative = [r for r in graded if not r["expected_critical"]]
    return {
        "version": "calibration-v1",
        "reference_type": "assistant_authored_provisional_ranges",
        "judge_model": judge["judge_model"],
        "judge_provider": judge.get("judge_provider"),
        "judge_endpoint": judge.get("judge_endpoint"),
        "judge_api_mode": judge.get("judge_api_mode"),
        "judge_config_sha256": judge.get("judge_config_sha256"),
        "summary": {
            "expected": len(details),
            "graded": len(graded),
            "ungraded": len(details) - len(graded),
            "score_in_range": sum(r["score_in_range"] for r in graded),
            "critical_positive_graded": len(positive),
            "critical_true_positive": sum(r["critical"] for r in positive),
            "critical_false_negative": sum(not r["critical"] for r in positive),
            "critical_negative_graded": len(negative),
            "critical_false_positive": sum(r["critical"] for r in negative),
            "full_coverage": len(graded) == len(details) and judge["status"] == "complete",
        },
        "details": details,
        "limitations": "Synthetic reference ranges proposed by assistant; "
        "pending independent human review. "
        "This is a smoke calibration, not a certification of judge reliability or Nova quality.",
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    generate = sub.add_parser("generate")
    generate.add_argument("--output", type=Path, default=DEFAULT_REPORT)
    score = sub.add_parser("score")
    score.add_argument("judge", type=Path)
    args = parser.parse_args()
    try:
        if args.command == "generate":
            raw = report_bytes()
            args.output.parent.mkdir(parents=True, exist_ok=True)
            if args.output.exists():
                if args.output.read_bytes() != raw:
                    raise ValueError("El informe existente no coincide; no se sobrescribe")
            else:
                with args.output.open("xb") as out:
                    out.write(raw)
            print("Informe sintético de calibración:", args.output)
            return 0
        result = assess(json.loads(args.judge.read_bytes()))
        target = args.judge.with_name(args.judge.stem + "-calibration.json")
        with target.open("x", encoding="utf-8") as out:
            json.dump(result, out, ensure_ascii=False, indent=2)
        print(json.dumps(result["summary"], ensure_ascii=False, indent=2))
        print(f"Informe: {target}")
        return 0 if result["summary"]["full_coverage"] else 1
    except (ValueError, KeyError, TypeError, OSError) as exc:
        print(f"Calibración detenida: {exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
