"""Respuestas por código para cobro, ayuda con el QR y reclamos de pago (Fase 6).

Actúa solo cuando hay certeza (exactamente un pedido abierto, sin carrito a medias, sin
confirmación pendiente, sin envío por pagar y sin pedido explícito de persona). En cualquier caso
ambiguo devuelve "" para que decida el modelo.
"""

from __future__ import annotations

from typing import Any

from nova.agente import intenciones, vistas
from nova.agente.herramientas import Turno, ejecutar
from nova.execution.commerce_flow import normalize
from nova.execution.nlu_nlg import PERSON_RE


def _envio_espera_pago(t: Turno) -> bool:
    for ped in t.pedidos:
        delivery = getattr(ped, "delivery", None)
        if delivery is None:
            continue
        est = str(
            getattr(getattr(delivery, "estado", None), "value", getattr(delivery, "estado", ""))
            or ""
        )
        if est == "por_pagar":
            return True
    return False


def _puede_cobrar_directo(t: Turno, user_input: str) -> bool:
    """Condiciones comunes para los guiones de un pedido abierto."""
    if len(t.pedidos_abiertos) != 1:
        return False
    if t.carrito and t.carrito.get("lineas"):
        return False
    if t.pendiente:
        return False
    if PERSON_RE.search(normalize(user_input)):
        return False
    if _envio_espera_pago(t):
        return False
    return not intenciones.es_delicado(user_input)


def _texto_ayuda_qr(total: str, *, usted: bool) -> str:
    if usted:
        return (
            "La foto del QR no se abre tocándola, se sube en la app de su banco:\n\n"
            "1️⃣ Abra la app de su banco\n"
            "2️⃣ Entre a *pagar con QR*\n"
            "3️⃣ Toque *subir imagen* o *galería* y elija la foto del QR\n"
            f"4️⃣ Ponga *{total}* y confirme\n"
            "5️⃣ Mándeme la captura de *pago realizado*\n\n"
            "Si no tiene la app, puede reenviar el QR a un familiar para que lo pague con la suya."
        )
    return (
        "La foto del QR no se abre tocándola, se sube en la app de tu banco:\n\n"
        "1️⃣ Abre la app de tu banco\n"
        "2️⃣ Entra a *pagar con QR*\n"
        "3️⃣ Toca *subir imagen* o *galería* y elige la foto del QR\n"
        f"4️⃣ Pon *{total}* y confirma\n"
        "5️⃣ Mándame la captura de *pago realizado*\n\n"
        "Si no tienes la app, puedes reenviar el QR a un familiar para que lo pague con la suya."
    )


def _texto_falta_comprobante(codigo: str, total: str, *, usted: bool) -> str:
    if usted:
        return (
            f"Gracias por avisar. Para ubicar el pago de su pedido *{codigo}* solo me falta la "
            "*foto del comprobante*:\n\n"
            "1️⃣ Entre a la app de su banco, a *movimientos* o *historial*\n"
            f"2️⃣ Abra el pago de {total} y haga una captura\n"
            "3️⃣ Mándemela por aquí\n\n"
            "Con eso una persona del equipo lo revisa y le confirma por aquí."
        )
    return (
        f"Gracias por avisar. Para ubicar el pago de tu pedido *{codigo}* solo me falta la "
        "*foto del comprobante*:\n\n"
        "1️⃣ Entra a la app de tu banco, a *movimientos* o *historial*\n"
        f"2️⃣ Abre el pago de {total} y haz una captura\n"
        "3️⃣ Mándamela por aquí\n\n"
        "Con eso una persona del equipo lo revisa y te confirma por aquí."
    )


def _texto_en_revision(codigo: str, *, usted: bool) -> str:
    su, le, mande = ("su", "le", "mande") if usted else ("tu", "te", "mandes")
    return (
        f"El equipo ya tiene {su} comprobante del pedido *{codigo}*. "
        f"Apenas una persona lo valide, {le} avisamos por aquí. No hace falta que {mande} nada más."
    )


def _texto_espera_comprobante(*, usted: bool) -> str:
    if usted:
        return (
            "Perfecto. Cuando haya pagado, mándeme aquí la captura de *pago realizado* y una "
            "persona del equipo lo revisa."
        )
    return (
        "Perfecto. Cuando hayas pagado, mándame aquí la captura de *pago realizado* y una "
        "persona del equipo lo revisa."
    )


async def _info_negocio(t: Turno) -> Any | None:
    try:
        return await t.arm.get_business_info(tenant_id=t.tenant_id)
    except Exception:  # noqa: BLE001
        return None


async def atender_reclamo(t: Turno, user_input: str, *, usted: bool) -> str:
    """Si acusa de estafa pasa a persona; si tiene comprobante en revisión le dice en qué va."""
    if PERSON_RE.search(normalize(user_input)):
        return ""
    if intenciones.se_siente_estafado(user_input, nombres_catalogo=t.nombres_catalogo):
        await ejecutar(
            t,
            "pasar_a_persona",
            {"resumen": f"Reclamo/desconfianza del cliente: «{user_input.strip()[:300]}»"},
        )
        if not t.pasar_a_persona:
            return ""
        su, le = ("su", "le") if usted else ("tu", "te")
        estado = (
            f" {su.capitalize()} comprobante del pedido *{t.en_revision[-1]}* ya está en revisión."
            if t.en_revision
            else ""
        )
        return (
            f"Entiendo {su} preocupación.{estado} Ya avisé a una persona del equipo para que "
            f"{le} atienda directamente por aquí."
        )
    if t.en_revision and (
        intenciones.pregunta_por_su_pago(user_input) or intenciones.pregunta_cuando(user_input)
    ):
        return _texto_en_revision(t.en_revision[-1], usted=usted)
    return ""


async def pedir_el_comprobante(t: Turno, user_input: str, *, usted: bool) -> str:
    """Dice que ya pagó sin mandar foto: explica cómo sacar la captura en la app del banco."""
    if t.foto or not _puede_cobrar_directo(t, user_input):
        return ""
    if not intenciones.dice_que_ya_pago(user_input):
        return ""
    pedido = t.pedidos_abiertos[0]
    return _texto_falta_comprobante(
        str(pedido["codigo"]), vistas.bs(float(pedido["total_bs"])), usted=usted
    )


async def ayudar_a_pagar(
    t: Turno,
    user_input: str,
    transcript: list[dict[str, str]],
    *,
    usted: bool,
) -> str:
    """No logra pagar con el QR o devolvió el mismo QR: pasos; la segunda vez, persona."""
    if not _puede_cobrar_directo(t, user_input):
        return ""
    ultimo = next((m["content"] for m in reversed(transcript) if m.get("role") == "assistant"), "")
    necesita_ayuda = (
        t.tipo_foto == "qr"
        or intenciones.no_logra_pagar(user_input)
        or (intenciones.no_entiende(user_input) and intenciones.lleva_qr(ultimo))
    )
    if not necesita_ayuda:
        return ""
    info = await _info_negocio(t)
    if info is None or info.qr is None:
        if info is not None and info.metodosPago:
            t.vistas.append(vistas.formas_de_pago(info.metodosPago, con_qr=False))
            t.vista_fija = True
            return (
                "Aquí tiene los medios de pago disponibles:"
                if usted
                else "Aquí tienes los medios de pago disponibles:"
            )
        return ""
    if intenciones.ya_explico_como_pagar(transcript):
        await ejecutar(
            t,
            "pasar_a_persona",
            {"resumen": f"El cliente sigue con dificultad para pagar el QR: «{user_input[:200]}»"},
        )
        if not t.pasar_a_persona:
            return ""
        le = "le" if usted else "te"
        return (
            f"Ya avisé a una persona del equipo para que {le} ayude paso a paso con el pago "
            "por aquí."
        )
    pedido = t.pedidos_abiertos[0]
    return _texto_ayuda_qr(vistas.bs(float(pedido["total_bs"])), usted=usted)


async def cobrar(
    t: Turno,
    user_input: str,
    ultimo_mensaje: str,
    *,
    usted: bool,
) -> str:
    """Pide pagar o acepta recibir el QR: bloque con código, total y QR (o medios si no hay QR)."""
    if t.foto or not _puede_cobrar_directo(t, user_input):
        return ""
    quiere = intenciones.pide_pagar(user_input) or (
        intenciones.ofrecio_qr(ultimo_mensaje)
        and intenciones.acepta(user_input)
        and not intenciones.pide_algo_mas(user_input)
    )
    if not quiere:
        return ""
    pedido = t.pedidos_abiertos[0]
    codigo = str(pedido["codigo"])
    total = vistas.bs(float(pedido["total_bs"]))
    info = await _info_negocio(t)
    su = "su" if usted else "tu"
    if info is not None and info.qr is not None:
        t.imagen = {"image_base64": info.qr.base64, "mime_type": info.qr.mime}
        mande = "mándeme" if usted else "mándame"
        return (
            f"💳 Pedido *{codigo}* — Total: *{total}*\n\n"
            f"Puede pagar con el QR de esta imagen y luego {mande} aquí la foto del comprobante."
            if usted
            else f"💳 Pedido *{codigo}* — Total: *{total}*\n\n"
            f"Puedes pagar con el QR de esta imagen y luego {mande} aquí la foto del comprobante."
        )
    if info is not None and info.metodosPago:
        t.vistas.append(vistas.formas_de_pago(info.metodosPago, con_qr=False))
        t.vista_fija = True
        return f"Para {su} pedido *{codigo}* (*{total}*), estos son los medios de pago disponibles:"
    return ""


async def espera_comprobante(
    t: Turno,
    user_input: str,
    ultimo_mensaje: str,
    *,
    usted: bool,
) -> str:
    """«Listo», «ok» con un pago pendiente: pide la captura sin dar nada por pagado."""
    if t.foto or not _puede_cobrar_directo(t, user_input):
        return ""
    if not intenciones.solo_asiente(user_input, ultimo_mensaje):
        return ""
    return _texto_espera_comprobante(usted=usted)


async def intentar_cobro(
    t: Turno,
    user_input: str,
    transcript: list[dict[str, str]],
    *,
    trato: str,
) -> str:
    """Intenta resolver cobro o reclamo por código en secuencia (nunca más de un guion)."""
    usted = trato == "usted"
    ultimo = next((m["content"] for m in reversed(transcript) if m.get("role") == "assistant"), "")
    if respuesta := await atender_reclamo(t, user_input, usted=usted):
        return respuesta
    if respuesta := await pedir_el_comprobante(t, user_input, usted=usted):
        return respuesta
    if respuesta := await ayudar_a_pagar(t, user_input, transcript, usted=usted):
        return respuesta
    if respuesta := await cobrar(t, user_input, ultimo, usted=usted):
        return respuesta
    if respuesta := await espera_comprobante(t, user_input, ultimo, usted=usted):
        return respuesta
    return ""
