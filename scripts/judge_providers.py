"""Explicit paid judge gateway registry; isolated from NOVA runtime configuration."""
from dataclasses import dataclass, field
import hashlib
import json
import math
import re
from typing import Any

import httpx

from nova.infra.responses_client import ResponsesClient, ResponsesError

MWAPI = "https://api.mwapi.dev"
NODUS = "https://nodusroute.cloud/v1"
OUTPUT_LIMIT = 1024
TIMEOUT = 60
NODUS_TIMEOUT = 90


@dataclass(frozen=True)
class JudgeGateway:
    provider: str
    api_mode: str
    endpoint: str
    api_key: str = field(repr=False)

    def identity(self, model: str) -> dict[str, Any]:
        config = {
            "judge_provider": self.provider,
            "judge_api_mode": self.api_mode,
            "judge_endpoint": self.endpoint,
            "judge_model": model,
            "judge_speed": "standard" if self.provider == "nodusroute" else None,
            "judge_max_output_tokens": OUTPUT_LIMIT if self.provider == "nodusroute" else None,
            "judge_timeout_seconds": NODUS_TIMEOUT if self.provider == "nodusroute" else TIMEOUT,
        }
        config["judge_config_sha256"] = hashlib.sha256(
            json.dumps(config, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        return config

    def client(self, http: httpx.AsyncClient):
        if self.provider == "mwapi":
            return ResponsesClient(self.endpoint, self.api_key, timeout=TIMEOUT, client=http)
        return NodusJudgeClient(self, http)


def select_gateway(env, provider=None, api_mode=None) -> JudgeGateway:
    provider = provider or env.get("JUDGE_PROVIDER") or "mwapi"
    mode = api_mode or env.get("JUDGE_API_MODE") or "responses"
    if provider == "mwapi":
        url, key = (env.get("HOSTED_BASE_URL") or "").rstrip("/"), env.get("HOSTED_API_KEY")
        if url != MWAPI or mode != "responses":
            raise ValueError("Configuración MWAPI no autorizada")
    elif provider == "nodusroute":
        url, key = (env.get("NODUS_BASE_URL") or NODUS).rstrip("/"), env.get("NODUS_API_KEY")
        if url != NODUS or mode not in {"responses", "chat-completions"}:
            raise ValueError("Configuración Nodus Route no autorizada")
    else:
        raise ValueError("Proveedor cloud no autorizado")
    if not isinstance(key, str) or not key.strip() or key != key.strip() or any(c.isspace() for c in key):
        raise ValueError("Falta una clave válida del proveedor seleccionado")
    return JudgeGateway(provider, mode, url, key)


def _count(value):
    return value if type(value) is int and value >= 0 else None


def _finite_number(value):
    if type(value) not in (int, float) or value < 0:
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def safe_billing(data: dict) -> dict:
    """Only known scalars; never publish provider labels or grant credentials."""
    raw = data.get("nodus_billing")
    if not isinstance(raw, dict):
        return {}
    out = {}
    if raw.get("billing_source") in ("token_grant", "credits"):
        out["billing_source"] = raw["billing_source"]
    for field_name in ("tokens_billed",):
        val = _count(raw.get(field_name))
        if val is not None:
            out[field_name] = val
    for field_name in ("credit_multiplier", "total_cost_usd"):
        val = raw.get(field_name)
        if _finite_number(val):
            out[field_name] = val
    if type(raw.get("capped_at_hold")) is bool:
        out["capped_at_hold"] = raw["capped_at_hold"]
    return out


def normalize_chat(data: dict) -> dict:
    """Convert Chat envelope to Responses shape without discarding usage."""
    raw = data.get("usage")
    usage = raw if isinstance(raw, dict) else {}
    inp, out = _count(usage.get("prompt_tokens")), _count(usage.get("completion_tokens"))
    if "total_tokens" in usage and (
        inp is None or out is None or _count(usage["total_tokens"]) != inp + out
    ):
        inp = out = None
    result = {**data, "usage": {"input_tokens": inp, "output_tokens": out},
              "status": "incomplete", "output": []}
    choices = data.get("choices")
    if (not isinstance(choices, list) or len(choices) != 1 or
            not isinstance(choices[0], dict)):
        return result
    choice = choices[0]
    message = choice.get("message")
    if not isinstance(message, dict) or message.get("role") != "assistant":
        return result
    if message.get("tool_calls") or message.get("function_call"):
        return result
    if message.get("refusal"):
        result["status"] = "completed"
        content = [{"type": "refusal"}]
    elif choice.get("finish_reason") == "stop" and isinstance(message.get("content"), str):
        result["status"] = "completed"
        content = [{"type": "output_text", "text": message["content"]}]
    else:
        return result
    result["output"] = [{"type": "message", "status": "completed", "content": content}]
    return result


class NodusJudgeClient:
    """Nodus-only HTTP adapter, no redirects, fallback, tools, or retries."""
    def __init__(self, gateway: JudgeGateway, http: httpx.AsyncClient):
        if gateway.provider != "nodusroute" or gateway.endpoint != NODUS:
            raise ValueError("Destino Nodus no autorizado")
        if gateway.api_mode not in {"responses", "chat-completions"}:
            raise ValueError("Protocolo no autorizado")
        self.gateway, self.http = gateway, http

    async def models(self):
        return await self._request("GET", "/models", None)

    async def request(self, method, path, payload):
        if method != "POST" or path != "/responses":
            raise ValueError("Operación Nodus no autorizada")
        if self.gateway.api_mode == "responses":
            data = await self._request("POST", "/responses", {
                **payload, "max_output_tokens": OUTPUT_LIMIT,
            })
            usage = data.get("usage")
            if isinstance(usage, dict) and "total_tokens" in usage:
                a, b = _count(usage.get("input_tokens")), _count(usage.get("output_tokens"))
                if a is None or b is None or _count(usage["total_tokens"]) != a + b:
                    data["usage"] = {}
            return data
        return normalize_chat(await self._request("POST", "/chat/completions", {
            "model": payload["model"], "messages": payload["input"],
            "stream": False, "max_tokens": OUTPUT_LIMIT,
            "response_format": {"type": "json_object"},
        }))

    async def _request(self, method, path, payload):
        if (method, path) not in {("GET", "/models"), ("POST", "/responses"),
                                   ("POST", "/chat/completions")}:
            raise ValueError("Endpoint no autorizado")
        try:
            response = await self.http.request(
                method, NODUS + path, json=payload,
                headers={"Authorization": "Bearer " + self.gateway.api_key,
                         "X-Nodus-Speed": "standard"},
                follow_redirects=False, timeout=NODUS_TIMEOUT,
            )
        except httpx.HTTPError as exc:
            raise ResponsesError(f"Fallo de transporte: {type(exc).__name__}") from None
        # Preserve existing coarse safe error classification for either protocol.
        if not 200 <= response.status_code < 300:
            raise ResponsesError(f"Router HTTP {response.status_code} (/responses)")
        try:
            data = response.json()
        except ValueError:
            raise ResponsesError("JSON inválido del router (/responses)") from None
        if not isinstance(data, dict):
            raise ResponsesError("Formato inválido del router (/responses)")
        return data

    @staticmethod
    def metadata(response: dict, model: str) -> tuple[dict, str | None]:
        reported = response.get("model")
        metadata = {"reported_model": reported if reported == model else None}
        billing = safe_billing(response)
        metadata["billing"] = billing  # empty means unavailable, not zero
        req = response.get("request_id") or response.get("id")
        if isinstance(req, str) and re.fullmatch(r"(?:req_|resp_|chatcmpl[_-])[A-Za-z0-9_-]{1,128}", req):
            metadata["provider_response_id"] = req
        if reported != model:
            return metadata, "provider_model_mismatch"
        raw = response.get("nodus_billing")
        if isinstance(raw, dict) and "credit_multiplier" in raw:
            if not _finite_number(raw["credit_multiplier"]) or raw["credit_multiplier"] != 1:
                return metadata, "provider_speed_mismatch"
        return metadata, None
