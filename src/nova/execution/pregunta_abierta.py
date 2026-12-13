"""Antes de interpretar un mensaje: ¿está contestando lo que acabamos de ofrecer?

La respuesta anterior ya dice qué se ofreció (menú numerado, «escribe más», elección pendiente).
"""

import re
from dataclasses import dataclass
from typing import Any

from nova.execution.choices import BULLET
from nova.execution.commerce_flow import normalize
from nova.execution.rescate import is_bare_assent

_OPTION_RE = re.compile(r"^\s*(\d)[.)]\s+(.+?)\s*$", re.M)
_NUMBER_RE = re.compile(r"^\W*(?:(?:la|el)\s+)?(?:opcion\s+)?(\d)\W*$")
_MORE_RE = re.compile(
    r"^\W*(?:(?:dame|quiero|muestrame|mostrame|ver|y)\s+)?(?:los\s+|las\s+)?"
    r"(?:siguientes?|mas|demas|el resto|resto|otros)(?:\s+\d+)?\W*$"
)
# «del 11 al 20», «los productos 11 al 20», «página 2».
_RANGE_RE = re.compile(
    r"^\W*(?:(?:dame|quiero|muestrame|mostrame|ver|y|ahora)\s+)?(?:los\s+|las\s+)?"
    r"(?:productos\s+)?(?:(?:del?\s+)?(\d{1,3})\s+al\s+(\d{1,3})|(?:la\s+)?pagina\s+(\d{1,2}))"
    r"(?:\s+por favor)?\W*$"
)
_PAGE_RE = re.compile(r"te muestro \d+ de (\d+): del \d+ al (\d+)")
_OFFERED_CATALOG_RE = re.compile(r"\bver\b.*\b(productos|catalogo)\b")


@dataclass(frozen=True)
class OpenAnswer:
    """Qué hacer: `producto`, `estado_pedido`, `persona`, `decir`, `mas` o `elegir_otra_vez`."""

    kind: str
    value: str = ""
    offset: int = 0


def _from_label(label: str) -> OpenAnswer:
    low = normalize(label)
    if "persona" in low:
        return OpenAnswer("persona")
    if "pedido" in low:
        return OpenAnswer("estado_pedido")
    if "productos disponibles" in low or "catalogo" in low:
        return OpenAnswer("producto", "catalogo")
    if "otra cosa" in low:
        return OpenAnswer("decir", "Claro. ¿Qué producto o dato necesitas?")
    if "continuar" in low:
        return OpenAnswer("decir", "Perfecto. ¿Qué quieres saber de eso?")
    return OpenAnswer("producto", label)


def resolve_open_question(
    text: str, last_reply: str, pending_cart: dict[str, Any] | None
) -> OpenAnswer | None:
    """`None` si el mensaje no contesta nada de lo ofrecido y hay que interpretarlo."""
    t = normalize(text)
    disamb = (pending_cart or {}).get("disambiguation")
    if disamb:
        # La elección de productos la resuelve ventas; un «ok» no elige.
        if is_bare_assent(text) and len(disamb.get("opciones") or []) > 1:
            return OpenAnswer("elegir_otra_vez")
        return None

    if page := _PAGE_RE.search(normalize(last_reply)):
        total, shown = int(page.group(1)), int(page.group(2))
        if asked := _RANGE_RE.match(t):
            start = int(asked.group(1)) if asked.group(1) else (int(asked.group(3)) - 1) * 10 + 1
            if 1 <= start <= total:
                return OpenAnswer("mas", offset=start - 1)
        if _MORE_RE.match(t) and shown < total:
            return OpenAnswer("mas", offset=shown)

    # Las líneas de catálogo no son un menú: un «sí» suelto no elige el primer producto.
    menu = "\n".join(line for line in last_reply.splitlines() if not _LISTED_RE.match(line))
    options = dict(_OPTION_RE.findall(menu))
    if options and (number := _NUMBER_RE.match(t)) and number.group(1) in options:
        return _from_label(options[number.group(1)])

    if is_bare_assent(text):
        if options:
            return _from_label(options["1"]) if "1" in options else None
        if _OFFERED_CATALOG_RE.search(normalize(last_reply)):
            return OpenAnswer("producto", "catalogo")
    return None


_DETAIL_RE = re.compile(r"\b(para (q|que) sirve|caracteristicas?|detalles?)\b")
# Palabras con las que se pregunta por algo sin nombrarlo.
_ASKING_RE = re.compile(
    r"^(para|que|q|sirve\w*|cuanto|cuesta\w*|precio\w*|vale\w*|sale\w*|sal[ei]an|info\w*|"
    r"caracteristicas?|detalles?|es[oea]s?|est[oea]s?|tiene\w*|como|y|el|la|de|del|mas|me|dime)$"
)


def names_nothing(text: str) -> bool:
    """«¿para qué sirve?», «¿cuánto cuesta?»: preguntan sin decir de qué."""
    words = re.findall(r"[a-z0-9]+", normalize(text))
    return bool(words) and all(_ASKING_RE.match(w) for w in words)


def named_by_customer(product: str, text: str) -> bool:
    """El producto que supuso el modelo tiene que estar en lo que escribió el cliente."""
    said = normalize(text)
    words = [w.rstrip("s") for w in normalize(product).split() if len(w) >= 3]
    return any(w[:5] in said for w in words)


def product_question(intent: str, product: str, text: str, focus: str) -> tuple[str, str]:
    """(intención, qué buscar). Si preguntan sin nombrar nada, es del que están viendo."""
    if focus and names_nothing(text) and not named_by_customer(product, text):
        return "producto", focus
    if focus and _DETAIL_RE.search(normalize(text)) and not named_by_customer(product, text):
        return "producto", focus
    return intent, product or text


_LISTED_RE = re.compile(rf"^{BULLET} .+? \(([A-Z]+-\d+)\):", re.M)


def focus_after(reply: str, previous: str | None) -> str | None:
    """Si se mostró un solo producto, se está hablando de ese; con varios, de ninguno."""
    codes = set(_LISTED_RE.findall(reply))
    if not codes:
        return previous
    return codes.pop() if len(codes) == 1 else None
