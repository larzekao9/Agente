"""Políticas del negocio en el cerebro con herramientas (Casa Electro Andina, negocio de prueba)."""

import unicodedata
from typing import Any

from nova.arm.client import ArmUnavailableError
from nova.arm.schemas import Hallazgo
from tests.test_agente_herramientas import Arm, Claude, herramienta, texto, turno

# Las políticas que se cargaron en el ARM del negocio casa-electro-andina-4215.
POLITICAS = {
    "Cambios y devoluciones": (
        "Aceptamos cambios y devoluciones hasta 7 días después de recibir el producto, sin uso "
        "y en su caja original. La devolución del dinero la aprueba una persona del equipo."
    ),
    "Producto con falla de fábrica": (
        "Si un producto llega con falla de fábrica dentro de los primeros 7 días, lo cambiamos "
        "por uno igual. Pasado ese plazo pasa al servicio técnico por garantía."
    ),
    "Ventas a crédito y pago en cuotas": (
        "Por ahora no ofrecemos venta a crédito ni pago en cuotas: todas las compras son al "
        "contado. Una persona del equipo puede evaluar un caso, sin garantía de aprobación."
    ),
    "Instalación y servicio técnico": (
        "La instalación no está incluida en el precio. Coordinamos un técnico con costo aparte, "
        "que se informa antes de agendar."
    ),
    "Entrega, delivery y recojo": (
        "Puede recoger su pedido en la tienda sin costo. El delivery se cotiza según la zona "
        "después de validar el pago."
    ),
}
PALABRAS = {
    "cambi": "Cambios y devoluciones",
    "devol": "Cambios y devoluciones",
    "delivery": "Entrega, delivery y recojo",
    "envio": "Entrega, delivery y recojo",
    "credito": "Ventas a crédito y pago en cuotas",
    "cuotas": "Ventas a crédito y pago en cuotas",
    "instal": "Instalación y servicio técnico",
}


class ArmPoliticas(Arm):
    """El ARM falso con las políticas del negocio; busca por palabra, como el ARM."""

    def __init__(self, *, caido: bool = False) -> None:
        super().__init__()
        self.caido = caido
        self.consultas: list[str] = []

    async def search_policies(self, *, tenant_id: str, query: str, k: int = 3) -> list[Hallazgo]:
        self.consultas.append(query)
        if self.caido:
            raise ArmUnavailableError("ARM caído")
        plano = "".join(
            c for c in unicodedata.normalize("NFKD", query.lower()) if not unicodedata.combining(c)
        )
        titulos = list(dict.fromkeys(t for p, t in PALABRAS.items() if p in plano))
        return [
            Hallazgo(id=i, fuenteId=i, titulo=t, texto=POLITICAS[t], puntaje=1.0)
            for i, t in enumerate(titulos[:k], start=1)
        ]


async def _pregunta(claude: Claude, arm: Arm, mensaje: str) -> dict[str, Any]:
    return await turno(claude, arm, mensaje)


async def test_responde_el_plazo_de_cambio_con_lo_que_dice_la_politica() -> None:
    arm = ArmPoliticas()
    claude = Claude(
        herramienta("politicas", consulta="cambios y devoluciones"),
        texto("Tiene 7 días desde que recibe el producto, sin uso y en su caja. ¿Algo más?"),
    )
    out = await _pregunta(claude, arm, "cuántos días tengo para cambiar algo?")
    assert arm.consultas == ["cambios y devoluciones"]
    assert "7 días" in claude.resultados_de_herramientas()
    assert "7 días" in out["reply_text"]


async def test_no_se_vende_a_credito_y_no_se_promete_aprobacion() -> None:
    arm = ArmPoliticas()
    claude = Claude(
        herramienta("politicas", consulta="venta a crédito"),
        texto(
            "Por ahora todas las compras son al contado. ¿Quiere que una persona evalúe su caso?"
        ),
    )
    out = await _pregunta(claude, arm, "dan a crédito?")
    assert "al contado" in claude.resultados_de_herramientas()
    assert "al contado" in out["reply_text"]
    assert "aprobado" not in out["reply_text"].lower()


async def test_la_instalacion_tiene_costo_aparte() -> None:
    arm = ArmPoliticas()
    claude = Claude(
        herramienta("politicas", consulta="instalación"),
        texto("La instalación no está incluida: se coordina un técnico con costo aparte."),
    )
    out = await _pregunta(claude, arm, "me instalan el aire acondicionado?")
    assert "costo aparte" in claude.resultados_de_herramientas()
    assert "costo aparte" in out["reply_text"]


async def test_si_no_hay_politica_se_dice_y_se_ofrece_una_persona() -> None:
    arm = ArmPoliticas()
    claude = Claude(
        herramienta("politicas", consulta="aceptan criptomonedas"),
        texto("Eso no lo tengo confirmado. ¿Prefiere que le pase con una persona del equipo?"),
    )
    out = await _pregunta(claude, arm, "aceptan criptomonedas?")
    assert "No hay una política sobre eso" in claude.resultados_de_herramientas()
    assert "persona" in out["reply_text"]


async def test_si_el_arm_no_responde_no_se_inventa_la_politica() -> None:
    arm = ArmPoliticas(caido=True)
    claude = Claude(
        herramienta("politicas", consulta="devoluciones"),
        texto("Ahora no puedo consultar eso. ¿Le pase con una persona del equipo?"),
    )
    out = await _pregunta(claude, arm, "puedo devolver una licuadora?")
    assert "no responde" in claude.resultados_de_herramientas()
    assert "7 días" not in out["reply_text"]


async def test_un_plazo_inventado_sin_consultar_la_politica_no_llega_al_cliente() -> None:
    """Claude responde de memoria «30 días» sin llamar a `politicas`: debe corregirse."""
    arm = ArmPoliticas()
    claude = Claude(
        texto("Tiene 30 días para cambiar el producto. ¿Algo más?"),
        herramienta("politicas", consulta="cambios"),
        texto("Tiene 7 días desde que lo recibe, sin uso y en su caja. ¿Algo más?"),
    )
    out = await _pregunta(claude, arm, "cuántos días tengo para cambiar?")
    assert "30 días" not in out["reply_text"]


async def test_un_plazo_que_si_salio_de_la_politica_pasa_sin_reintento() -> None:
    arm = ArmPoliticas()
    claude = Claude(
        herramienta("politicas", consulta="cambios"),
        texto("Tiene 7 días desde que lo recibe. ¿Algo más?"),
    )
    out = await _pregunta(claude, arm, "cuántos días tengo para cambiar?")
    assert claude.vueltas == 2
    assert "7 días" in out["reply_text"]


async def test_un_plazo_que_dijo_el_cliente_se_puede_repetir() -> None:
    claude = Claude(texto("Entiendo, lo compró hace 10 días. ¿Qué le pasó al equipo?"))
    out = await _pregunta(claude, ArmPoliticas(), "lo compré hace 10 días y no enciende")
    assert claude.vueltas == 1
    assert "10 días" in out["reply_text"]


async def test_un_plazo_escrito_en_letras_tambien_se_controla() -> None:
    arm = ArmPoliticas()
    claude = Claude(
        texto("Tiene un mes para cambiarlo. ¿Algo más?"),
        herramienta("politicas", consulta="cambios"),
        texto("Tiene 7 días desde que lo recibe. ¿Algo más?"),
    )
    out = await _pregunta(claude, arm, "puedo cambiarlo?")
    assert "un mes" not in out["reply_text"]
