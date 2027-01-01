"""Pruebas de Fase 3 (Nova): /arm/plataforma/*, versiones desordenadas, resumen, pausa y Kapso."""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from nova.config import Settings, get_settings
from nova.infra.db import get_db_connection
from nova.security.arm_events_auth import compute_arm_inbox_signature


def _headers_arm(method: str, path: str, body: bytes, tenant: str, secret: str) -> dict[str, str]:
    ts = str(int(time.time()))
    sig = compute_arm_inbox_signature(method, path, body, ts, secret, tenant)
    return {
        "X-Tenant-Id": tenant,
        "X-Arm-Timestamp": ts,
        "X-Arm-Signature": sig,
        "Content-Type": "application/json",
    }


def _sign_kapso(body: bytes, secret: str) -> str:
    return hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def _foto(version: int, nombre: str = "Casa Electro") -> dict[str, Any]:
    return {
        "version": version,
        "nombre": nombre,
        "servicio": "activo",
        "credencial_version": 1,
        "zona_horaria": "America/La_Paz",
        "horario": {"lunes": [{"desde": "08:00", "hasta": "18:30"}], "domingo": []},
        "limite_conversaciones": 300,
        "agente": {
            "encendido": True,
            "nombre": "Sofía",
            "trato": "usted",
            "atiende": "siempre",
            "indicaciones": "Los lunes no hay delivery.",
        },
    }


async def test_plataforma_negocio_versiones_resumen_y_pausa(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from nova.channel.negocios import registro
    from nova.main import create_app

    secret = "secreto-de-prueba-de-32-caracteres!!"
    cfg: Settings = get_settings().model_copy(
        update={
            "arm_events_secret": SecretStr(secret),
            "kapso_webhook_secret": SecretStr("whsec_fase3"),
            "kapso_api_key": SecretStr("k_fase3"),
            "nova_url_publica": "https://nova.ejemplo.com",
        }
    )
    monkeypatch.setattr("nova.channel.arm_plataforma_router.get_settings", lambda: cfg)
    monkeypatch.setattr("nova.security.arm_events_auth.get_settings", lambda: cfg)
    monkeypatch.setattr("nova.channel.arm_inbox_router.get_settings", lambda: cfg)
    monkeypatch.setattr("nova.main.get_settings", lambda: cfg)

    app = create_app(cfg)
    client = TestClient(app)

    # 1. _plataforma rechazado en /negocio y en /arm/bandeja
    b_bad = json.dumps(_foto(1)).encode()
    r_bad = client.post(
        "/arm/plataforma/negocio",
        content=b_bad,
        headers=_headers_arm("POST", "/arm/plataforma/negocio", b_bad, "_plataforma", secret),
    )
    assert r_bad.status_code in (400, 403)

    r_band = client.get(
        "/arm/bandeja/conversaciones",
        headers=_headers_arm("GET", "/arm/bandeja/conversaciones", b"", "_plataforma", secret),
    )
    assert r_band.status_code in (400, 403)

    # 2. Foto v5 entra y recarga registro
    b5 = json.dumps(_foto(5, "Electro v5")).encode()
    r5 = client.post(
        "/arm/plataforma/negocio",
        content=b5,
        headers=_headers_arm("POST", "/arm/plataforma/negocio", b5, "neg_f3", secret),
    )
    assert r5.status_code == 200
    assert r5.json()["version"] == 5
    assert registro().por_tenant["neg_f3"][0] is not None
    assert registro().por_tenant["neg_f3"][0].nombre == "Electro v5"

    # 3. Foto v3 (menor/desordenada) responde 200 con vigente 5 y no pisa
    b3 = json.dumps(_foto(3, "Electro vieja")).encode()
    r3 = client.post(
        "/arm/plataforma/negocio",
        content=b3,
        headers=_headers_arm("POST", "/arm/plataforma/negocio", b3, "neg_f3", secret),
    )
    assert r3.status_code == 200
    assert r3.json()["version"] == 5
    assert registro().por_tenant["neg_f3"][0] is not None
    assert registro().por_tenant["neg_f3"][0].nombre == "Electro v5"

    # 4. Cuerpo inválido -> 422
    b_inv = json.dumps({"version": "mal", "servicio": "invalido"}).encode()
    r_inv = client.post(
        "/arm/plataforma/negocio",
        content=b_inv,
        headers=_headers_arm("POST", "/arm/plataforma/negocio", b_inv, "neg_f3", secret),
    )
    assert r_inv.status_code == 422

    # 5. Estado del negocio
    r_est = client.post(
        "/arm/plataforma/estado",
        content=b"{}",
        headers=_headers_arm("POST", "/arm/plataforma/estado", b"{}", "neg_f3", secret),
    )
    assert r_est.status_code == 200
    assert r_est.json()["version"] == 5

    # 6. Resumen y pausa general con _plataforma
    b_pausa = json.dumps({"pausada": True, "motivo": "mantenimiento", "quien": "admin"}).encode()
    r_pausa = client.post(
        "/arm/plataforma/pausa-general",
        content=b_pausa,
        headers=_headers_arm(
            "POST", "/arm/plataforma/pausa-general", b_pausa, "_plataforma", secret
        ),
    )
    assert r_pausa.status_code == 200
    assert registro().plataforma_pausada is True

    b_res = json.dumps({}).encode()
    r_res = client.post(
        "/arm/plataforma/resumen",
        content=b_res,
        headers=_headers_arm("POST", "/arm/plataforma/resumen", b_res, "_plataforma", secret),
    )
    assert r_res.status_code == 200
    assert "negocios" in r_res.json()

    # Restaurar pausa general a False
    b_off = json.dumps({"pausada": False, "motivo": "fin", "quien": "admin"}).encode()
    client.post(
        "/arm/plataforma/pausa-general",
        content=b_off,
        headers=_headers_arm("POST", "/arm/plataforma/pausa-general", b_off, "_plataforma", secret),
    )


async def test_kapso_conectar_whatsapp_enlace_webhook_y_conflictos(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from nova.channel.negocios import registro
    from nova.main import create_app

    secret = "secreto-de-prueba-de-32-caracteres!!"
    wh_secret = "whsec_kapso_proyecto"
    cfg: Settings = get_settings().model_copy(
        update={
            "arm_events_secret": SecretStr(secret),
            "kapso_webhook_secret": SecretStr(wh_secret),
            "kapso_api_key": SecretStr("k_test"),
            "kapso_api_base_url": "https://api.kapso.fake",
            "nova_url_publica": "https://nova.ejemplo.com",
        }
    )
    monkeypatch.setattr("nova.channel.arm_plataforma_router.get_settings", lambda: cfg)
    monkeypatch.setattr("nova.security.arm_events_auth.get_settings", lambda: cfg)
    monkeypatch.setattr("nova.channel.webhook_router.get_settings", lambda: cfg)
    monkeypatch.setattr("nova.main.get_settings", lambda: cfg)

    llamadas_kapso: list[tuple[str, str, dict[str, Any] | None]] = []
    fallar_webhook = {"activo": False}

    def kapso_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode()) if request.content else None
        llamadas_kapso.append((request.method, request.url.path, body))
        if request.method == "POST" and request.url.path.endswith("/customers"):
            return httpx.Response(201, json={"data": {"id": "cust_kapso_1"}})
        if request.method == "POST" and "/setup_links" in request.url.path:
            return httpx.Response(
                201,
                json={
                    "data": {
                        "url": "https://connect.kapso.fake/link-1",
                        "expires_at": "2030-01-01T00:00:00Z",
                    }
                },
            )
        if request.method == "GET" and request.url.path.endswith("/whatsapp/phone_numbers"):
            return httpx.Response(
                200,
                json={"data": [{"id": "PN_100", "display_phone_number": "+591 700-12345"}]},
            )
        if request.method == "GET" and "/webhooks" in request.url.path:
            return httpx.Response(200, json={"data": []})
        if request.method == "POST" and "/webhooks" in request.url.path:
            if fallar_webhook["activo"]:
                return httpx.Response(500, text="boom")
            return httpx.Response(201, json={"data": {"id": "wh_100"}})
        return httpx.Response(404)

    transport = httpx.MockTransport(kapso_handler)
    app = create_app(cfg)
    app.state.kapso_plataforma_client = httpx.AsyncClient(transport=transport)
    client = TestClient(app)

    async with get_db_connection(cfg, register_pgvector=False) as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "INSERT INTO tenants (tenant_id, name) VALUES ('neg_wa_1', 'Neg 1'), "
                "('neg_wa_2', 'Neg 2') ON CONFLICT DO NOTHING"
            )
        await conn.commit()

    # 1. Crear enlace -> crea customer + setup_link; segunda llamada reusa el vigente
    b_link = json.dumps({"nombre": "Neg 1", "arm_url_publica": "https://arm.ejemplo.com"}).encode()
    r1 = client.post(
        "/arm/plataforma/whatsapp/enlace",
        content=b_link,
        headers=_headers_arm("POST", "/arm/plataforma/whatsapp/enlace", b_link, "neg_wa_1", secret),
    )
    assert r1.status_code == 200
    assert r1.json()["enlace_url"] == "https://connect.kapso.fake/link-1"

    r2 = client.post(
        "/arm/plataforma/whatsapp/enlace",
        content=b_link,
        headers=_headers_arm("POST", "/arm/plataforma/whatsapp/enlace", b_link, "neg_wa_1", secret),
    )
    assert r2.status_code == 200
    assert len([c for c in llamadas_kapso if "/setup_links" in c[1]]) == 1

    # 2. Webhook con customer desconocido -> ignored
    ev_desc = json.dumps(
        {
            "event": "whatsapp.phone_number.created",
            "data": {"phone_number_id": "PN_999", "customer": {"id": "cust_desconocido"}},
        }
    ).encode()
    rd = client.post(
        "/webhooks/kapso/proyecto",
        content=ev_desc,
        headers={
            "X-Webhook-Signature": _sign_kapso(ev_desc, wh_secret),
            "X-Webhook-Event": "whatsapp.phone_number.created",
        },
    )
    assert rd.status_code == 200
    assert rd.json()["status"] == "ignored"

    # 3. Webhook fallo al crear webhook de número -> queda con_falla
    fallar_webhook["activo"] = True
    ev_ok = json.dumps(
        {
            "event": "whatsapp.phone_number.created",
            "data": {"phone_number_id": "PN_100", "customer": {"id": "cust_kapso_1"}},
        }
    ).encode()
    rf = client.post(
        "/webhooks/kapso/proyecto",
        content=ev_ok,
        headers={
            "X-Webhook-Signature": _sign_kapso(ev_ok, wh_secret),
            "X-Webhook-Event": "whatsapp.phone_number.created",
        },
    )
    assert rf.status_code == 200
    assert rf.json()["estado"] == "con_falla"

    # 4. Reintento exitoso -> conectado y webhook suscribe `whatsapp.message.sent`
    fallar_webhook["activo"] = False
    rok = client.post(
        "/webhooks/kapso/proyecto",
        content=ev_ok,
        headers={
            "X-Webhook-Signature": _sign_kapso(ev_ok, wh_secret),
            "X-Webhook-Event": "whatsapp.phone_number.created",
        },
    )
    assert rok.status_code == 200
    assert rok.json()["estado"] == "conectado"
    assert registro().canales.get("PN_100") == "neg_wa_1"
    wh_posts = [c[2] for c in llamadas_kapso if c[0] == "POST" and "/webhooks" in c[1]]
    assert wh_posts and "whatsapp.message.sent" in wh_posts[-1]["whatsapp_webhook"]["events"]

    # 5. Asignar número ajeno a neg_wa_2 -> 409
    b_num = json.dumps({"phone_number_id": "PN_100", "numero_visible": "+591 700-12345"}).encode()
    r_conf = client.post(
        "/arm/plataforma/whatsapp/numero",
        content=b_num,
        headers=_headers_arm("POST", "/arm/plataforma/whatsapp/numero", b_num, "neg_wa_2", secret),
    )
    assert r_conf.status_code == 409

    # 6. Desconectar libera external_id
    r_des = client.post(
        "/arm/plataforma/whatsapp/desconectar",
        content=b"{}",
        headers=_headers_arm(
            "POST", "/arm/plataforma/whatsapp/desconectar", b"{}", "neg_wa_1", secret
        ),
    )
    assert r_des.status_code == 200
    assert "PN_100" not in registro().canales

    await app.state.kapso_plataforma_client.aclose()
    from nova.channel.negocios import Registro, fijar_registro

    async with get_db_connection(cfg, register_pgvector=False) as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "DELETE FROM canales_negocio WHERE tenant_id IN ('neg_wa_1', 'neg_wa_2')"
            )
        await conn.commit()
    fijar_registro(Registro())
