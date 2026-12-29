"""Intenciones y filtros puros de texto para cobro, reclamos y anti-repetición.

Sin estado ni llamadas al ARM: solo analiza texto en español.
"""

from __future__ import annotations

import re
import unicodedata

_PREGUNTA = re.compile(r"¿[^¿?]*\?")


def plano(texto: str) -> str:
    """Minúsculas sin tildes."""
    sin_tildes = unicodedata.normalize("NFKD", texto.lower())
    return "".join(c for c in sin_tildes if not unicodedata.combining(c))


def _oraciones(texto: str) -> list[str]:
    return [o for o in re.split(r"(?<=[.!?…])\s+|\n+", texto) if o.strip()]


def _huella(oracion: str) -> str:
    return re.sub(r"\W+", " ", plano(oracion)).strip()


def pregunta_final(texto: str) -> str:
    """Última pregunta del mensaje en minúsculas sin tildes, o vacío."""
    preguntas = _PREGUNTA.findall(plano(texto))
    return preguntas[-1] if preguntas else ""


def _sin_ultima_pregunta(texto: str) -> str:
    preguntas = _PREGUNTA.findall(texto)
    if not preguntas:
        return texto
    idx = texto.rfind(preguntas[-1])
    return texto[:idx].strip()


def sin_lo_ya_dicho(texto: str, charla: list[dict[str, str]]) -> str:
    """Quita las frases que ya dijo hace poco, palabra por palabra.

    Las preguntas y las líneas con cifras se dejan: el precio o el total sí se pueden repetir.
    """
    previas = [m["content"] for m in charla if m.get("role") == "assistant"][-5:]
    dichas = {_huella(o) for p in previas for o in _oraciones(p)}
    for o in _oraciones(texto):
        h = _huella(o)
        if len(h) >= 25 and h in dichas and "?" not in o and not re.search(r"\d", o):
            texto = texto.replace(o, "", 1)
    return re.sub(r"\n{3,}", "\n\n", re.sub(r"[ \t]+\n", "\n", texto)).strip()


def es_calco(texto: str, charla: list[dict[str, str]]) -> bool:
    """Copió un mensaje suyo de hace poco: quitando lo ya dicho no queda nada nuevo."""
    limpio = sin_lo_ya_dicho(texto, charla)
    if limpio == texto.strip():
        return False
    pregunta = _huella(pregunta_final(texto))
    previas = [_huella(m["content"]) for m in charla if m.get("role") == "assistant"][-3:]
    if pregunta and not any(pregunta in p for p in previas):
        return False
    return len(_huella(_sin_ultima_pregunta(limpio))) < 15


def ya_se_lo_dijo(respuesta: str, charla: list[dict[str, str]]) -> bool:
    """Cada respuesta fija sale una sola vez por chat: la segunda vez conversa la IA."""
    primera = _huella(_oraciones(respuesta)[0]) if _oraciones(respuesta) else ""
    if len(primera) < 18:
        return False
    previas = [_huella(m["content"]) for m in charla if m.get("role") == "assistant"][-8:]
    return any(primera in p for p in previas)


# --- Pago ---

_PIDE_PAGAR = re.compile(
    r"\bqr\b|\b(quiero|quisiera|deseo|voy a|puedo|para|listo para) pagar\b|"
    r"\b(como|donde|a donde) (le |te |lo |la |se )?(pago|paga|pagar|deposito|transfiero)\b|"
    r"\bcomo (hago|hacer) (para|el) pag\w+|\b(datos|cuenta) (de|del|para) (el )?pag\w+|"
    r"^\W*(pagar|pagar ahora|lo pago|la pago)\W*$"
)
_NO_PIDE_PAGAR = re.compile(
    r"\b(ya (lo |la |le )?(pague|hice|deposite|transferi)|pague|rechaz\w*|devol\w*|reembols\w*|"
    r"por ?que|comprobante|cancel\w*|no (quiero|puedo|voy|deseo|me)|efectivo|tarjeta de "
    r"(credito|debito)|vencid\w*|otr[oa] qr)\b"
)
_OFRECE_QR = re.compile(r"\b(paso|pase|envi\w+|mand\w+|pagar\w*)\b[^?]*\bqr\b|\bqr\b[^?]*\bpag\w+")
_TRABA = (
    r"no (me |se |lo |la )*(quiere|puedo|puede|deja|abre|abro|entra|sale|lee|carga|funciona|pega|"
    r"reconoce|escanea|agarra|acepta)"
)
_COSA_QR = r"(qr|foto|imagen|galeria|codigo|escane\w*)"
_NO_LOGRA_PAGAR = re.compile(
    rf"\b{_COSA_QR}\b[^\n]{{0,60}}\b{_TRABA}\b|\b{_TRABA}\b[^\n]{{0,60}}\b({_COSA_QR}|pagar\w*)\b|"
    r"no (tengo|uso|manejo|cuento con)\b[^\n]{0,20}\b(qr|app|aplicacion|banco|cuenta|banca)\b|"
    r"\bno se (como )?(pagar|usar)\b|\bno (se|entiendo) [^\n]{0,20}\b(bancos?|qr)\b|"
    r"\b(guarde|descargue|baje|tengo) [^\n]{0,15}\b(foto|imagen|qr)\b"
    r"[^\n]{0,15}\bque (h?ago|sigue)\b"
)
_YA_PAGO_BLOQ = re.compile(
    r"\b(ya (lo |la )?(pague|deposite|transferi)|comprobante|reembols\w*|cancel\w*)\b"
)
_YA_PAGO = re.compile(
    r"\bya ((se )?(lo|la|le|les|te) )?(hice|ise|ice|hize|pague|transferi|deposite|yapee)\b|"
    r"\bya (te|le|les) (llego|pague)\b|\bpago (hecho|realizado)\b|\bacabo de (pagar|transferir)\b"
)
_AUN_NO_PAGO = re.compile(r"\b(no|cuando|si|luego|despues|una vez|apenas)\b")
_CUANDO = re.compile(
    r"\ba (q|k|que|ke) hora\b|\bcuanto (falta|tarda\w*|demora\w*|tiempo|mas)\b|"
    r"\b(tarda|demora)n? mucho\b|\bcuando (me )?(llega|mandan|envian|aprueban|confirman|estara)\b"
)
_ASIENTE = re.compile(
    r"^\W*((ya|ahi|aqui|listo|lista|ok|okey|oki|dale|bueno|bien|gracias|muchas|perfecto|esta|"
    r"hecho|si|a|usted|va|vale|entendido)\W*){1,4}$"
)
_ACEPTA = re.compile(
    r"^\W*(si|sii+|sip|claro|dale|ok|okey|oki|bueno|bien|perfecto|por favor|porfa|va|vale|"
    r"de acuerdo|adelante|mandemelo|mandamelo|pasemelo|pasamelo)\b"
)
_DICE_QUE_RECIBIO = re.compile(
    r"\bgracias por (el|la|su|tu) (comprobante|foto|pago|captura)\b|"
    r"\b(lo|la) (estoy|estamos) (registrando|revisando)\b|"
    r"\bya (lo|la) (registr|recib|teng|tenem)\w+|"
    r"^\W*(perfecto|listo|gracias|excelente)\b[^\n]{0,40}"
    r"\buna persona (lo|la) (revis|va a revis)\w*|"
    r"\b(recibi|recibimos|registramos|registre|tenemos) (ya )?"
    r"(su|tu|el) (pago|comprobante)\b|\b(su|tu|el) (pago|comprobante) (ya )?(fue|esta|quedo) "
    r"(registrad|recibid|en revision)\w*"
)
_AYUDA_QR = "la foto del qr no se abre tocandola"
_EXPLICA_MAL_EL_QR = re.compile(
    r"\b(toc|puls|presion)\w* [^.?!\n]{0,20}\b(foto|imagen|qr)\b[^.?!\n]{0,40}\b(pag|abr)\w+|"
    r"\botro navegador\b|\bapunt\w+ [^.?!\n]{0,15}\bcamara\b"
)


def pide_pagar(texto_cliente: str) -> bool:
    p = plano(texto_cliente)
    return (
        len(p) <= 120
        and bool(_PIDE_PAGAR.search(p))
        and not (
            _NO_PIDE_PAGAR.search(p) or re.search(r"\bhasta (?:cuando|que)\b|\bcuanto tiempo\b", p)
        )
    )


def ofrecio_qr(ultimo_mensaje: str) -> bool:
    preguntas = _PREGUNTA.findall(plano(ultimo_mensaje))
    return bool(preguntas and _OFRECE_QR.search(preguntas[-1]))


def pide_algo_mas(texto_cliente: str) -> bool:
    return bool(re.search(r"\d|\b(otr[oa]s?|mas|agreg\w*|dos|tres|pero)\b", plano(texto_cliente)))


def lleva_qr(mensaje: str) -> bool:
    return bool(
        re.search(r"qr de esta imagen|guarde este qr|qr para pagar el pedido", plano(mensaje))
    )


def no_logra_pagar(texto_cliente: str) -> bool:
    p = plano(texto_cliente)
    return bool(_NO_LOGRA_PAGAR.search(p)) and not _YA_PAGO_BLOQ.search(p)


def no_entiende(texto_cliente: str) -> bool:
    return bool(
        re.search(
            r"\bno (le |lo )?(entiendo|entendi)\b|\bque (tengo|hay|debo) que hacer\b|"
            r"\by ahora que\b|\bahora que (hago|ago)\b",
            plano(texto_cliente),
        )
    )


def pregunta_como_pagar(texto_cliente: str) -> bool:
    return bool(re.search(r"\bcomo\b[^\n]{0,20}\bpag\w*|\bcomo uso el qr\b", plano(texto_cliente)))


def no_tiene_qr(texto_cliente: str) -> bool:
    return bool(
        re.search(r"no (tengo|me llego|encuentro|veo)\b[^\n]{0,12}\bqr\b", plano(texto_cliente))
    )


def solo_asiente(texto_cliente: str, ultimo_mensaje: str) -> bool:
    pidio = bool(re.search(r"\bcomprobante\b|\bpag(ar|ue|o)\w*\b", plano(ultimo_mensaje)))
    return pidio and bool(_ASIENTE.search(plano(texto_cliente)))


def dice_que_ya_pago(texto: str) -> bool:
    p = plano(texto)
    return (
        "?" not in p
        and len(p.split()) <= 14
        and bool(_YA_PAGO.search(p))
        and not _AUN_NO_PAGO.search(p)
    )


def pregunta_cuando(texto: str) -> bool:
    p = plano(texto)
    return len(p.split()) <= 12 and bool(_CUANDO.search(p))


def pregunta_por_su_pago(texto_cliente: str) -> bool:
    p = plano(texto_cliente)
    return bool(_ASIENTE.search(p)) or bool(
        re.search(
            r"\bya (le |lo |la |te )?(pague|transferi|deposite|mande|envie)\b|"
            r"\b(donde|cuando|a que hora)\b[^\n]{0,30}"
            r"\b(pedido|envio|delivery|lleg\w*|mand\w*|listo)\b",
            p,
        )
    )


def dice_que_recibio_el_pago(texto: str) -> bool:
    return bool(_DICE_QUE_RECIBIO.search(_PREGUNTA.sub("", plano(texto))))


def explica_mal_el_qr(texto: str) -> bool:
    p = plano(texto)
    return _AYUDA_QR not in p and bool(_EXPLICA_MAL_EL_QR.search(p))


def ya_explico_como_pagar(charla: list[dict[str, str]]) -> bool:
    return any(m["role"] == "assistant" and _AYUDA_QR in plano(m["content"]) for m in charla[-10:])


# --- Trato ---

_NO_VENDER = re.compile(
    r"\b(reclam\w*|reembols\w*|devoluci\w*|devolv\w*|cancel\w*|anul\w*|[e3]st[a4]f[a4]\w*|queja\w*|"
    r"no (me )?(funciona|llega|llego|sirve|deja)|ya pague|comprobante|"
    r"no,? gracias|no (lo |la )?quiero|no me interesa|no me escrib\w*|deje de|dejen de|"
    r"chau|adios|hasta luego)\b|^\W*(no|nada|ningun[oa])\b\W*$"
)
_SE_BAJA = re.compile(
    r"\b(entonces|mejor|ya) (nada|no)\b\W*$|\b(dej[ea]l[oa]|olvid[ea]l[oa])\b( asi| nomas)?\W*$"
)
_NO_ES_RECHAZO = re.compile(
    r"\bsi (?:ya )?no (?:me|la|lo|le)\b|\bno (?:quiero|deseo) (?:que|perder)\b"
)
_DELICADO = re.compile(
    r"\b(fallec\w*|murio|muri[oe]\w*|se nos fue|velorio|luto|duelo|entierro|hospital\w*|"
    r"enferm\w*|cancer|accidente)\b"
)


_ACUSACION_DIRECTA = re.compile(
    r"\b([e3]st[a4]f[a4]\w*|se(a|an) serio\w*|mentiros\w*)\b|"
    r"\b(?:son|eres)\s+(?:unos?\s+)?(?:ladron\w*|estafador\w*|mentiros\w*|rateros?)\b|"
    r"\b(?:los|les|te|lo|la)\s+(?:voy a\s+|vamos a\s+)?denunciar\b|"
    r"\b(?:hacer|hare|poner|pondre)\s+(?:una\s+)?denuncia\b|"
    r"\bes\s+un\s+enga(?:ñ|n)o\b|"
    r"(?<!\bno\s)(?<!\bno me\s)(?<!\bno nos\s)\b(?:me|nos)\s+"
    r"(?:est[aá]n\s+|quieren\s+)?(?:enga(?:ñ|n)(?:ando|aron|o|an)|mint(?:iendo|ieron))\b"
)
# «Me/nos robaron» sin sujeto suele ser un robo ajeno («me robaron la moto»). Solo es reclamo
# contra la tienda si la señala como autora («ustedes», «esta tienda») o reclama su plata/pago.
_ROBO_EN_PRIMERA = re.compile(
    r"\b(?:me|nos)\s+(?:est[aá]n\s+|quieren\s+|van a\s+)?rob(?:ando|aron|o|an)\b"
)
_SUJETO_TIENDA_O_PLATA = re.compile(
    r"\b(ustedes|uds\.?|esta tienda|este negocio|aqui|aca|"
    r"plata|dinero|pago|devuelv\w*|reembols\w*|mi cuenta)\b"
)
# Amenaza legal o acusación de fraude: siempre la ve una persona. Solo lo inequívoco: «soy
# abogado», «mucha demanda» o «detector de fraude» son charla normal.
_AMENAZA_LEGAL = re.compile(
    r"\b(?:mi|mis|nuestro|nuestros)\s+abogad[oa]s?\b|"
    r"\bdemandar(?:los|las|les|e|emos)?\b|\bdenunciar(?:los|las|les|e|emos)\b|"
    r"\b(?:poner|presentar|hacer)(?:les)?\s+una\s+demanda\b|"
    r"\b(?:indecopi|profeco|sernac|defensa\s+(?:del|al)\s+consumidor)\b|"
    r"\b(?:es|son|parece|parecen|fue|cometen|cometieron)\s+(?:un\s+|unos\s+|puro\s+)?"
    r"fraudes?\b|\bfraudulent[oa]s?\b"
)
_PREGUNTA_PRODUCTO = re.compile(
    r"^\W*(?:¿\s*)?(?:tienen|venden|busco|necesito|quiero|hay|maneja[ns]?)\b"
)


def se_siente_estafado(
    texto_cliente: str,
    *,
    nombres_catalogo: set[str] | frozenset[str] = frozenset(),
) -> bool:
    p = plano(texto_cliente)
    if _AMENAZA_LEGAL.search(p):
        return True
    # Negación/advertencia al comprar («no me engañen», «para que no me roben») no acusa.
    limpio = re.sub(r"\bno\s+(?:me|nos)\s+\w+", " ", p)
    m = _ACUSACION_DIRECTA.search(limpio)
    if not m and _ROBO_EN_PRIMERA.search(limpio) and _SUJETO_TIENDA_O_PLATA.search(limpio):
        m = _ROBO_EN_PRIMERA.search(limpio)
    if not m:
        return False
    if _PREGUNTA_PRODUCTO.search(p) and not re.search(
        r"\b([e3]st[a4]f[a4]\w*|denunciar|son unos ladron\w*|ustedes\b.*\brob\w*|"
        r"devuelv\w*\s+mi\s+plata|mi\s+plata\b.*\brob\w*)\b",
        p,
    ):
        return False
    hallado = m.group(0).strip()
    return not any(hallado in nombre for nombre in nombres_catalogo if nombre)


def acepta(texto_cliente: str) -> bool:
    p = plano(texto_cliente).strip()
    if len(p) > 60 or re.search(r"\b(no|nop|nel|pero|todavia)\b", p):
        return False
    return bool(_ACEPTA.search(p))


def acepta_hablar_con_persona(texto_cliente: str, ultimo_mensaje: str) -> bool:
    pregunta = pregunta_final(ultimo_mensaje)
    ofrecio = re.search(r"\bpersona del equipo\b", plano(ultimo_mensaje)) and re.search(
        r"\b(persona|contact\w*|comuni\w*|avis\w*|hablar)\b", pregunta
    )
    return bool(ofrecio) and acepta(texto_cliente)


def pregunta_si_es_persona(texto_cliente: str) -> bool:
    p = plano(texto_cliente)
    return len(p) <= 60 and bool(
        re.search(
            r"\b(eres|es|sos|hablo con|habla) (usted )?(una? |la )?"
            r"(persona|humano|robot|bot|maquina|ia)\b",
            p,
        )
    )


def rechaza_comprar(texto_cliente: str) -> bool:
    p = plano(texto_cliente)
    return (
        len(p) <= 70
        and bool(
            re.search(
                r"\b(no|nada),? gracias\b|\bno (lo |la |las )?(quiero|deseo)\b|"
                r"\bno me (interesa|gusta)\b|^\W*ningun[oa]\W*$",
                p,
            )
        )
        and not _NO_ES_RECHAZO.search(p)
        and not re.search(r"\d|\b(pero|pagar|persona|sino)\b|\bquiero\b.*\bquiero\b", p)
    )


def dice_que_no(texto_cliente: str) -> bool:
    if _NO_ES_RECHAZO.search(plano(texto_cliente)):
        return False
    return bool(_SE_BAJA.search(plano(texto_cliente))) or bool(
        re.search(
            r"\bno,? gracias\b|\bno (lo |la |las )?(quiero|deseo)\b|\bno me (interesa|gusta)\b|"
            r"^\W*(no|nada|ningun[oa])\b\W*((mas|muchas)?\W*gracias\W*)?$",
            plano(texto_cliente),
        )
    )


def toca_vender(texto_cliente: str) -> bool:
    p = plano(texto_cliente)
    return not (_NO_VENDER.search(p) or _SE_BAJA.search(p))


def es_delicado(texto_cliente: str) -> bool:
    return bool(_DELICADO.search(plano(texto_cliente)))
