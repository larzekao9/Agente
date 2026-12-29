"""Utilidades de normalización y patrones de texto compartidos (solo biblioteca estándar)."""

from __future__ import annotations

import re
import unicodedata

PURCHASE_RE = re.compile(
    r"\b(quiero|quisiera|necesito|dame|deme|me llevo|pido|pedir|compro|comprar|ponme|agrega|anota|"
    r"me das|llevar|llevo)\b"
)

CATALOG_RE = re.compile(
    r"\b(precio|precios|cuanto cuestan?|cuanto salen?|cuanto valen?|cuestan?|"
    r"tienen|tiene|tienes|tenes|hay|venden|vendes|"
    r"disponible|disponibles|catalogo)\b"
    r"|\b(todos los|lista de|listado de|que|cuales) (productos|articulos)\b"
)

PERSON_RE = re.compile(
    r"\b(hablar\s+con\s+(una\s+persona|un\s+humano|alguien|asesor|vendedor)|"
    r"pasame\s+con|quiero\s+(un\s+)?(humano|asesor|persona))\b"
)
# Otras formas claras de pedirlo; aquí sí se respeta un «no» delante.
_OTRA_FORMA_PERSONA_RE = re.compile(
    r"\b(hablar con (un |una )?(persona|humano|asesor|asesora|agente|operador|operadora|"
    r"vendedor|vendedora|encargado|encargada)|"
    r"(conectame|comunicame|conectar|comunicar) con (un |una |el |la )?"
    r"(alguien|persona|humano|asesor|asesora|agente|operador|operadora|encargado|encargada)|"
    r"atencion humana|prefiero una persona)\b"
)
_NO_DELANTE_RE = re.compile(r"\b(no|sin)( (quiero|necesito|deseo|hace falta|quisiera))? $")


def pide_persona(texto_normalizado: str) -> bool:
    """El cliente pide con claridad que lo atienda una persona (texto ya normalizado)."""
    if PERSON_RE.search(texto_normalizado):
        return True
    return any(
        not _NO_DELANTE_RE.search(texto_normalizado[: m.start()])
        for m in _OTRA_FORMA_PERSONA_RE.finditer(texto_normalizado)
    )


PAYMENT_WORDS_RE = re.compile(r"\b(comprobante|pago|pague|transfer\w*|deposit\w*|qr|recibo)\b")

NUMBER_WORDS = {
    "un": 1,
    "uno": 1,
    "una": 1,
    "dos": 2,
    "tres": 3,
    "cuatro": 4,
    "cinco": 5,
    "seis": 6,
    "siete": 7,
    "ocho": 8,
    "nueve": 9,
    "diez": 10,
    "docena": 12,
}

STOPWORDS = {
    "quiero",
    "quisiera",
    "necesito",
    "dame",
    "deme",
    "me",
    "llevo",
    "pido",
    "pedir",
    "compro",
    "comprar",
    "ponme",
    "agrega",
    "anota",
    "das",
    "llevar",
    "el",
    "la",
    "los",
    "las",
    "un",
    "una",
    "uno",
    "unos",
    "unas",
    "de",
    "del",
    "al",
    "a",
    "y",
    "e",
    "o",
    "para",
    "por",
    "con",
    "en",
    "que",
    "cuanto",
    "cuesta",
    "sale",
    "vale",
    "precio",
    "precios",
    "tienen",
    "tiene",
    "hay",
    "venden",
    "disponible",
    "disponibles",
    "catalogo",
    "favor",
    "porfavor",
    "hola",
    "buenas",
    "buenos",
    "dias",
    "tardes",
    "noches",
    "gracias",
    "tambien",
    "ademas",
    "mas",
    "solo",
    "nomas",
    "algun",
    "alguna",
    "algo",
    "su",
    "tu",
    "mi",
    "unidad",
    "unidades",
    "pieza",
    "piezas",
    "x",
    "si",
    "no",
    "es",
    "son",
    "estan",
    "esta",
    "como",
    "cual",
    "cuales",
    # Palabras genéricas de «¿qué más tienen?»: no son el nombre de un producto.
    "producto",
    "productos",
    "articulo",
    "articulos",
    "todo",
    "todos",
    "toda",
    "todas",
    "ese",
    "esa",
    "eso",
    "este",
    "esto",
    "lista",
    "listado",
    "ofrecen",
    "manejan",
    "muestrame",
    "mostrar",
    "tienes",
    "tenes",
    "vendes",
    "ofreces",
    "manejas",
    "muestra",
    "ver",
    "ustedes",
    "tienda",
    "pagar",
}


def normalize(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text.lower())
    sin_tildes = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return re.sub(r"\s+", " ", sin_tildes).strip()


def product_tokens(segment: str) -> list[str]:
    tokens = re.findall(r"[a-z0-9]+", segment)
    return [
        t
        for t in tokens
        if t not in STOPWORDS and not t.isdigit() and t not in NUMBER_WORDS and len(t) >= 3
    ]
