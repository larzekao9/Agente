"""Cliente de la API de plataforma de Kapso para conectar números de WhatsApp por negocio (4.3)."""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import structlog

from nova.channel.negocios import recargar
from nova.config import Settings
from nova.infra.db import get_db_connection
from nova.ops.observability import emit_operational_alert

logger = structlog.get_logger(__name__)

EVENTOS_WEBHOOK_NUMERO = [
    "whatsapp.message.received",
    "whatsapp.message.sent",
    "whatsapp.message.delivered",
    "whatsapp.message.read",
    "whatsapp.message.failed",
]

_ULTIMO_REINTENTO_WEBHOOK: dict[str, float] = {}


class KapsoPlataformaError(RuntimeError):
    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class KapsoPlataformaClient:
    """Llamadas a `{KAPSO_API_BASE_URL}/platform/v1` con cabecera `X-API-Key` y plazo de 15 s."""

    def __init__(self, settings: Settings, *, client: httpx.AsyncClient | None = None) -> None:
        self._base = f"{settings.kapso_api_base_url.rstrip('/')}/platform/v1"
        self._api_key = settings.kapso_api_key.get_secret_value()
        self._client = client

    async def _req(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        params: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        headers = {"X-API-Key": self._api_key, "Content-Type": "application/json"}
        owns = self._client is None
        http = self._client or httpx.AsyncClient(timeout=15.0)
        try:
            resp = await http.request(
                method,
                f"{self._base}{path}",
                headers=headers,
                json=json_body,
                params=params,
            )
        except httpx.HTTPError as exc:
            raise KapsoPlataformaError(f"Error de red con Kapso: {exc}") from exc
        finally:
            if owns:
                await http.aclose()

        if resp.status_code >= 400:
            raise KapsoPlataformaError(
                f"Kapso respondió {resp.status_code}: {resp.text[:240]}",
                status_code=resp.status_code,
            )
        data = resp.json() if resp.content else {}
        return data if isinstance(data, dict) else {}

    async def crear_o_buscar_customer(self, *, tenant_id: str, nombre: str) -> str:
        try:
            res = await self._req(
                "POST",
                "/customers",
                json_body={"customer": {"name": nombre, "external_customer_id": tenant_id}},
            )
            cid = str((res.get("data") or {}).get("id") or res.get("id") or "")
            if cid:
                return cid
        except KapsoPlataformaError as exc:
            if exc.status_code not in (409, 422):
                raise
        lista = await self._req("GET", "/customers", params={"external_customer_id": tenant_id})
        items = lista.get("data") or []
        if isinstance(items, list):
            for it in items:
                if isinstance(it, dict) and it.get("id"):
                    return str(it["id"])
        raise KapsoPlataformaError("Kapso no devolvió customer_id para el negocio")

    async def crear_setup_link(
        self, *, customer_id: str, arm_url_publica: str
    ) -> tuple[str, datetime | None]:
        base = arm_url_publica.rstrip("/")
        res = await self._req(
            "POST",
            f"/customers/{customer_id}/setup_links",
            json_body={
                "setup_link": {
                    "allowed_connection_types": ["coexistence", "dedicated"],
                    "meta_billing_mode": "customer_managed",
                    "language": "es",
                    "success_redirect_url": f"{base}/panel/agente?whatsapp=listo",
                    "failure_redirect_url": f"{base}/panel/agente?whatsapp=error",
                }
            },
        )
        data = res.get("data") or res
        url = str(data.get("url") or "")
        if not url:
            raise KapsoPlataformaError("Kapso no devolvió enlace de conexión")
        exp_raw = data.get("expires_at")
        expira: datetime | None = None
        if isinstance(exp_raw, str) and exp_raw:
            expira = datetime.fromisoformat(exp_raw.replace("Z", "+00:00"))
        return url, expira

    async def obtener_numero_visible(self, phone_number_id: str) -> str | None:
        try:
            res = await self._req(
                "GET",
                "/whatsapp/phone_numbers",
                params={"phone_number_id": phone_number_id},
            )
            for it in res.get("data") or []:
                if isinstance(it, dict) and str(it.get("id") or "") == phone_number_id:
                    vis = it.get("display_phone_number")
                    return str(vis) if vis else None
        except KapsoPlataformaError as exc:
            logger.warning("kapso_numero_visible_fallo", error=str(exc)[:160])
        return None

    async def asegurar_webhook_numero(
        self, *, phone_number_id: str, webhook_url: str, secret_key: str
    ) -> str:
        existentes = await self._req("GET", f"/whatsapp/phone_numbers/{phone_number_id}/webhooks")
        for wh in existentes.get("data") or []:
            if isinstance(wh, dict) and str(wh.get("url") or "").rstrip("/") == webhook_url.rstrip(
                "/"
            ):
                wh_id = str(wh.get("id") or "existing")
                eventos_actuales = set(wh.get("events") or [])
                activo = wh.get("active", True) is True
                faltan_eventos = not set(EVENTOS_WEBHOOK_NUMERO).issubset(eventos_actuales)
                if faltan_eventos or not activo:
                    cuerpo = {
                        "whatsapp_webhook": {
                            "events": EVENTOS_WEBHOOK_NUMERO,
                            "active": True,
                            "secret_key": secret_key,
                        }
                    }
                    try:
                        await self._req(
                            "PATCH",
                            f"/whatsapp/phone_numbers/{phone_number_id}/webhooks/{wh_id}",
                            json_body=cuerpo,
                        )
                    except KapsoPlataformaError as exc:
                        if exc.status_code != 404:
                            raise
                        await self._req("PATCH", f"/whatsapp/webhooks/{wh_id}", json_body=cuerpo)
                return wh_id

        creado = await self._req(
            "POST",
            f"/whatsapp/phone_numbers/{phone_number_id}/webhooks",
            json_body={
                "whatsapp_webhook": {
                    "url": webhook_url,
                    "events": EVENTOS_WEBHOOK_NUMERO,
                    "secret_key": secret_key,
                }
            },
        )
        data = creado.get("data") or creado
        return str(data.get("id") or "created")


async def crear_o_reusar_enlace(
    settings: Settings,
    *,
    tenant_id: str,
    nombre: str,
    arm_url_publica: str,
    http_client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """Crea o reutiliza un enlace de conexión de WhatsApp en Kapso (4.3.1–4.3.3)."""
    if settings.nova_env != "development" and not arm_url_publica.startswith("https://"):
        raise KapsoPlataformaError("ARM_URL_PUBLICA debe usar https en producción", status_code=400)

    async with get_db_connection(settings, register_pgvector=False) as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "INSERT INTO tenants (tenant_id, name) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                (tenant_id, nombre or tenant_id),
            )
            await cur.execute(
                """
                SELECT customer_id, enlace_url, enlace_expira_en, estado
                FROM canales_negocio
                WHERE tenant_id = %s AND tipo = 'whatsapp'
                """,
                (tenant_id,),
            )
            canal = await cur.fetchone()
        await conn.commit()

    ahora = datetime.now(UTC)
    expira_guardada = canal.get("enlace_expira_en") if canal else None
    if (
        canal
        and canal.get("enlace_url")
        and isinstance(expira_guardada, datetime)
        and expira_guardada > ahora + timedelta(hours=1)
        and canal.get("estado") != "conectado"
    ):
        return {
            "enlace_url": str(canal["enlace_url"]),
            "expira_en": expira_guardada.isoformat(),
        }

    kapso = KapsoPlataformaClient(settings, client=http_client)
    customer_id = str(canal["customer_id"]) if canal and canal.get("customer_id") else ""
    if not customer_id:
        customer_id = await kapso.crear_o_buscar_customer(
            tenant_id=tenant_id, nombre=nombre or tenant_id
        )
        # Guardar customer_id enseguida en su propia transacción (4.3.2)
        async with get_db_connection(settings, register_pgvector=False) as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    """
                    INSERT INTO canales_negocio (tenant_id, tipo, proveedor, customer_id, estado)
                    VALUES (%s, 'whatsapp', 'kapso', %s, 'conectando')
                    ON CONFLICT (tenant_id, tipo)
                    DO UPDATE SET customer_id = EXCLUDED.customer_id, updated_at = NOW()
                    """,
                    (tenant_id, customer_id),
                )
            await conn.commit()

    enlace_url, expira_en = await kapso.crear_setup_link(
        customer_id=customer_id, arm_url_publica=arm_url_publica
    )
    async with get_db_connection(settings, register_pgvector=False) as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                """
                UPDATE canales_negocio
                SET enlace_url = %s,
                    enlace_expira_en = %s,
                    estado = CASE WHEN estado = 'conectado' THEN 'conectado' ELSE 'conectando' END,
                    ultimo_error = NULL,
                    updated_at = NOW()
                WHERE tenant_id = %s AND tipo = 'whatsapp'
                """,
                (enlace_url, expira_en, tenant_id),
            )
        await conn.commit()
    await recargar(settings)
    return {
        "enlace_url": enlace_url,
        "expira_en": expira_en.isoformat() if expira_en else None,
    }


async def configurar_webhook_y_conectar(
    settings: Settings,
    *,
    tenant_id: str,
    phone_number_id: str,
    http_client: httpx.AsyncClient | None = None,
) -> str:
    """Crea el webhook del número en Kapso y marca `conectado` solo si tiene éxito (4.3.4–4.3.5)."""
    kapso = KapsoPlataformaClient(settings, client=http_client)
    numero_visible = await kapso.obtener_numero_visible(phone_number_id)
    webhook_base = settings.nova_url_publica.rstrip("/")
    webhook_url = f"{webhook_base}/webhooks/kapso" if webhook_base else ""
    try:
        if not webhook_url:
            raise KapsoPlataformaError("Falta NOVA_URL_PUBLICA para registrar el webhook")
        wh_id = await kapso.asegurar_webhook_numero(
            phone_number_id=phone_number_id,
            webhook_url=webhook_url,
            secret_key=settings.kapso_webhook_secret.get_secret_value(),
        )
        async with get_db_connection(settings, register_pgvector=False) as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    """
                    UPDATE canales_negocio
                    SET external_id = %s,
                        numero_visible = COALESCE(%s, numero_visible),
                        webhook_id = %s,
                        estado = 'conectado',
                        enlace_url = NULL,
                        enlace_expira_en = NULL,
                        ultimo_error = NULL,
                        conectado_en = COALESCE(conectado_en, NOW()),
                        updated_at = NOW()
                    WHERE tenant_id = %s AND tipo = 'whatsapp'
                    """,
                    (phone_number_id, numero_visible, wh_id, tenant_id),
                )
            await conn.commit()
        await recargar(settings)
        return "conectado"
    except Exception as exc:  # noqa: BLE001
        err_txt = str(exc)[:240]
        async with get_db_connection(settings, register_pgvector=False) as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    """
                    UPDATE canales_negocio
                    SET external_id = %s,
                        numero_visible = COALESCE(%s, numero_visible),
                        estado = 'con_falla',
                        ultimo_error = %s,
                        updated_at = NOW()
                    WHERE tenant_id = %s AND tipo = 'whatsapp'
                    """,
                    (phone_number_id, numero_visible, err_txt, tenant_id),
                )
            await conn.commit()
        await recargar(settings)
        return "con_falla"


async def reintentar_webhook_si_toca(
    settings: Settings,
    *,
    tenant_id: str,
    phone_number_id: str,
    http_client: httpx.AsyncClient | None = None,
) -> str:
    """Reintento perezoso desde POST /estado, máximo uno por minuto (4.3.5)."""
    ahora = time.monotonic()
    if ahora - _ULTIMO_REINTENTO_WEBHOOK.get(tenant_id, 0.0) < 60.0:
        return "con_falla"
    _ULTIMO_REINTENTO_WEBHOOK[tenant_id] = ahora
    return await configurar_webhook_y_conectar(
        settings,
        tenant_id=tenant_id,
        phone_number_id=phone_number_id,
        http_client=http_client,
    )


async def procesar_evento_proyecto(
    settings: Settings,
    *,
    event: str,
    payload: dict[str, Any],
    http_client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """Maneja `whatsapp.phone_number.created`, `.disconnected` y `.deleted` (4.3.4–4.3.7)."""
    raw_data = payload.get("data")
    data: dict[str, Any] = raw_data if isinstance(raw_data, dict) else payload
    phone_id = str(data.get("phone_number_id") or data.get("id") or "").strip()
    raw_cust = data.get("customer")
    customer_obj: dict[str, Any] = raw_cust if isinstance(raw_cust, dict) else {}
    customer_id = str(customer_obj.get("id") or data.get("customer_id") or "").strip()

    if event in (
        "whatsapp.phone_number.disconnected",
        "whatsapp.phone_number.deleted",
        "whatsapp.phone_number.offboarded",
    ):
        if not phone_id and not customer_id:
            return {"status": "ignored"}
        async with get_db_connection(settings, register_pgvector=False) as conn:
            async with conn.cursor() as cur:
                if phone_id:
                    await cur.execute(
                        """
                        UPDATE canales_negocio
                        SET estado = 'desconectado',
                            external_id = NULL,
                            enlace_url = NULL,
                            enlace_expira_en = NULL,
                            updated_at = NOW()
                        WHERE tipo = 'whatsapp' AND external_id = %s
                        RETURNING tenant_id
                        """,
                        (phone_id,),
                    )
                else:
                    await cur.execute(
                        """
                        UPDATE canales_negocio
                        SET estado = 'desconectado',
                            external_id = NULL,
                            enlace_url = NULL,
                            enlace_expira_en = NULL,
                            updated_at = NOW()
                        WHERE tipo = 'whatsapp' AND customer_id = %s
                        RETURNING tenant_id
                        """,
                        (customer_id,),
                    )
                row = await cur.fetchone()
            if row:
                await emit_operational_alert(
                    conn,
                    tenant_id=str(row["tenant_id"]),
                    severity="warning",
                    alert_type="whatsapp_disconnected",
                    message="El número de WhatsApp se desconectó.",
                    details={"event": event, "phone_number_id": phone_id},
                )
            await conn.commit()
        await recargar(settings)
        return {"status": "disconnected" if row else "ignored"}

    if event in ("whatsapp.phone_number.created", "whatsapp.phone_number.reconnected"):
        if not customer_id or not phone_id:
            return {"status": "ignored"}
        async with (
            get_db_connection(settings, register_pgvector=False) as conn,
            conn.cursor() as cur,
        ):
            await cur.execute(
                "SELECT tenant_id FROM canales_negocio "
                "WHERE proveedor = 'kapso' AND customer_id = %s",
                (customer_id,),
            )
            dueno = await cur.fetchone()
            if dueno is None:
                logger.warning("kapso_proyecto_customer_desconocido", customer_id=customer_id)
                return {"status": "ignored"}
            tenant_id = str(dueno["tenant_id"])

            await cur.execute(
                """
                SELECT tenant_id FROM canales_negocio
                WHERE proveedor = 'kapso' AND external_id = %s AND tenant_id <> %s
                """,
                (phone_id, tenant_id),
            )
            otro = await cur.fetchone()
            if otro is not None:
                raise KapsoPlataformaError(
                    "Ese número ya está asignado a otro negocio.", status_code=409
                )

        estado = await configurar_webhook_y_conectar(
            settings,
            tenant_id=tenant_id,
            phone_number_id=phone_id,
            http_client=http_client,
        )
        return {"status": "ok", "tenant_id": tenant_id, "estado": estado}

    return {"status": "ignored"}
