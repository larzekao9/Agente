"""Última revisión de la respuesta: corta, sin contradicciones y dentro de la conversación."""

import re

from nova.execution.commerce_flow import normalize

_GREETING_RE = re.compile(
    r"^\s*¡?\s*(hola|buenas|buenos dias|buen dia|bienvenid[oa])\b[^.!?\n]*[.!?]\s*", re.IGNORECASE
)
_WELCOME_RE = re.compile(r"^\s*bienvenid[oa]\b[^.!?\n]*[.!?]\s*", re.IGNORECASE)
_OFFER_RE = re.compile(
    r"^(¿(en que (mas )?(te|le) ayudo|(te|le) ayudo (con|en) algo mas)[^?]*\?|"
    r"puedes? consultar productos[^.]*\.)\s*"
)
_CONFIRM_RE = re.compile(r"¿confirmas?\b", re.IGNORECASE)
_SEE_MORE_RE = re.compile(
    r"\s*¿(te |le )?(gustar[ií]a|quieres?|deseas?|necesitas?)[^?¿]*"
    r"\b(ver|detalles|opciones|informaci[oó]n)\b[^?¿]*\?",
    re.IGNORECASE,
)
_LIST_TITLE = "Productos disponibles:"
_EMPTY_ACK_RE = re.compile(
    r"^(¡?(perfecto|claro|excelente|genial|entendido|listo)[!.,]?\s*)+(¿te interesa\?)?$",
    re.IGNORECASE,
)
_DENIAL_RE = re.compile(r"\bno (tenemos|contamos con|vendemos|hay|manejamos)\b")
_PRICE_LINE_RE = re.compile(
    r"^\s*(?:[-•]\s*(?:\d+\s*[×x]\s*)?|\d+\s*[×x]\s*)(?P<name>.+?)\s*(?:\([A-Z]{1,4}-?\d+\))?\s*"
    r"(?::\s*|\()Bs\.?\s*(?P<price>\d+(?:[.,]\d{1,2})?)",
    re.MULTILINE,
)
_WORD_RE = re.compile(r"[^\W\d_]{4,}")


def _without_greeting(block: str) -> str:
    rest = _GREETING_RE.sub("", block, count=1)
    if rest != block:
        rest = _WELCOME_RE.sub("", rest, count=1)
    return rest.strip()


def _is_only_offer(block: str) -> bool:
    plain = normalize(block)
    while found := _OFFER_RE.match(plain):
        plain = plain[found.end() :]
    return not plain.strip()


def tidy_reply(reply: str, *, already_talking: bool) -> str:
    """Sin bloques repetidos ni saludos a mitad de charla, y la pregunta a contestar al final."""
    blocks: list[str] = []
    seen: set[str] = set()
    for block in (b.strip() for b in reply.split("\n\n")):
        key = normalize(block)
        if block and key not in seen:
            seen.add(key)
            blocks.append(block)

    if already_talking or len(blocks) > 1:
        trimmed = []
        for block in blocks:
            rest = _without_greeting(block)
            if rest != block and (not rest or _is_only_offer(rest)):
                # El saludo solo vale si es lo único que hay que decir.
                if len(blocks) == 1:
                    trimmed.append(block)
                continue
            trimmed.append(rest if already_talking and rest else block)
        blocks = trimmed or blocks

    # La oferta genérica sobra cuando ya queda algo que contestar.
    useful = [b for b in blocks if not _is_only_offer(b)]
    if any("?" in b or "persona" in normalize(b) or _LIST_TITLE in b for b in useful):
        blocks = useful

    # Encima de las opciones, «¡Perfecto!» o «¿quieres ver las opciones?» no ayudan a decidir.
    if any(_LIST_TITLE in b for b in blocks):
        trimmed = [
            b if _LIST_TITLE in b else _EMPTY_ACK_RE.sub("", _SEE_MORE_RE.sub("", b).strip())
            for b in blocks
        ]
        if trimmed != blocks:
            blocks = [b for b in trimmed if b]
            if not any("?" in b for b in blocks):
                blocks.append("¿Cuál te interesa?")

    # La confirmación es lo que el cliente tiene que contestar: va al final.
    confirm = [b for b in blocks if _CONFIRM_RE.search(b)]
    if confirm:
        blocks = [b for b in blocks if b not in confirm] + confirm
    return "\n\n".join(blocks)


# Solo la memoria sabe si se está retomando algo; el modelo lo suele suponer.
_GOING_BACK_RE = re.compile(r"(?i)\b(volvemos|volviendo|retom\w+|de nuevo|otra vez|como antes)\b")


# Afirmaciones sobre existencias o presupuesto: solo valen si las escribe el código.
STOCK_CLAIM_RE = re.compile(
    r"\b(en stock|tenemos stock|hay stock|no (tengo|tenemos|hay|contamos)\b.*\bstock|"
    r"presupuesto|unic[oa] (modelo )?disponible|es el unico)"
)


def practical_intro(intro: str) -> str:
    """La frase previa solo vale si dice algo: ni preguntas ni «perfecto, entiendo»."""
    sentences = re.split(r"(?<=[.!?])\s+", intro.strip())
    return " ".join(
        s
        for s in sentences
        if "?" not in s
        and len(s.split()) > 3
        and not _GOING_BACK_RE.search(s)
        and not STOCK_CLAIM_RE.search(normalize(s))
    )


def _prices(text: str) -> dict[str, tuple[str, float]]:
    found: dict[str, tuple[str, float]] = {}
    for match in _PRICE_LINE_RE.finditer(text):
        name = match.group("name").strip()
        found[normalize(name)] = (name, float(match.group("price").replace(",", ".")))
    return found


def price_changes(reply: str, history: list[dict[str, str]]) -> str:
    """Si un precio ya no es el que se le dijo antes, se le avisa en vez de contradecirse."""
    before: dict[str, tuple[str, float]] = {}
    for message in history:
        if message["role"] != "user":
            before.update(_prices(message["content"]))
    notes = [
        f"Ojo: el precio de {name} cambió desde que te lo dije "
        f"(antes Bs {before[key][1]:.2f}, ahora Bs {price:.2f})."
        for key, (name, price) in _prices(reply).items()
        if key in before and abs(before[key][1] - price) >= 0.005
    ]
    return "\n".join(notes)


def _singular(word: str) -> str:
    if len(word) > 5 and word.endswith("es") and word[-3] in "rlnd":
        return word[:-2]
    return word.removesuffix("s")


def off_context(written: str, *, context: str, vocabulary: set[str]) -> list[str]:
    """Cosas de la tienda que el modelo nombra sin que nadie las haya mencionado."""
    known = {_singular(w) for w in _WORD_RE.findall(normalize(context))}
    catalog = {_singular(w) for w in vocabulary}
    said = {_singular(w) for w in _WORD_RE.findall(normalize(written))}
    return sorted((said & catalog) - known)


def denies_what_it_shows(written: str, *, has_products: bool) -> bool:
    """«No tenemos» justo encima de la lista de lo que sí hay."""
    return has_products and bool(_DENIAL_RE.search(normalize(written)))
