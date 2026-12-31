"""Pruebas de idempotencia de compras y escrituras contra el ARM (Punto 1)."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest

from nova.agente import turno_con_herramientas
from nova.agente.cerebro import _AVISO_PEDIDO_INCIERTO
from nova.agente.comprobante import tool_registrar_comprobante
from nova.agente.herramientas import Turno, ejecutar
from nova.arm.client import ArmApiError, ArmUnavailableError, derive_idempotency_key
from nova.arm.schemas import (
    Concepto,
    Item2,
    Pedido,
    Producto,
    SalidaCotizarCarrito,
    SalidaCrearPedido,
    SalidaInformacionNegocio,
    SalidaModificarPedido,
    SalidaPedirPersona,
    SalidaRegistrarComprobante,
    Validaciones,
)
from nova.config import Settings
from nova.orchestration.turn_service import _message_id

PRODUCTOS = [
    Producto(
        id="PL-001",
        nombre='Llave de paso 1/2"',
        categoria="plomería",
        marca="",
        descripcion="Bronce",
        precio_bs=38.0,
        stock=10,
        precio_mayoreo_desde_unidades=0,
        atributos={},
    ),
    Producto(
        id="PL-005",
        nombre="Cinta teflón",
        categoria="plomería",
        marca="",
        descripcion="PTFE",
        precio_bs=5.0,
        stock=100,
        precio_mayoreo_desde_unidades=0,
        atributos={},
    ),
]


class ArmIdempotente:
    """ARM falso fiel a la sección 1.2: guarda por Idempotency-Key y detecta conflictos."""

    def __init__(self) -> None:
        self.catalogo: list[Producto] = list(PRODUCTOS)
        self.pedidos: list[Pedido] = []
        self.claves: dict[str, tuple[str, Any]] = {}
        self.perdidas_create_order: int = 0
        self.stock_insuficiente: bool = False
        self.llamadas_create_order: list[dict[str, Any]] = []
        self.llamadas_modify_order: list[dict[str, Any]] = []
        self.llamadas_request_human: list[dict[str, Any]] = []
        self.forzar_conflicto_human: bool = False
        self.forzar_conflicto_comprobante: bool = False
        self._seq_pedido: int = 0
        self.cantidades_pedido: dict[str, dict[str, int]] = {}

    def _huella(self, datos: dict[str, Any]) -> str:
        return json.dumps(datos, sort_keys=True, ensure_ascii=False, default=str)

    def _resolver_clave(
        self, kapso_message_id: str, step: str, payload: dict[str, Any]
    ) -> tuple[str, Any | None]:
        clave = derive_idempotency_key(kapso_message_id, step)
        huella = self._huella(payload)
        if clave in self.claves:
            huella_guardada, resultado = self.claves[clave]
            if huella_guardada != huella:
                raise ArmApiError(
                    status_code=422,
                    codigo="idempotency_conflicto_parametros",
                    message="La clave de idempotencia ya se usó con otros parámetros.",
                )
            if isinstance(resultado, Exception):
                raise resultado
            return clave, resultado
        return clave, None

    async def search_catalog(self, *, tenant_id: str, query: str | None = None) -> list[Producto]:
        return list(self.catalogo)

    async def get_customer_order(self, **kw: Any) -> list[Pedido]:
        return list(self.pedidos)

    async def get_business_info(self, *, tenant_id: str) -> SalidaInformacionNegocio:
        return SalidaInformacionNegocio.model_validate(
            {
                "nombre": "Ferretería Prueba",
                "rubro": "ferretería",
                "delivery": True,
                "direccion": "Av. Central 100",
                "ubicacionLink": "",
                "horarioTexto": "Lun-Sáb 8-18",
                "recojoDireccion": "",
                "recojoHorario": "",
                "metodosPago": [],
                "qr": None,
            }
        )

    async def quote_cart(self, *, tenant_id: str, items: Any, delivery_type: str) -> Any:
        precios = {p.id: p.precio_bs for p in self.catalogo}
        total = sum(precios[i] * q for i, q in items)
        return SalidaCotizarCarrito.model_validate(
            {
                "ok": True,
                "subtotal_bs": total,
                "envio_bs": 0,
                "total_bs": total,
                "zona": None,
                "moneda": "BOB",
                "envioPorCotizar": delivery_type == "delivery",
            }
        )

    async def create_order(
        self,
        *,
        tenant_id: str,
        resource_id: str,
        items: list[tuple[str, int]],
        delivery_type: str,
        kapso_message_id: str,
        step: str = "crear_pedido",
        direccion: str | None = None,
        reemplazar: list[str] | None = None,
        nombre_cliente: str | None = None,
    ) -> SalidaCrearPedido:
        self.llamadas_create_order.append(
            {
                "kapso_message_id": kapso_message_id,
                "step": step,
                "items": list(items),
                "delivery_type": delivery_type,
            }
        )
        payload = {
            "op": "create_order",
            "tenant_id": tenant_id,
            "resource_id": resource_id,
            "items": list(items),
            "delivery_type": delivery_type,
            "direccion": direccion,
            "reemplazar": reemplazar,
            "nombre_cliente": nombre_cliente,
        }
        clave, previo = self._resolver_clave(kapso_message_id, step, payload)
        if previo is not None:
            if self.perdidas_create_order > 0:
                self.perdidas_create_order -= 1
                raise ArmUnavailableError("timeout al devolver respuesta")
            return previo

        if self.stock_insuficiente:
            err = ArmApiError(
                status_code=422,
                codigo="stock_insuficiente",
                message="Stock insuficiente para PL-001",
            )
            # Como el ARM real: el rechazo de negocio queda guardado en esa clave.
            self.claves[clave] = (self._huella(payload), err)
            raise err

        self._seq_pedido += 1
        codigo = f"PED-{self._seq_pedido:03d}"
        precios = {p.id: p.precio_bs for p in self.catalogo}
        nombres = {p.id: p.nombre for p in self.catalogo}
        total = sum(precios[i] * q for i, q in items)
        salida = SalidaCrearPedido(
            codigo=codigo,
            tenantId=tenant_id,
            estado="pendiente",
            tipoEntrega=delivery_type,  # type: ignore[arg-type]
            zona=None,
            items=[
                Item2(
                    productoId=i,
                    nombre=nombres[i],
                    cantidad=q,
                    precio_unitario_bs=precios[i],
                    subtotal_bs=precios[i] * q,
                )
                for i, q in items
            ],
            subtotal_bs=total,
            envio_bs=0,
            total_bs=total,
            envioPorCotizar=delivery_type == "delivery",
            creado="hoy",
        )
        self.claves[clave] = (self._huella(payload), salida)
        self.cantidades_pedido[codigo] = {i: q for i, q in items}
        self.pedidos.append(
            Pedido.model_validate(
                {
                    "codigo": codigo,
                    "estado": "creado",
                    "pedidoEstado": "creado",
                    "pagoEstado": "pendiente",
                    "tipoEntrega": delivery_type,
                    "zona": None,
                    "entrega": "por_preparar",
                    "subtotal_bs": total,
                    "total_bs": total,
                    "situacion": "Pendiente de pago",
                    "items": [
                        {
                            "productoId": i,
                            "nombre": nombres[i],
                            "cantidad": q,
                            "precio_unitario_bs": precios[i],
                            "subtotal_bs": precios[i] * q,
                        }
                        for i, q in items
                    ],
                }
            )
        )
        if self.perdidas_create_order > 0:
            self.perdidas_create_order -= 1
            raise ArmUnavailableError("se creó pero se perdió la respuesta")
        return salida

    async def modify_order(
        self,
        *,
        tenant_id: str,
        resource_id: str,
        order_code: str,
        kapso_message_id: str,
        step: str = "modificar_pedido",
        add: list[tuple[str, int]] | None = None,
        remove: list[str] | None = None,
        set_quantities: list[tuple[str, int]] | None = None,
        delivery_type: str | None = None,
        direccion: str | None = None,
    ) -> SalidaModificarPedido:
        self.llamadas_modify_order.append(
            {"kapso_message_id": kapso_message_id, "step": step, "add": add}
        )
        payload = {
            "op": "modify_order",
            "order_code": order_code,
            "add": add,
            "remove": remove,
            "set_quantities": set_quantities,
            "delivery_type": delivery_type,
            "direccion": direccion,
        }
        clave, previo = self._resolver_clave(kapso_message_id, step, payload)
        if previo is not None:
            return previo

        cant = self.cantidades_pedido.setdefault(order_code, {"PL-001": 1})
        cambios = []
        for pid, qty in add or []:
            antes = cant.get(pid, 0)
            cant[pid] = antes + qty
            cambios.append({"productoId": pid, "nombre": pid, "antes": antes, "despues": cant[pid]})
        precios = {p.id: p.precio_bs for p in self.catalogo}
        nombres = {p.id: p.nombre for p in self.catalogo}
        total = sum(precios.get(i, 10.0) * q for i, q in cant.items())
        salida = SalidaModificarPedido.model_validate(
            {
                "ok": True,
                "pedido": {
                    "codigo": order_code,
                    "tenantId": tenant_id,
                    "estado": "creado",
                    "tipoEntrega": delivery_type or "recojo",
                    "zona": None,
                    "subtotal_bs": total,
                    "envio_bs": 0,
                    "total_bs": total,
                    "envioPorCotizar": False,
                    "creado": "hoy",
                    "items": [
                        {
                            "productoId": i,
                            "nombre": nombres.get(i, i),
                            "cantidad": q,
                            "precio_unitario_bs": precios.get(i, 10.0),
                            "subtotal_bs": precios.get(i, 10.0) * q,
                        }
                        for i, q in cant.items()
                    ],
                },
                "cambios": cambios,
                "entrega": None,
            }
        )
        self.claves[clave] = (self._huella(payload), salida)
        return salida

    async def request_human(
        self,
        *,
        tenant_id: str,
        resource_id: str,
        resumen: str,
        kapso_message_id: str,
        detalle: str | None = None,
        pedido_codigo: str | None = None,
        step: str = "pedir_persona",
    ) -> SalidaPedirPersona:
        self.llamadas_request_human.append(
            {"kapso_message_id": kapso_message_id, "step": step, "resumen": resumen}
        )
        if self.forzar_conflicto_human:
            raise ArmApiError(
                status_code=422,
                codigo="idempotency_conflicto_parametros",
                message="Conflicto de parámetros en pedir_persona",
            )
        return SalidaPedirPersona.model_validate({"ok": True})

    async def register_receipt(
        self,
        *,
        tenant_id: str,
        resource_id: str,
        image_bytes: bytes,
        kapso_message_id: str,
        datos_leidos: Any = None,
        step: str = "registrar_comprobante",
    ) -> SalidaRegistrarComprobante:
        if self.forzar_conflicto_comprobante:
            raise ArmApiError(
                status_code=422,
                codigo="idempotency_conflicto_parametros",
                message="Conflicto de parámetros en comprobante",
            )
        return SalidaRegistrarComprobante(
            ok=True,
            comprobanteId=1,
            pedidoCodigo="PED-001",
            estado="por_validar",
            concepto=Concepto.pedido,
            totalBs=38.0,
            montoLeidoBs=38.0,
            validaciones=Validaciones(
                legible=True,
                monto_ok=True,
                destinatario_ok=True,
                operacion_nueva=True,
                fecha_ok=True,
            ),
        )


class GuionModelo:
    """Modelo falso con pasos predefinidos de tool_use y respuesta final."""

    def __init__(self, respuestas: list[Any]) -> None:
        self._respuestas = list(respuestas)
        self.llamadas = 0

    async def tool_turn(self, **kw: Any) -> Any:
        self.llamadas += 1
        if not self._respuestas:
            return SimpleNamespace(
                stop_reason="end_turn",
                content=[SimpleNamespace(type="text", text="Listo.")],
            )
        return self._respuestas.pop(0)


def _uso(nombre: str, entrada: dict[str, Any], tid: str = "tu1") -> Any:
    return SimpleNamespace(
        stop_reason="tool_use",
        content=[SimpleNamespace(type="tool_use", id=tid, name=nombre, input=entrada)],
    )


def _texto(txt: str) -> Any:
    return SimpleNamespace(
        stop_reason="end_turn",
        content=[SimpleNamespace(type="text", text=txt)],
    )


def _turno(arm: ArmIdempotente, *, carrito: dict[str, Any] | None = None, msg: str = "m1") -> Turno:
    return Turno(
        arm=arm,  # type: ignore[arg-type]
        tenant_id="default",
        resource_id="wa:+59170000001",
        message_id=msg,
        texto_cliente="sí, confirmo",
        carrito=carrito,
        pendiente=None,
        resumen_previo=bool(carrito and carrito.get("resumen_mostrado")),
        charla_cliente="Quiero 1 llave de paso, recojo en tienda, a nombre de Ana\nsí, confirmo",
    )


async def _armar_carrito(arm: ArmIdempotente, *, msg: str = "m-armar") -> dict[str, Any]:
    t = _turno(arm, carrito=None, msg=msg)
    t.texto_cliente = "Quiero 1 llave de paso, recojo en tienda, a nombre de Ana"
    await ejecutar(
        t,
        "armar_pedido",
        {
            "items": [{"producto_id": "PL-001", "cantidad": 1}],
            "entrega": "recojo",
            "nombre": "Ana",
        },
    )
    assert t.carrito is not None
    t.carrito["resumen_mostrado"] = True
    return t.carrito


@pytest.mark.asyncio
async def test_1_crea_pierde_respuesta_reintento_inmediato_contesta_un_pedido() -> None:
    arm = ArmIdempotente()
    carrito = await _armar_carrito(arm)
    arm.perdidas_create_order = 1

    t = _turno(arm, carrito=carrito, msg="m-conf-1")
    res = json.loads(await ejecutar(t, "confirmar_pedido", {}))

    assert res.get("codigo") == "PED-001"
    assert len(arm.pedidos) == 1
    assert t.pedido_creado == "PED-001"
    assert t.carrito is None


@pytest.mark.asyncio
async def test_2_pierde_dos_respuestas_carrito_incierto_y_siguiente_turno_resuelve() -> None:
    arm = ArmIdempotente()
    carrito = await _armar_carrito(arm)
    arm.perdidas_create_order = 2

    t = _turno(arm, carrito=carrito, msg="m-conf-2")
    res = json.loads(await ejecutar(t, "confirmar_pedido", {}))

    assert "error" in res
    assert t.carrito is not None
    assert t.carrito.get("incierto") is True
    assert len(arm.pedidos) == 1

    # Siguiente turno: el código resuelve automáticamente sin llamar a Claude.
    modelo = GuionModelo([])
    out = await turno_con_herramientas(
        settings=Settings(),
        gateway=modelo,
        arm=arm,  # type: ignore[arg-type]
        tenant_id="default",
        resource_id="wa:+59170000001",
        message_id="m-siguiente",
        user_input="¿cómo quedó mi pedido?",
        transcript=[{"role": "user", "content": "sí"}],
        related_past=[],
        customer_context="",
        topic_state={"pending_cart": t.carrito},
    )

    assert len(arm.pedidos) == 1
    assert modelo.llamadas == 0
    assert "PED-001" in out["reply_text"]
    assert out["pending_cart"] is None
    assert out["commerce_action"] == "order_created"


@pytest.mark.asyncio
async def test_3_reproceso_mismo_mensaje_con_otra_herramienta_antes_de_confirmar() -> None:
    arm = ArmIdempotente()
    carrito_inicial = await _armar_carrito(arm)

    # Primer intento: confirma directo.
    t1 = _turno(arm, carrito=dict(carrito_inicial), msg="m-rep")
    res1 = json.loads(await ejecutar(t1, "confirmar_pedido", {}))
    assert res1["codigo"] == "PED-001"

    # Reproceso del mismo mensaje, pero el modelo llama primero a otra herramienta.
    t2 = _turno(arm, carrito=dict(carrito_inicial), msg="m-rep")
    await ejecutar(t2, "mis_pedidos", {})
    res2 = json.loads(await ejecutar(t2, "confirmar_pedido", {}))
    assert res2["codigo"] == "PED-001"
    assert len(arm.pedidos) == 1


@pytest.mark.asyncio
async def test_4_reproceso_cuando_llego_mensaje_nuevo_al_lote() -> None:
    lote1 = [
        {"id": 10, "external_message_id": "wamid.primero"},
    ]
    lote2 = [
        {"id": 10, "external_message_id": "wamid.primero"},
        {"id": 11, "external_message_id": "wamid.segundo"},
    ]
    assert _message_id(lote1, 1) == "wamid.primero"
    assert _message_id(lote2, 1) == "wamid.primero"

    arm = ArmIdempotente()
    carrito_inicial = await _armar_carrito(arm)

    t1 = _turno(arm, carrito=dict(carrito_inicial), msg="wamid.primero")
    await ejecutar(t1, "confirmar_pedido", {})

    # Incluso con otro message_id en el turno, la clave depende de compra_id.
    t2 = _turno(arm, carrito=dict(carrito_inicial), msg="wamid.segundo")
    await ejecutar(t2, "confirmar_pedido", {})

    assert len(arm.pedidos) == 1


@pytest.mark.asyncio
async def test_5_rechazo_por_stock_genera_nuevo_compra_id_y_al_reponer_crea() -> None:
    arm = ArmIdempotente()
    carrito = await _armar_carrito(arm)
    compra_id_original = carrito.get("compra_id")
    assert compra_id_original

    arm.stock_insuficiente = True
    t1 = _turno(arm, carrito=carrito, msg="m-stock-1")
    res1 = json.loads(await ejecutar(t1, "confirmar_pedido", {}))
    assert "error" in res1
    assert len(arm.pedidos) == 0
    assert t1.carrito is not None
    assert t1.carrito.get("compra_id") != compra_id_original

    # Se repone stock y el cliente vuelve a confirmar.
    arm.stock_insuficiente = False
    t2 = _turno(arm, carrito=t1.carrito, msg="m-stock-2")
    res2 = json.loads(await ejecutar(t2, "confirmar_pedido", {}))
    assert res2.get("codigo") == "PED-001"
    assert len(arm.pedidos) == 1


@pytest.mark.asyncio
async def test_6_dos_compras_legitimas_iguales_crean_dos_pedidos() -> None:
    arm = ArmIdempotente()

    carrito1 = await _armar_carrito(arm, msg="m-a1")
    t1 = _turno(arm, carrito=carrito1, msg="m-c1")
    res1 = json.loads(await ejecutar(t1, "confirmar_pedido", {}))

    carrito2 = await _armar_carrito(arm, msg="m-a2")
    t2 = _turno(arm, carrito=carrito2, msg="m-c2")
    res2 = json.loads(await ejecutar(t2, "confirmar_pedido", {}))

    assert res1["codigo"] == "PED-001"
    assert res2["codigo"] == "PED-002"
    assert len(arm.pedidos) == 2


@pytest.mark.asyncio
async def test_7_con_incierto_armar_y_descartar_no_cambian_el_carrito() -> None:
    arm = ArmIdempotente()
    carrito = await _armar_carrito(arm)
    carrito["incierto"] = True
    compra_id = carrito.get("compra_id")

    t = _turno(arm, carrito=carrito, msg="m-bloq")
    res_armar = json.loads(
        await ejecutar(
            t,
            "armar_pedido",
            {
                "items": [{"producto_id": "PL-005", "cantidad": 2}],
                "entrega": "recojo",
                "nombre": "Ana",
            },
        )
    )
    assert "error" in res_armar
    assert t.carrito is carrito
    assert t.carrito.get("compra_id") == compra_id
    assert t.carrito.get("incierto") is True

    res_descartar = json.loads(await ejecutar(t, "descartar_carrito", {}))
    assert "error" in res_descartar
    assert t.carrito is carrito
    assert t.carrito_descartado is False


@pytest.mark.asyncio
async def test_8_modificar_pedido_agregar_repetido_en_reproceso_suma_una_vez() -> None:
    arm = ArmIdempotente()
    arm.cantidades_pedido["PED-001"] = {"PL-001": 1}

    # Primer intento: modifica directo.
    t1 = _turno(arm, carrito=None, msg="m-mod")
    res1 = json.loads(
        await ejecutar(
            t1,
            "modificar_pedido",
            {"codigo": "PED-001", "agregar": [{"producto_id": "PL-005", "cantidad": 2}]},
        )
    )
    assert res1["ok"] is True

    # Reproceso con otra herramienta antes: debe usar la misma clave y no sumar dos veces.
    t2 = _turno(arm, carrito=None, msg="m-mod")
    await ejecutar(t2, "mis_pedidos", {})
    res2 = json.loads(
        await ejecutar(
            t2,
            "modificar_pedido",
            {"codigo": "PED-001", "agregar": [{"producto_id": "PL-005", "cantidad": 2}]},
        )
    )
    assert res2["ok"] is True
    assert arm.cantidades_pedido["PED-001"]["PL-005"] == 2


@pytest.mark.asyncio
async def test_9_carrito_antiguo_sin_compra_id_funciona() -> None:
    arm = ArmIdempotente()
    carrito_viejo = {
        "lineas": [{"id": "PL-001", "nombre": 'Llave de paso 1/2"', "cantidad": 1, "precio": 38.0}],
        "entrega": "recojo",
        "total_bs": 38.0,
        "descuento_bs": 0.0,
        "nombre": "Ana",
        "resumen_mostrado": True,
    }
    t = _turno(arm, carrito=carrito_viejo, msg="m-viejo")
    res = json.loads(await ejecutar(t, "confirmar_pedido", {}))

    assert res.get("codigo") == "PED-001"
    assert len(arm.pedidos) == 1
    assert arm.llamadas_create_order[0]["kapso_message_id"] == "m-viejo"
    assert arm.llamadas_create_order[0]["step"] == "crear_pedido"


@pytest.mark.asyncio
async def test_10_conflicto_parametros_en_request_human_y_register_receipt() -> None:
    arm = ArmIdempotente()
    arm.forzar_conflicto_human = True

    t = _turno(arm, carrito=None, msg="m-conflicto")
    res_human = json.loads(await ejecutar(t, "pasar_a_persona", {"resumen": "Quiere ayuda"}))
    assert res_human.get("ok") is True
    assert t.pasar_a_persona is True

    # register_receipt con conflicto y un pedido por_validar -> responde que ya se recibió.
    arm.forzar_conflicto_comprobante = True
    arm.pedidos.append(
        Pedido.model_validate(
            {
                "codigo": "PED-001",
                "estado": "creado",
                "pedidoEstado": "creado",
                "pagoEstado": "por_validar",
                "tipoEntrega": "recojo",
                "zona": None,
                "entrega": "por_preparar",
                "subtotal_bs": 38.0,
                "total_bs": 38.0,
                "situacion": "Comprobante por validar",
                "items": [
                    {
                        "productoId": "PL-001",
                        "nombre": 'Llave de paso 1/2"',
                        "cantidad": 1,
                        "precio_unitario_bs": 38.0,
                        "subtotal_bs": 38.0,
                    }
                ],
            }
        )
    )
    res_comp_ok = await tool_registrar_comprobante(
        arm,  # type: ignore[arg-type]
        tenant_id="default",
        resource_id="wa:+59170000001",
        image_bytes=b"fake-image-bytes",
        kapso_message_id="m-comp-1",
    )
    assert res_comp_ok.ok is True
    assert "confirmado" not in res_comp_ok.reply_text.lower()
    assert "recib" in res_comp_ok.reply_text.lower()

    # Sin pedido por_validar -> pasa a una persona.
    arm.pedidos.clear()
    res_comp_persona = await tool_registrar_comprobante(
        arm,  # type: ignore[arg-type]
        tenant_id="default",
        resource_id="wa:+59170000001",
        image_bytes=b"fake-image-bytes",
        kapso_message_id="m-comp-2",
    )
    assert res_comp_persona.ok is False
    assert res_comp_persona.data.get("requiere_persona") is True


@pytest.mark.asyncio
async def test_11_solo_lectura_carrito_incierto_no_escribe_en_arm() -> None:
    arm = ArmIdempotente()
    carrito_incierto = {
        "compra_id": "abc123",
        "incierto": True,
        "lineas": [{"id": "PL-001", "nombre": 'Llave de paso 1/2"', "cantidad": 1, "precio": 38.0}],
        "entrega": "recojo",
        "total_bs": 38.0,
        "descuento_bs": 0.0,
        "nombre": "Ana",
        "resumen_mostrado": True,
    }
    modelo = GuionModelo([])
    out = await turno_con_herramientas(
        settings=Settings(),
        gateway=modelo,
        arm=arm,  # type: ignore[arg-type]
        tenant_id="default",
        resource_id="wa:+59170000001",
        message_id="m-ro",
        user_input="hola",
        transcript=[],
        related_past=[],
        customer_context="",
        topic_state={"pending_cart": carrito_incierto},
        solo_lectura=True,
    )

    assert len(arm.llamadas_create_order) == 0
    assert out["handoff_requested"] is True
    assert out["pending_cart"] is not None
    assert out["pending_cart"].get("incierto") is True


async def _turno_completo(
    arm: ArmIdempotente,
    modelo: GuionModelo,
    dicho: str,
    carrito: dict[str, Any],
    *,
    msg: str,
    transcript: list[dict[str, str]] | None = None,
    solo_lectura: bool = False,
) -> dict[str, Any]:
    return await turno_con_herramientas(
        settings=Settings(),
        gateway=modelo,
        arm=arm,  # type: ignore[arg-type]
        tenant_id="default",
        resource_id="wa:+59170000001",
        message_id=msg,
        user_input=dicho,
        transcript=transcript or [{"role": "user", "content": "sí"}],
        related_past=[],
        customer_context="",
        topic_state={"pending_cart": carrito},
        solo_lectura=solo_lectura,
    )


@pytest.mark.parametrize("solo_lectura", [False, True])
@pytest.mark.parametrize(
    "dicho",
    ["mejor no, ya no lo quiero", "cancele todo", "anúlelo por favor", "cambié de idea"],
)
async def test_12_si_se_arrepiente_no_se_crea_y_pasa_a_persona(
    dicho: str, solo_lectura: bool
) -> None:
    arm = ArmIdempotente()
    carrito = await _armar_carrito(arm)
    carrito["incierto"] = True
    modelo = GuionModelo([])

    out = await _turno_completo(
        arm, modelo, dicho, carrito, msg="m-arrep", solo_lectura=solo_lectura
    )

    assert arm.llamadas_create_order == []
    assert modelo.llamadas == 0
    assert out["handoff_requested"] is True
    assert len(arm.llamadas_request_human) == 1
    assert out["pending_cart"] is None
    assert "quedó registrado" not in out["reply_text"]


async def test_13_lo_que_dijo_mientras_el_agente_callaba_tambien_cuenta() -> None:
    arm = ArmIdempotente()
    carrito = await _armar_carrito(arm)
    carrito["incierto"] = True
    charla = [
        {"role": "user", "content": "sí"},
        {"role": "assistant", "content": _AVISO_PEDIDO_INCIERTO["usted"]},
        {"role": "user", "content": "ya no lo quiero"},
        {"role": "assistant", "content": "Su pedido P-0001 va en camino."},
    ]

    out = await _turno_completo(
        arm, GuionModelo([]), "hola", carrito, msg="m-callado", transcript=charla
    )

    assert arm.llamadas_create_order == []
    assert out["handoff_requested"] is True


async def test_14_si_ya_lo_atendio_una_persona_el_codigo_no_crea_el_pedido() -> None:
    arm = ArmIdempotente()
    carrito = await _armar_carrito(arm)
    carrito["incierto"] = True
    charla = [
        {"role": "user", "content": "sí"},
        {"role": "assistant", "content": _AVISO_PEDIDO_INCIERTO["usted"]},
        {"role": "assistant", "content": "[Persona del equipo] Ya le hice el pedido a mano."},
    ]
    modelo = GuionModelo([_texto("Con gusto. ¿Qué más necesita?")])

    out = await _turno_completo(arm, modelo, "gracias", carrito, msg="m-hum", transcript=charla)

    assert arm.llamadas_create_order == []
    assert out["pending_cart"] is None
    assert modelo.llamadas >= 1


async def test_15_pedido_incierto_avisa_a_una_persona_en_el_mismo_turno() -> None:
    arm = ArmIdempotente()
    carrito = await _armar_carrito(arm)
    arm.perdidas_create_order = 2
    modelo = GuionModelo([_uso("confirmar_pedido", {}), _texto("Su pedido ya está listo.")])

    out = await _turno_completo(arm, modelo, "sí, confirmo", carrito, msg="m-inc")

    assert out["handoff_requested"] is True
    assert len(arm.llamadas_request_human) == 1
    assert out["reply_text"] == _AVISO_PEDIDO_INCIERTO["usted"]
    assert out["pending_cart"]["incierto"] is True
    assert len(arm.pedidos) == 1


class _ModeloQueCae(GuionModelo):
    async def tool_turn(self, **kw: Any) -> Any:
        if self.llamadas:
            raise RuntimeError("Claude no disponible")
        return await super().tool_turn(**kw)


async def test_16_incierto_y_cae_claude_no_dice_que_se_registro() -> None:
    arm = ArmIdempotente()
    carrito = await _armar_carrito(arm)
    arm.perdidas_create_order = 2

    out = await _turno_completo(
        arm, _ModeloQueCae([_uso("confirmar_pedido", {})]), "sí, confirmo", carrito, msg="m-cae"
    )

    assert out["reply_text"] == _AVISO_PEDIDO_INCIERTO["usted"]
    assert out["handoff_requested"] is True
    assert len(arm.llamadas_request_human) == 1


async def test_17_conflicto_al_crear_pasa_a_persona_sin_otra_clave() -> None:
    arm = ArmIdempotente()
    carrito = await _armar_carrito(arm)
    compra_id = carrito["compra_id"]
    arm.claves[derive_idempotency_key(f"compra:{compra_id}", "crear_pedido")] = ("otros", None)

    out = await _turno_completo(
        arm,
        GuionModelo([_uso("confirmar_pedido", {}), _texto("Listo.")]),
        "sí, confirmo",
        carrito,
        msg="m-conf",
    )

    assert arm.pedidos == []
    assert out["pending_cart"]["compra_id"] == compra_id
    assert len(arm.llamadas_request_human) == 1
    assert out["reply_text"] == _AVISO_PEDIDO_INCIERTO["usted"]
