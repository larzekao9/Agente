"""Verificación de eventos firmados del ARM (HMAC-SHA256 sobre `"<timestamp>.<bytes crudos>"`)."""

import hashlib
import hmac
import time

from fastapi import HTTPException, Request, status

from nova.channel.negocios import asegurar_cargado
from nova.config import get_settings


def compute_arm_event_signature(raw_body: bytes, timestamp: str, secret: str) -> str:
    mac = hmac.new(secret.encode("utf-8"), f"{timestamp}.".encode() + raw_body, hashlib.sha256)
    return f"sha256={mac.hexdigest()}"


def verify_arm_event_signature(
    raw_body: bytes,
    *,
    signature: str | None,
    timestamp: str | None,
    secret: str,
    tolerance_seconds: int = 300,
    now: float | None = None,
) -> bool:
    """Falso si falta algo, el timestamp sale de la ventana o la firma no coincide."""
    if not secret or not signature or not timestamp:
        return False
    try:
        sent_at = int(timestamp)
    except ValueError:
        return False
    if abs((now if now is not None else time.time()) - sent_at) > tolerance_seconds:
        return False
    expected = compute_arm_event_signature(raw_body, timestamp, secret)
    return hmac.compare_digest(expected, signature.strip().lower())


def compute_arm_inbox_signature(
    method: str,
    path_with_query: str,
    raw_body: bytes,
    timestamp: str,
    secret: str,
    tenant_id: str,
) -> str:
    """Firma D8: HMAC-SHA256 sobre `"<timestamp>.<MÉTODO> <ruta>\\n<tenant>\\n<cuerpo>"`.

    El negocio va firmado: una petición capturada no se puede repetir cambiando `X-Tenant-Id`.
    """
    prefix = f"{timestamp}.{method.upper()} {path_with_query}\n{tenant_id}\n".encode()
    mac = hmac.new(secret.encode("utf-8"), prefix + raw_body, hashlib.sha256)
    return f"sha256={mac.hexdigest()}"


def verify_arm_inbox_signature(
    method: str,
    path_with_query: str,
    raw_body: bytes,
    *,
    tenant_id: str,
    signature: str | None,
    timestamp: str | None,
    secret: str,
    tolerance_seconds: int = 300,
    now: float | None = None,
) -> bool:
    """Verifica llamadas firmadas ARM → agente (D8) con ventana de 5 minutos."""
    if not secret or not signature or not timestamp or not tenant_id:
        return False
    try:
        sent_at = int(timestamp)
    except ValueError:
        return False
    if abs((now if now is not None else time.time()) - sent_at) > tolerance_seconds:
        return False
    expected = compute_arm_inbox_signature(
        method, path_with_query, raw_body, timestamp, secret, tenant_id
    )
    return hmac.compare_digest(expected, signature.strip().lower())


async def verificar_peticion_arm(
    request: Request,
    *,
    permitir_plataforma: bool = False,
    settings: object | None = None,
) -> tuple[str, bytes]:
    """Verifica firma D8 de llamadas ARM → Nova y restringe `_plataforma` a rutas globales."""
    from nova.config import Settings

    cfg = settings if isinstance(settings, Settings) else get_settings()
    raw_body = await request.body()
    tenant_id = (request.headers.get("X-Tenant-Id") or "").strip()
    if not tenant_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Falta cabecera X-Tenant-Id"
        )
    if tenant_id == "_plataforma" and not permitir_plataforma:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Identificador _plataforma no permitido en esta ruta",
        )
    path_with_query = request.url.path
    if request.url.query:
        path_with_query = f"{path_with_query}?{request.url.query}"
    ok = verify_arm_inbox_signature(
        request.method,
        path_with_query,
        raw_body,
        tenant_id=tenant_id,
        signature=request.headers.get("X-Arm-Signature"),
        timestamp=request.headers.get("X-Arm-Timestamp"),
        secret=cfg.arm_events_secret.get_secret_value(),
        tolerance_seconds=cfg.arm_events_tolerance_seconds,
    )
    if not ok:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Firma inválida")
    await asegurar_cargado(cfg)
    return tenant_id, raw_body
