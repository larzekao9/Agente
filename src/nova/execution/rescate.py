"""Fase 1 (PLAN_ATENCION_ROBUSTA.md): punto seguro, escalera de rescate y referencias.

Reglas estrictas:
1. Nunca se envía dos veces seguidas la misma respuesta.
2. Toda respuesta deja un siguiente paso (una pregunta, opciones o una persona).
3. Un mensaje que no se entiende no borra el tema, el carrito ni la pregunta pendiente.
4. Precios y stock salen solo del ARM en el momento (nunca se guardan en `ancla`).
5. Las decisiones de rescate las toma el código, no el LLM.
"""

from __future__ import annotations

import re
from typing import Any

from nova.execution.commerce_flow import STOPWORDS, normalize, product_tokens

# Risa, teclas al azar, puntuación suelta o relleno sin intención
_LAUGH_RE = re.compile(r"^(?:[jaehiuo]{2,}|js(?:js)+|ja(?:ja)+|je(?:je)+|ji(?:ji)+|xd+|lol+)$")
_KEYBOARD_MASH_RE = re.compile(
    r"^(?:asdf\w*|qwer\w*|zxcv\w*|sdfg\w*|hjkl\w*|fghj\w*|lkjh\w*|qwerty\w*)$"
)
_VOWEL_RE = re.compile(r"[aeiou]")
_FILLER_RE = re.compile(r"^(?:mmm+|ehh+|ahh+|ohh+|uhh+|hmm+|pss+|bro+|wey+)$")

_INSULT_RE = re.compile(
    r"\b(inutil|idiota|tonto|tonta|estupido|estupida|imbecil|basura|porqueria|mierda|"
    r"pesim[oa]|tarad[oa]|bobo|boba|mens[oa]|no sirves|sirves para nada|maldit[oa]|"
    r"huevon|pelotud[oa]|pendej[oa])\b"
)
_UNCERTAIN_RE = re.compile(
    r"^\s*(?:no\s+se|ni\s+idea|no\s+estoy\s+segur[oa]|no\s+mejor\s+no|mejor\s+no|"
    r"dejalo|ya\s+no|paso|nada|ningun[oa]|me\s+da\s+igual)[\s,!?.¡¿]*$"
)

# Referencias ordinales y "la otra"
_ORDINAL_MAP: tuple[tuple[re.Pattern[str], int], ...] = (
    (re.compile(r"\b(primer[oa]?|1r[oa]?|la\s+1|el\s+1)\b"), 0),
    (re.compile(r"\b(segund[oa]|2d[oa]|la\s+2|el\s+2)\b"), 1),
    (re.compile(r"\b(tercer[oa]?|3r[oa]?|la\s+3|el\s+3)\b"), 2),
    (re.compile(r"\b(cuart[oa]|4t[oa]|la\s+4|el\s+4)\b"), 3),
    (re.compile(r"\b(ultim[oa])\b"), -1),
)
_OTHER_RE = re.compile(r"\b(la\s+otra|el\s+otro|otra\s+opcion|otro\s+modelo)\b")
_MEASURE_REF_RE = re.compile(r"\b(?:el|la|los|las)?\s*de\s+(\d+(?:[.,/]\d+)?)\s*([a-z\"]{0,3})\b")
_VAGUE_QTY_RE = re.compile(
    r"^\s*(?:dame|quiero|ponme|llevo|me\s+llevo|agrega|anade)?\s*"
    r"(?:\d+|un|una|uno|dos|tres|cuatro|cinco)\s*"
    r"(?:de\s+es[oa]s|es[oa]s|unidades?|piezas?|pares?)?\s*[.!?]*$"
)
_BARE_PLURAL_REF_RE = re.compile(r"^\s*(?:dame|quiero|llevo)?\s*(?:es[oa]s|est[oa]s)\s*[.!?]*$")


def is_insult(text: str) -> bool:
    """True si el mensaje contiene un insulto o agresión hacia el asistente."""
    return bool(_INSULT_RE.search(normalize(text)))


def is_uncertain_or_abort(text: str) -> bool:
    """True si el cliente duda («no sé») o desiste suavemente («no mejor no»)."""
    return bool(_UNCERTAIN_RE.match(normalize(text)))


def is_gibberish(text: str) -> bool:
    """True si el mensaje es risa, teclas al azar o texto sin sentido comprensible."""
    t = normalize(text)
    if not t:
        return True
    cleaned = re.sub(r"[^a-z0-9\s]", "", t).strip()
    if not cleaned:
        return True
    tokens = cleaned.split()
    if len(tokens) == 1:
        tok = tokens[0]
        if tok.isdigit():
            return False  # Un número suelto puede ser una elección de opción ("1", "2")
        if _LAUGH_RE.match(tok) or _KEYBOARD_MASH_RE.match(tok) or _FILLER_RE.match(tok):
            return True
        # Palabra sin vocales de >=3 letras (ej. "jsjsjs", "kjh", "sdfg") salvo códigos cortos
        if len(tok) >= 3 and not _VOWEL_RE.search(tok) and tok not in {"qr", "bs", "pvc", "led"}:
            return True
        # Caracter repetido ("aaaa", "zzzz")
        if len(tok) >= 3 and len(set(tok)) == 1:
            return True
    return False


def common_product_label(products: list[dict[str, Any]]) -> str:
    """Etiqueta corta compartida para los productos vistos (ej. 'las bisagras')."""
    if not products:
        return "lo que estábamos viendo"
    if len(products) == 1:
        return str(products[0].get("nombre") or "ese producto")
    first_words = [product_tokens(normalize(str(p.get("nombre") or "")))[:1] for p in products[:4]]
    shared = {w[0].rstrip("s") for w in first_words if w}
    if len(shared) == 1:
        word = next(iter(shared))
        return f"los productos de {word}" if not word.endswith("a") else f"las {word}s"
    return "los productos que vimos"


def build_anchor(
    *,
    action: str,
    pending_cart: dict[str, Any] | None,
    last_products: list[dict[str, Any]],
    previous_anchor: dict[str, Any] | None = None,
    focused_product_id: str | None = None,
) -> dict[str, Any] | None:
    """Construye el punto seguro (`ancla`) SOLO a partir de datos sin precios ni stock."""
    if pending_cart and pending_cart.get("disambiguation"):
        disamb = pending_cart["disambiguation"]
        opts = [
            str(o.get("nombre") or "") for o in (disamb.get("opciones") or []) if o.get("nombre")
        ]
        label = str(disamb.get("query") or common_product_label(disamb.get("opciones") or []))
        if len(opts) == 2:
            pregunta = f"¿prefiere {opts[0]} o {opts[1]}?"
        elif opts:
            pregunta = "¿cuál de las opciones prefiere?"
        else:
            pregunta = "¿cuál prefiere?"
        return {
            "tema": "eleccion",
            "etiqueta": label,
            "pregunta": pregunta,
            "opciones": opts[:5],
        }

    if pending_cart and pending_cart.get("lineas"):
        opts = [str(ln.get("nombre") or "") for ln in pending_cart["lineas"] if ln.get("nombre")]
        pregunta = (
            "¿seguimos con su carrito o busca algo más?"
            if pending_cart.get("entrega")
            else "¿lo recoge en tienda o prefiere delivery?"
        )
        return {
            "tema": "carrito",
            "etiqueta": "su carrito",
            "pregunta": pregunta,
            "opciones": opts[:5],
        }

    if action in {"catalog", "catalog_close", "advice", "product_detail"} and last_products:
        opts = [str(p.get("nombre") or "") for p in last_products[:4] if p.get("nombre")]
        label = common_product_label(last_products[:4])
        focused = (
            next((p for p in last_products if str(p.get("id")) == focused_product_id), None)
            if action == "product_detail" and focused_product_id
            else None
        )
        if focused is not None:
            pregunta = f"¿quiere llevar {focused['nombre']} o ver algo más?"
        elif len(opts) == 2:
            pregunta = f"¿te interesa {opts[0]} o {opts[1]}?"
        elif len(opts) == 1:
            pregunta = f"¿quiere llevar {opts[0]} o ver algo más?"
        else:
            pregunta = "¿cuál de estos te interesa?"
        return {
            "tema": "productos",
            "etiqueta": label,
            "pregunta": pregunta,
            "opciones": opts,
        }

    if action in {
        "business_hours",
        "business_location",
        "business_payment_methods",
        "policy",
        "shipping_policy",
    }:
        return _still_valid(previous_anchor) or {
            "tema": "negocio",
            "etiqueta": "tu consulta",
            "pregunta": "¿buscas algún producto o quieres revisar un pedido?",
            "opciones": [],
        }

    return _still_valid(previous_anchor)


def _still_valid(anchor: dict[str, Any] | None) -> dict[str, Any] | None:
    """Sin carrito ni elección pendiente, su pregunta ya no toca."""
    return None if anchor and anchor.get("tema") in {"carrito", "eleccion"} else anchor


def _categories_hint(categories: list[str] | None) -> str:
    cats = [c.strip() for c in (categories or []) if c and c.strip()]
    if not cats:
        return ""
    unique = list(dict.fromkeys(cats))[:5]
    return "Tenemos " + ", ".join(unique).lower() + "."


def format_not_sold_reply(
    query: str,
    *,
    categories: list[str] | None = None,
    ancla: dict[str, Any] | None = None,
) -> str:
    """§1.5: 'No vendemos pollo. Tenemos herramientas, pintura, bisagras…'."""
    clean_q = query.strip()
    head = f"No vendemos {clean_q}." if clean_q else "No encontré ese producto en nuestro catálogo."
    cat_hint = _categories_hint(categories)
    parts = [head]
    if cat_hint:
        parts.append(cat_hint)
    if (
        ancla
        and ancla.get("tema") in {"productos", "eleccion", "carrito"}
        and ancla.get("etiqueta")
    ):
        parts.append(f"¿Seguimos con {ancla['etiqueta']} o busca algo más?")
    else:
        parts.append("¿Le muestro algo de eso o busca otro producto?")
    return " ".join(parts)


def format_cancel_without_order_reply(ancla: dict[str, Any] | None = None) -> str:
    """§1.5: Cancelar sin pedido vuelve al ancla o da un paso siguiente claro."""
    base = "No tiene pedidos activos para cancelar."
    if ancla and ancla.get("etiqueta") and ancla.get("pregunta"):
        return f"{base} Estábamos con {ancla['etiqueta']}, {ancla['pregunta']}"
    return f"{base} ¿Busca algún producto o quiere ver nuestro catálogo?"


def format_arm_down_reply(
    fail_count: int,
    *,
    query: str = "",
    ancla: dict[str, Any] | None = None,
) -> str:
    """§2.2: Dice la verdad sin cifras cuando falla el ARM y varía si sigue caído."""
    topic = query.strip() or str((ancla or {}).get("etiqueta") or "")
    if fail_count <= 1:
        noted = f" Dejo anotado que buscas {topic}." if topic else ""
        return (
            f"Ahora no puedo confirmar precios ni consultar el sistema.{noted} "
            "¿Me escribe en unos minutos o prefiere que le pase con una persona?"
        )
    if fail_count % 2 == 0:
        return (
            "El sistema sigue sin responder, así que no puedo darte ese dato. "
            "¿Quiere que le pase con una persona del equipo?"
        )
    return (
        "Todavía no logro consultarlo. Tu consulta queda anotada; "
        "¿lo intentamos en un rato o hablas con una persona?"
    )


def rescue_reply(
    tropiezo: int,
    ancla: dict[str, Any] | None,
    *,
    categories: list[str] | None = None,
    insult: bool = False,
    uncertain: bool = False,
) -> str:
    """§1.2: Escalera de rescate determinista (tropiezos 1, 2 y 3+)."""
    rung = max(1, tropiezo)
    prefix = "Lamento la molestia. " if insult else ""

    # Sin ancla (inicio de la charla): decir qué vende el negocio sin repetir su nombre
    if not ancla or not ancla.get("etiqueta"):
        cat_hint = _categories_hint(categories)
        if rung == 1:
            if cat_hint:
                return f"{prefix}{cat_hint} ¿Qué estás buscando hoy?"
            return (
                f"{prefix}No te entendí bien. "
                "¿Busca algún producto, ver un pedido o hablar con una persona?"
            )
        if rung == 2:
            return (
                f"{prefix}Para orientarle rápido, dígame qué prefiere:\n"
                "1. Ver productos disponibles\n"
                "2. Consultar un pedido\n"
                "3. Hablar con una persona"
            )
        return (
            f"{prefix}Si prefiere, le paso con una persona del equipo para ayudarte mejor. "
            "¿Quieres que te conecte?"
        )

    etiqueta = str(ancla.get("etiqueta") or "lo anterior")
    pregunta = str(ancla.get("pregunta") or "¿en qué seguimos?")
    opciones = [str(o) for o in (ancla.get("opciones") or []) if o]

    if insult:
        if rung >= 3:
            return (
                "Lamento la molestia. Si prefiere, le paso con una persona del equipo "
                "para atenderte mejor. ¿Quieres que te conecte?"
            )
        return f"Lamento la molestia. Si quiere seguimos con {etiqueta}: {pregunta}"

    if uncertain:
        if opciones and rung <= 2:
            numbered = "\n".join(f"{i}. {opt}" for i, opt in enumerate(opciones[:4], 1))
            extra_idx = len(opciones[:4]) + 1
            return (
                f"No hay problema, tómate tu tiempo. Puedes elegir una opción o ver otra cosa:\n"
                f"{numbered}\n{extra_idx}. Ver otra cosa"
            )
        return (
            f"Sin problema, dejamos {etiqueta} en pausa. "
            "¿Quiere buscar otro producto o hablar con una persona del equipo?"
        )

    if rung == 1:
        return f"No te entendí bien. Estábamos con {etiqueta}, {pregunta}"

    if rung == 2:
        if opciones:
            numbered = "\n".join(f"{i}. {opt}" for i, opt in enumerate(opciones[:4], 1))
            extra_idx = len(opciones[:4]) + 1
            return f"Elige una opción para continuar:\n{numbered}\n{extra_idx}. Otra cosa"
        return (
            f"Para ayudarte con {etiqueta}, elige una opción:\n"
            "1. Continuar con esto\n"
            "2. Buscar otra cosa\n"
            "3. Hablar con una persona"
        )

    return (
        "Parece que no nos estamos entendiendo. "
        "¿Quiere que le pase con una persona del equipo o prefiere buscar otra cosa?"
    )


# Precios, horas o listas: una respuesta con datos no se cambia por un «no te entendí».
_DATA_RE = re.compile(r"Bs ?\d|\d{1,2}:\d{2}|^- |\d+ (d[ií]as|horas|meses)", re.M)


def ensure_not_repeated(
    reply: str,
    previous_reply: str,
    *,
    tropiezos: int,
    ancla: dict[str, Any] | None,
    categories: list[str] | None = None,
) -> tuple[str, int, bool]:
    """§1.3: Si la respuesta es igual a la anterior (normalizada), sube un escalón de rescate.

    Devuelve `(final_reply, new_tropiezos, changed)`.
    """
    if not previous_reply.strip() or normalize(reply) != normalize(previous_reply):
        return (reply, tropiezos, False)

    if _DATA_RE.search(reply) or "para confirmar, escribe" in normalize(reply):
        # Pidió otra vez un dato: se le da, avisando que es el mismo.
        return (f"Se lo repito:\n\n{reply}", tropiezos, False)

    next_rung = max(1, tropiezos + 1)
    candidate = rescue_reply(next_rung, ancla, categories=categories)
    if normalize(candidate) == normalize(previous_reply):
        next_rung = max(3, next_rung + 1)
        candidate = rescue_reply(next_rung, ancla, categories=categories)
    if normalize(candidate) == normalize(previous_reply):
        candidate = "¿Prefieres que te conecte con una persona del equipo o vemos otro producto?"
    return (candidate, next_rung, True)


def ensure_next_step(reply: str) -> str:
    """Regla 2: toda respuesta deja un siguiente paso (pregunta, opciones o persona).

    No se pega la pregunta del carrito a cualquier respuesta: eso ya lo hacen los rescates.
    """
    clean = reply.strip()
    if not clean:
        return "¿Busca algún producto, ver su pedido o hablar con una persona?"
    low = normalize(clean)
    if clean.endswith("cuando necesites algo."):  # una despedida no pregunta nada
        return clean
    asks = "?" in clean or "¿" in clean or "\n1." in clean or "para confirmar, escribe" in low
    if asks or "persona" in low or "equipo" in low:
        return clean
    return f"{clean}\n\n¿Le ayudo con algo más?"


def _named_in(text: str, products: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Los que más palabras del mensaje llevan en el nombre; si ninguno, todos."""
    words = [w.rstrip("s") for w in re.findall(r"[a-z]+", text) if len(w) >= 3]
    words = [w for w in words if w not in STOPWORDS]
    scores = [
        sum(bool(re.search(rf"\b{w}", normalize(str(p.get("nombre") or "")))) for w in words)
        for p in products
    ]
    best = max(scores, default=0)
    return [p for p, score in zip(products, scores, strict=True) if score == best]


def resolve_product_reference(
    text: str,
    seen: list[dict[str, Any]],
    *,
    last_focused_id: str | None = None,
) -> tuple[dict[str, Any] | None, bool]:
    """§1.4: Resuelve referencias sobre los productos vistos (`seen`).

    Devuelve `(producto, es_ambiguo)`:
    - `(prod, False)` si la referencia señala un único producto de `seen`.
    - `(None, True)` si la referencia es ambigua (ej. 'dame 2' o 'esas' con 2+ productos vistos).
    - `(None, False)` si el texto no es una referencia a `seen`.
    """
    if not seen:
        return (None, False)

    t = normalize(text)

    # 1) Ordinal explícito: "la primera", "el segundo", "la última"
    for pattern, idx in _ORDINAL_MAP:
        if pattern.search(t):
            if idx == -1:
                return (seen[-1], False)
            if 0 <= idx < len(seen):
                return (seen[idx], False)

    # 2) "la otra" / "el otro"
    if _OTHER_RE.search(t):
        if len(seen) == 2:
            if last_focused_id and str(seen[0].get("id")) == last_focused_id:
                return (seen[1], False)
            if last_focused_id and str(seen[1].get("id")) == last_focused_id:
                return (seen[0], False)
            # Sin foco previo, la "otra" respecto a la primera mostrada suele ser la segunda
            return (seen[1], False)
        if len(seen) > 2:
            others = [p for p in seen if str(p.get("id")) != (last_focused_id or "")]
            if len(others) == 1:
                return (others[0], False)
            return (None, True)
        return (seen[0], False)

    # 3) Medida explícita: "la de 4", "el de 800", "la de 3 pulgadas"
    if (m := _MEASURE_REF_RE.search(t)) is not None:
        num = m.group(1)
        num_re = re.compile(rf"(?<!\d){re.escape(num)}(?!\d)")
        matches = [p for p in seen if num_re.search(normalize(str(p.get("nombre") or "")))]
        if len(matches) > 1:
            # «la llave de 1/2»: el nombre que dijo decide entre los de esa medida.
            matches = _named_in(t, matches)
        if len(matches) == 1:
            return (matches[0], False)
        if len(matches) > 1:
            return (None, True)

    # 4) Cantidad vaga o plural sin especificar cuál ("dame 2", "esas") con 2+ productos vistos
    if last_focused_id and _VAGUE_QTY_RE.match(t):
        # «quiero 1» justo después de ver un producto: es ese.
        focused = [p for p in seen if str(p.get("id")) == last_focused_id]
        if focused:
            return (focused[0], False)
    if len(seen) >= 2 and (_VAGUE_QTY_RE.match(t) or _BARE_PLURAL_REF_RE.match(t)):
        return (None, True)

    return (None, False)


_ASSENT_RE = re.compile(
    r"^\W*((ok|okey|okay|vale|ya|bueno|si|dale|listo|aja|perfecto|esta bien)\W*)+$"
)


def is_bare_assent(text: str) -> bool:
    """«ok», «dale», «ya»: asiente, pero no dice cuál quiere."""
    return bool(_ASSENT_RE.match(normalize(text)))


def has_distinguishing_token(text: str, candidates: list[dict[str, Any]]) -> bool:
    """True si el texto del cliente distingue un producto concreto entre `candidates`."""
    if len(candidates) <= 1:
        return True
    t = normalize(text)
    if any(p.search(t) for p, _ in _ORDINAL_MAP) or _OTHER_RE.search(t):
        return True
    if _MEASURE_REF_RE.search(t):
        return True
    if re.search(r"\b(barat[oa]|economic[oa]|car[oa])\b", t):
        return True
    words = [w for w in re.findall(r"[a-z0-9]+", t) if len(w) >= 2 and w not in STOPWORDS]
    # Quitar cantidades solas ("2", "3") que no coincidan con medidas de productos
    scores = []
    for p in candidates:
        p_norm = normalize(str(p.get("nombre") or ""))
        score = 0
        for w in words:
            pat = rf"(?<!\d){re.escape(w)}(?!\d)" if w.isdigit() else rf"\b{re.escape(w)}"
            if re.search(pat, p_norm):
                score += 1
        scores.append(score)
    best = max(scores, default=0)
    return best > 0 and scores.count(best) == 1
