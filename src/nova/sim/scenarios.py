"""Cargador y ejecutor de escenarios reproducibles en JSON para el simulador y CI (Fase 5)."""

import base64
import json
import uuid
from pathlib import Path
from typing import Any

import httpx

SCENARIOS_FILE = Path(__file__).with_name("scenarios_data.json")

# PNG válido 1x1 para simular una captura de comprobante pegada desde el portapapeles
SAMPLE_PNG_BYTES = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4z8AAAAMBAQDJ/pLvAAAAAElFTkSuQmCC"
)


def load_scenarios() -> list[dict[str, Any]]:
    """Lee el catálogo de escenarios guardados en JSON."""
    raw = json.loads(SCENARIOS_FILE.read_text(encoding="utf-8"))
    return [dict(item) for item in raw]


def get_scenario_by_id(scenario_id: str) -> dict[str, Any] | None:
    for sc in load_scenarios():
        if sc.get("id") == scenario_id:
            return sc
    return None


async def execute_scenario(
    client: httpx.AsyncClient,
    *,
    scenario_id: str,
    chat_id: str | None = None,
) -> dict[str, Any]:
    """Ejecuta un escenario JSON paso a paso contra los endpoints /sim/* y verifica expectativas."""
    scenario = get_scenario_by_id(scenario_id)
    if scenario is None:
        raise LookupError(f"Escenario no encontrado: {scenario_id}")

    run_tag = uuid.uuid4().hex[:8]
    target_chat = chat_id or f"sim_sc_{scenario_id[:12]}_{run_tag}"
    phone = f"+51966{run_tag[:6]}"
    idem_slots: dict[str, str] = {}
    last_payload_by_slot: dict[str, dict[str, Any]] = {}
    step_results: list[dict[str, Any]] = []
    all_passed = True

    for idx, step in enumerate(scenario.get("steps") or [], start=1):
        action = str(step["action"])
        label = str(step.get("label") or f"Paso {idx}")
        payload = dict(step.get("payload") or {})
        expect = dict(step.get("expect") or {})
        passed = True
        details: dict[str, Any] = {}

        if action == "send":
            req_body = {
                "chat_id": target_chat,
                "phone_number": phone,
                "display_name": "Cliente Escenario",
                **payload,
            }
            resp = await client.post("/sim/send", json=req_body)
            details = resp.json()
            if resp.status_code != 200:
                passed = False
            if "status" in expect and details.get("status") != expect["status"]:
                passed = False
            if "route" in expect and details.get("route") != expect["route"]:
                passed = False
            if "model_used" in expect and details.get("model_used") != expect["model_used"]:
                passed = False
            if "conversation_status" in expect:
                dbg = (await client.get("/sim/debug", params={"chat_id": target_chat})).json()
                details["conversation_status"] = dbg.get("status")
                if dbg.get("status") != expect["conversation_status"]:
                    passed = False

        elif action == "inject_outbound":
            resp = await client.post(
                "/sim/inject-outbound",
                json={"chat_id": target_chat, "recipient": phone, **payload},
            )
            details = resp.json()
            if resp.status_code != 200 or details.get("status") != expect.get("status", "sent"):
                passed = False

        elif action == "upload_and_send_sample_receipt":
            slot = str(step.get("idem_slot") or "default_slot")
            idem_val = f"sc_idem_{run_tag}_{slot}"
            idem_slots[slot] = idem_val

            up_resp = await client.post(
                "/sim/media",
                content=SAMPLE_PNG_BYTES,
                headers={
                    "Content-Type": "image/png",
                    "X-Filename": "comprobante.png",
                },
            )
            if up_resp.status_code != 200:
                passed = False
                details = {"upload_error": up_resp.text}
            else:
                media_info = up_resp.json()
                send_body = {
                    "chat_id": target_chat,
                    "phone_number": phone,
                    "display_name": "Cliente Escenario",
                    "message_type": "image",
                    "media_id": media_info["media_id"],
                    "text": str(step.get("caption") or ""),
                    "idempotency_key": idem_val,
                }
                last_payload_by_slot[slot] = send_body
                resp = await client.post("/sim/send", json=send_body)
                details = resp.json()
                if resp.status_code != 200 or details.get("status") != expect.get("status"):
                    passed = False
                if "route" in expect and details.get("route") != expect["route"]:
                    passed = False
                if "min_media_count" in expect:
                    dbg = (await client.get("/sim/debug", params={"chat_id": target_chat})).json()
                    media_cnt = int((dbg.get("counts") or {}).get("media", 0))
                    details["media_count"] = media_cnt
                    if media_cnt < int(expect["min_media_count"]):
                        passed = False

        elif action == "resend_duplicate":
            slot = str(step.get("idem_slot") or "default_slot")
            replay_body = dict(last_payload_by_slot[slot])
            resp = await client.post("/sim/send", json=replay_body)
            details = resp.json()
            if resp.status_code != 200 or details.get("status") != expect.get(
                "status", "duplicate"
            ):
                passed = False

        elif action == "set_window":
            resp = await client.post(
                "/sim/window",
                json={"chat_id": target_chat, **payload},
            )
            details = resp.json()
            if resp.status_code != 200:
                passed = False
            if "window_open" in expect and details.get("window_open") is not expect["window_open"]:
                passed = False

        elif action == "send_proactive_outbox":
            resp = await client.post(
                "/sim/proactive-outbox",
                json={"chat_id": target_chat, **payload},
            )
            details = resp.json()
            if resp.status_code != 200:
                passed = False
            if "last_outbound_type" in expect:
                msgs = (await client.get("/sim/messages", params={"chat_id": target_chat})).json()[
                    "messages"
                ]
                out_msgs = [m for m in msgs if m["direction"] == "outbound"]
                last_type = out_msgs[-1]["message_type"] if out_msgs else None
                details["last_outbound_type"] = last_type
                if last_type != expect["last_outbound_type"]:
                    passed = False

        elif action == "human_reply":
            resp = await client.post(
                "/sim/handoff/reply",
                json={"chat_id": target_chat, **payload},
            )
            details = resp.json()
            if resp.status_code != 200:
                passed = False
            msg_obj = details.get("message") or {}
            if "sender_role" in expect and msg_obj.get("sender_role") != expect["sender_role"]:
                passed = False

        elif action == "human_resume":
            resp = await client.post(
                "/sim/handoff/resume",
                json={"chat_id": target_chat, **payload},
            )
            details = resp.json()
            if resp.status_code != 200 or details.get("status") != expect.get(
                "conversation_status", "open"
            ):
                passed = False

        else:
            passed = False
            details = {"error": f"Acción desconocida: {action}"}

        if not passed:
            all_passed = False

        step_results.append(
            {
                "step": idx,
                "label": label,
                "action": action,
                "passed": passed,
                "details": details,
            }
        )

    return {
        "scenario_id": scenario_id,
        "title": scenario.get("title"),
        "chat_id": target_chat,
        "passed": all_passed,
        "steps": step_results,
    }
