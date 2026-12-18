"""Cliente de las rutas de desarrollo del ARM (`/api/dev/*`) del simulador de chat.

El ARM solo las expone con NODE_ENV=development y un token compartido (ARM_DEV_TOKEN).
"""

from typing import Any

import httpx

from nova.config import Settings

_TIMEOUT_SECONDS = 8.0


class ArmDevError(Exception):
    """Fallo con las rutas de desarrollo del ARM (el mensaje se muestra al usuario)."""


def _headers(settings: Settings) -> dict[str, str]:
    if not settings.arm_enabled:
        raise ArmDevError("La integración ARM está desactivada")
    token = settings.arm_dev_token.get_secret_value()
    if not token:
        raise ArmDevError("Falta ARM_DEV_TOKEN en .env (debe ser igual al del ARM en .env.local)")
    return {"X-Dev-Token": token}


async def _request(
    settings: Settings,
    method: str,
    path: str,
    *,
    body: dict[str, Any] | None = None,
    client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    url = f"{settings.arm_api_base_url.rstrip('/')}{path}"
    headers = _headers(settings)
    try:
        if client is not None:
            resp = await client.request(method, url, headers=headers, json=body)
        else:
            async with httpx.AsyncClient(timeout=_TIMEOUT_SECONDS) as http:
                resp = await http.request(method, url, headers=headers, json=body)
    except httpx.HTTPError as exc:
        raise ArmDevError(f"No se pudo conectar con el ARM en {settings.arm_api_base_url}") from exc
    if resp.status_code == 404 and not resp.headers.get("content-type", "").startswith(
        "application/json"
    ):
        raise ArmDevError(
            "El ARM rechazó la ruta de desarrollo: reinícialo con ARM_DEV_TOKEN definido "
            "y NODE_ENV=development, y revisa que el token coincida"
        )
    try:
        data = resp.json()
    except ValueError as exc:
        raise ArmDevError(f"Respuesta inesperada del ARM (HTTP {resp.status_code})") from exc
    if resp.status_code >= 400:
        raise ArmDevError(str(data.get("error") or f"El ARM respondió HTTP {resp.status_code}"))
    if not isinstance(data, dict):
        raise ArmDevError("Respuesta inesperada del ARM")
    return data


async def list_negocios(
    settings: Settings, *, client: httpx.AsyncClient | None = None
) -> list[dict[str, str]]:
    """Negocios disponibles en el ARM: [{tenantId, nombre, estado}]."""
    data = await _request(settings, "GET", "/api/dev/negocios", client=client)
    return [
        {
            "tenantId": str(n["tenantId"]),
            "nombre": str(n.get("nombre", n["tenantId"])),
            "estado": str(n.get("estado", "")),
        }
        for n in data.get("negocios", [])
    ]


async def issue_credential(
    settings: Settings, tenant_id: str, *, client: httpx.AsyncClient | None = None
) -> dict[str, str]:
    """Pide al ARM una clave de API para el negocio: {tenantId, nombre, clave, prefijo}."""
    data = await _request(
        settings, "POST", "/api/dev/credencial", body={"tenantId": tenant_id}, client=client
    )
    return {k: str(data[k]) for k in ("tenantId", "nombre", "clave", "prefijo")}
