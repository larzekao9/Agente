"""Si la tienda está abierta ahora y cuándo abre, calculado por código desde el texto del horario.

Claude se equivocaba al deducirlo («abrimos mañana lunes» siendo lunes). Si el texto no se entiende,
no se dice nada y Claude solo ve el horario tal cual.
"""

import re
import unicodedata
from datetime import datetime, timedelta

_DIAS = ("lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo")
_CLAVES = ("lun", "mar", "mie", "jue", "vie", "sab", "dom")
_DIA = r"(lun\w*|mar\w*|mie\w*|jue\w*|vie\w*|sab\w*|dom\w*)"
_RANGO_DIAS = re.compile(rf"{_DIA}(?:\s*(?:a|al|-|–|hasta)\s*{_DIA})?")
_RANGO_HORAS = re.compile(
    r"(\d{1,2})(?::(\d{2}))?\s*(?:h|hrs?)?\s*(?:a|-|–|hasta)\s*(\d{1,2})(?::(\d{2}))?"
)


def _plano(texto: str) -> str:
    sin_tildes = unicodedata.normalize("NFKD", texto.lower())
    return "".join(c for c in sin_tildes if not unicodedata.combining(c))


def _dia(palabra: str) -> int:
    return _CLAVES.index(palabra[:3])


def leer_horario(texto: str) -> dict[int, list[tuple[int, int]]] | None:
    """Día de la semana (0 = lunes) → tramos en minutos. `None` si no se entiende."""
    tramos: dict[int, list[tuple[int, int]]] = {d: [] for d in range(7)}
    entendido = False
    for parte in re.split(r"[;\n|]+", _plano(texto)):
        dias = _RANGO_DIAS.search(parte)
        if not dias:
            continue
        inicio = _dia(dias.group(1))
        fin = _dia(dias.group(2)) if dias.group(2) else inicio
        cuales = [(inicio + i) % 7 for i in range((fin - inicio) % 7 + 1)]
        resto = parte[dias.end() :]
        horas = [
            (int(a) * 60 + int(b or 0), int(c) * 60 + int(d or 0))
            for a, b, c, d in _RANGO_HORAS.findall(resto)
        ]
        if "cerrad" in resto and not horas:
            entendido = True
            continue
        for dia in cuales:
            tramos[dia].extend(h for h in horas if h[0] < h[1])
        entendido = entendido or bool(horas)
    return tramos if entendido else None


def _hora(minutos: int) -> str:
    return f"{minutos // 60}:{minutos % 60:02d}"


def estado_tienda(texto: str, ahora: datetime) -> str:
    """«Abierta ahora, hasta las 18:30» o «Cerrada ahora; abre hoy/mañana/el sábado a las 8:00»."""
    tramos = leer_horario(texto)
    if tramos is None:
        return ""
    minuto = ahora.hour * 60 + ahora.minute
    for inicio, fin in tramos[ahora.weekday()]:
        if inicio <= minuto < fin:
            return f"La tienda está ABIERTA ahora, hasta las {_hora(fin)}."
    for dias in range(8):
        dia = (ahora + timedelta(days=dias)).weekday()
        for inicio, _fin in sorted(tramos[dia]):
            if dias == 0 and inicio <= minuto:
                continue
            nombre = _DIAS[dia]
            cuando = (
                f"hoy ({nombre})"
                if dias == 0
                else f"mañana ({nombre})"
                if dias == 1
                else (f"el {nombre}")
            )
            return f"La tienda está CERRADA ahora; abre {cuando} a las {_hora(inicio)}."
    return ""
