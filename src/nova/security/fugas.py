"""Órdenes internas que la IA escribe como texto en vez de ejecutarlas.

Caso real (25-dic): un cliente recibió «<｜DSML｜ invoke name="fuera_de_tema">…». Ese texto no es
una respuesta: ni se envía ni se le vuelve a mostrar a la IA, que lo imitaría.
"""

import re
from typing import Any

RESPALDO = (
    "Disculpe, no pude revisar eso bien. ¿Me lo dice de otra forma o prefiere que le pase con "
    "una persona del equipo?"
)

# Etiquetas de llamada: «<｜DSML｜ …>», «<|tool_calls_begin|>», «<invoke name=…>», «</parameter>».
# La barra ancha «｜» tras «<» no existe en un mensaje normal: basta con ella, aunque quede cortada.
_ETIQUETA = re.compile(
    r"<\s*(?P<cierra>/?)\s*(?:"
    r"｜[^<>\n]*"
    r"|\|[^<>|\n]{1,40}\|[^<>\n]*"
    r"|(?:\w+:)?(?:function_calls?|tool_calls?|tool_use|invoke|parameter|"
    r"think(?:ing)?|reasoning|reflection|scratchpad|analysis)\b[^<>\n]*"
    r")>?",
    re.IGNORECASE,
)
_CAMPOS_DE_TEXTO = ("text", "caption", "body_text")


_RAZONA = re.compile(
    r"<\s*(think(?:ing)?|reasoning|reflection|scratchpad|analysis)\b[^<>]*>.*?<\s*/\s*\1\s*>",
    re.IGNORECASE | re.DOTALL,
)
# Nada de esto es una frase para un cliente, lo escriba el modelo que lo escriba.
_TECNICO = re.compile(
    r"</?[a-zA-Z_][\w:.-]*(?:\s[^<>\n]*)?/?>|```|[{\[,]\s*[\"'][\w ]+[\"']\s*:|"
    r"\b[a-z]+(?:_[a-z]+)+\s*\(|\b(?:tool|function|arguments|input|output|system|assistant|user)\s*[:=]\s*"
    r"[\"'{\[]"
)
_CORCHETES = re.compile(r"(?<!\[)\[(?!\[)([^\[\]]*)\](?!\])")


def sin_razonamiento(texto: str) -> str:
    """Quita lo que el modelo pensó en voz alta; queda la respuesta."""
    return _RAZONA.sub("", texto).strip()


def no_es_para_el_cliente(texto: str) -> bool:
    """Órdenes, código, datos sueltos o avisos del sistema en vez de una respuesta."""
    if tiene_orden_interna(texto) or _TECNICO.search(texto):
        return True
    # Las fotos enviadas y la suplantación de una persona tienen su propio control.
    aparte = re.compile(r"\s*envi[oó]\b|.*(?:persona del equipo|nota del sistema)", re.I)
    return any(not aparte.match(m.group(1)) for m in _CORCHETES.finditer(texto))


def tiene_orden_interna(texto: str) -> bool:
    return bool(_ETIQUETA.search(texto))


def sin_orden_interna(texto: str) -> str:
    """Quita la orden entera, con los datos que lleva entre etiquetas. Puede quedar vacío."""
    etiquetas = list(_ETIQUETA.finditer(texto))
    if not etiquetas:
        return texto
    ultima = etiquetas[-1]
    # Si la última etiqueta quedó abierta, la respuesta se cortó: lo que sigue también es la orden.
    resto = texto[ultima.end() :] if ultima["cierra"] else ""
    return f"{texto[: etiquetas[0].start()].rstrip()}\n\n{resto.strip()}".strip()


def texto_para_enviar(texto: str) -> str:
    return (sin_orden_interna(texto) or RESPALDO) if tiene_orden_interna(texto) else texto


def mensaje_para_enviar(payload: dict[str, Any]) -> dict[str, Any]:
    """El mensaje de salida sin órdenes internas, también en lo que va después de un video."""
    limpio: dict[str, Any] = {}
    for clave, valor in payload.items():
        if isinstance(valor, dict):
            limpio[clave] = mensaje_para_enviar(valor)
        elif isinstance(valor, str) and clave in _CAMPOS_DE_TEXTO:
            limpio[clave] = texto_para_enviar(valor)
        else:
            limpio[clave] = valor
    return limpio
