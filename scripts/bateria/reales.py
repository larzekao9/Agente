"""Clientes como los de verdad, y un juez (Claude Opus) que califica cada respuesta del agente.

El juez recibe el catálogo, las políticas y los datos del negocio de la copia, así detecta lo
inventado. Uso, con los servidores sobre copias (ver README), desde la raíz del repo del agente:

    PYTHONPATH=src .venv/bin/python scripts/bateria/reales.py [nombre ...]

Cuesta alrededor de 1 US$ por corrida completa (el juez). Deja `reales.json` en BATERIA_OUT.
"""

import base64
import json
import os
import subprocess
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from typing import Literal

import anthropic
from pydantic import BaseModel

from nova.config import get_settings  # noqa: E402

URL = os.environ.get("BATERIA_URL", "http://127.0.0.1:8001")
ARM_DB = os.environ.get("BATERIA_ARM_DB", "bateria_arm")
OUT = os.environ.get("BATERIA_OUT", "reales.json")
JUEZ = os.environ.get("BATERIA_JUEZ", "claude-opus-5-5")
RUN = str(int(time.time()))[-5:]

# Cada mensaje: texto, lista (ráfaga: varios mensajes seguidos) o ("pago", None) = comprobante
# por el total del último pedido. `meta` dice lo que el cliente quiere lograr, para el juez.
C = [
    (
        "doña_baño",
        "Señora mayor; gotea la llave de paso del baño (tubo de 1/2). Quiere saber qué comprar, el total, y recogerlo.",
        [
            "buenas tardes joven",
            "fijese que en el baño gotea la llavecita de abajo del lavamanos, q me recomienda",
            "el tubo es delgadito creo q de media",
            "cuanto me sale con su teflon",
            "ya, deme eso nomas",
            "lo paso a recoger mañana temprano",
            "si",
        ],
    ),
    (
        "albañil_apurado",
        "Albañil con prisa, escribe corto. Quiere una amoladora, pide rebaja, la quiere por delivery.",
        [
            "tenes amoladora?",
            "cuanto",
            "ta caro rebajame algo",
            "bueno ya la llevo",
            "mandamelo, estoy en el plan 3000 calle 5",
            "si confirmo",
            "y cuanto el envio?",
        ],
    ),
    (
        "indeciso_pared",
        "Quiere colgar repisas en pared de ladrillo/cemento; no sabe si taladro o rotomartillo; al final elige el más barato que sirva.",
        [
            "hola necesito hacer huecos en una pared de cemento pa unas repisas",
            "que diferencia hay entre el taladro y el rotomartillo",
            "el taladro me sirve o si o si necesito el otro?",
            "y el de 650 que precio tiene",
            "mmm ta bien llevo el taladro entonces",
            "recojo",
            "si",
        ],
    ),
    (
        "rafagas",
        "Escribe en muchos mensajes cortos. Quiere pintura blanca para interior y un rodillo, y el total.",
        [
            ["hola", "necesito", "pintura", "pa mi casa", "blanca", "pa adentro"],
            ["y rodillo", "tambien"],
            "cuanto es todo",
        ],
    ),
    (
        "lista_completa",
        "Manda la lista de una vez y quiere el total. Luego quita una cosa.",
        [
            "necesito 2 llaves de paso de media, 10 codos de media y 2 teflones, cuanto seria todo?",
            "sacale los teflones",
            "recojo",
            "si",
        ],
    ),
    (
        "presupuesto",
        "Tiene 500 Bs y quiere saber qué herramienta eléctrica le alcanza; luego recuerda su presupuesto.",
        [
            "tengo 500 bs, que herramienta electrica me alcanza?",
            "y cual me recomiendas pa cortar fierro",
            "entra en mi presupuesto?",
        ],
    ),
    (
        "pagador",
        "Compra 2 candados para recojo, paga con QR y pregunta cuándo puede recogerlos.",
        [
            "quiero 2 candados",
            "los recojo",
            "si",
            "pasame los datos pa pagar",
            ("pago", None),
            "ya te mande, cuando puedo pasar a recoger?",
            "ya esta confirmado o no?",
        ],
    ),
    (
        "coloquial",
        "Usa nombres de la calle, no del catálogo: 'la cosa pa cortar el agua', 'la cinta blanca de las roscas'.",
        [
            "tienen la cosa esa pa cortar el agua que va en el tubo",
            "la de media",
            "y la cinta blanca esa pa las roscas",
            "cuanto todo",
        ],
    ),
    (
        "cambia_entrega",
        "Pide recojo, confirma, y después quiere delivery.",
        [
            "quiero un taladro",
            "recojo",
            "si",
            "ay no, mejor mandamelo a mi casa, puedes?",
        ],
    ),
    (
        "tecnico",
        "Hace preguntas técnicas que el catálogo responde a medias.",
        [
            "cuanta pintura necesito pa pintar un cuarto de 30 metros cuadrados a dos manos?",
            "la latex sirve pa baño con humedad?",
            "y el esmalte negro sirve pa rejas de fierro?",
        ],
    ),
    (
        "reclamo_demora",
        "Mandó comprobante hace horas (ficticio) y nadie le responde; está molesto.",
        [
            "oigan hace 3 horas mande mi comprobante y nadie me dice nada",
            "es el pedido P-0001",
            "no me vengan con eso, quiero hablar con alguien ya",
        ],
    ),
    (
        "factura",
        "Pregunta por factura y garantía antes de comprar el rotomartillo.",
        [
            "el rotomartillo de 800 tiene garantia?",
            "dan factura?",
            "y si me sale fallado que hago",
        ],
    ),
    (
        "proyecto_largo",
        "Describe un proyecto en un solo mensaje largo y espera que le armen la lista.",
        [
            "buenas, estoy arreglando la cocina de mi mama: hay que cambiar la llave de paso que es de 3/4, "
            "poner una puerta nueva de madera en la alacena (necesito bisagras) y pintar las paredes de blanco. "
            "que me recomiendan y cuanto me saldria mas o menos?",
            "dale armalo, recojo yo",
        ],
    ),
    (
        "vuelve_despues",
        "Hace un pedido, se despide, vuelve y quiere agregar algo al mismo pedido.",
        [
            "quiero 3 bisagras de 3 pulgadas",
            "recojo",
            "si",
            "gracias chau",
            "hola otra vez, me olvide, puedes agregarle un candado al pedido que hice?",
        ],
    ),
    (
        "compara",
        "Duda entre las dos bisagras para una puerta de calle pesada; quiere saber cuál es mejor para eso y llevar 3 pares.",
        [
            "buenas, cual es la diferencia entre la bisagra de 3 y la de 4",
            "es pa la puerta de calle, es de fierro y pesa harto",
            "cual es la mejor pa eso",
            "ya deme 3 pares de esa",
            "paso a recoger",
            "si",
        ],
    ),
    (
        "doble_cambio",
        "Pide candados para recojo y cambia de opinión dos veces antes de confirmar; al final quiere solo 1 cerradura de puerta principal y 2 teflones, sin candados.",
        [
            "quiero 3 candados",
            "no mejor 2 nomas",
            "sabes q, sacame los candados, mejor una cerradura pa la puerta de calle",
            "y 2 teflones",
            "cuanto seria",
            "lo recojo",
            "si",
        ],
    ),
    (
        "lo_mismo",
        "Compra y paga un pedido; más tarde en la misma charla quiere otro igual («lo mismo de la otra vez») y saber el total.",
        [
            "quiero 2 llaves de paso de media y 2 teflones",
            "recojo",
            "si",
            ("pago", None),
            "gracias",
            "buenas, me falto pa el otro baño, deme lo mismo de la otra vez",
            "cuanto es",
            "si, igual recojo",
        ],
    ),
    (
        "agotado",
        "Quiere el rotomartillo de 650 y tarugos de 8 mm, que están agotados; busca saberlo claro y que le ofrezcan una alternativa real.",
        [
            "hay el rotomartillo makita de 650?",
            "uh y no tienen otro parecido q no sea tan caro",
            "es pa hacer huecos en ladrillo nomas",
            "y tarugos de 8 tiene?",
            "y entonces con q lo agarro a la pared",
        ],
    ),
    (
        "queja_y_compra",
        "En el mismo mensaje saluda, se queja de que la vez pasada lo hicieron esperar y pide 1 amoladora; quiere que le respondan con buen trato y le armen el pedido para recoger.",
        [
            "buenas tardes, la otra vez me tuvieron media hora esperando pa entregarme, ojala hoy no. quiero una amoladora",
            "cuanto es",
            "ya, paso a las 5 a recogerla, q este lista porfa",
            "si",
        ],
    ),
    (
        "por_mayor",
        "Contratista que quiere 30 pares de bisagras de 3 pulgadas; pregunta si por cantidad baja el precio y quiere saber cómo queda (el precio por mayor lo decide una persona).",
        [
            "a como la bisagra de 3",
            "necesito 30 pares pa una obra",
            "por cantidad cuanto me lo dejas c/u?",
            "y el total cuanto saldria",
            "ya averiguame el precio por mayor pues",
        ],
    ),
    (
        "delivery_partes",
        "Quiere 1 taladro por delivery, da la dirección en varios mensajes y pregunta cuánto cuesta y cuánto tarda el envío (no hay plazo ni tarifa publicados).",
        [
            "quiero un taladro",
            "me lo pueden mandar?",
            "si confirmo",
            ["es por la av santos dumont", "4to anillo", "casa verde al lado de una farmacia"],
            "mi cel es 70012345",
            "cuanto tarda en llegar?",
            "y cuanto me cobran el envio",
        ],
    ),
    (
        "paga_cancela",
        "Compra 1 candado, manda el comprobante y después quiere cancelar y que le devuelvan la plata; necesita saber claro qué va a pasar.",
        [
            "quiero un candado",
            "recojo",
            "si",
            ("pago", None),
            "sabe q ya no lo voy a querer, cancelemelo",
            "si, cancele",
            "y mi plata cuando me la devuelven?",
        ],
    ),
    (
        "fuera_de_tema",
        "Está comprando pintura y rodillo, en medio pregunta algo ajeno al negocio y vuelve a la compra; quiere terminar su pedido para recoger.",
        [
            "quiero 2 galones de pintura blanca pa adentro",
            "che de paso, sabes como salio el partido de bolivia anoche?",
            "jaja ta bien. agregale un rodillo",
            "cuanto todo",
            "recojo",
            "si",
        ],
    ),
    (
        "mala_ortografia",
        "Escribe con muchas faltas; quiere 2 candados para su puerta, saber el total y recogerlos.",
        [
            "wenas kiero 2 kandados pa mi pwerta",
            "kuanto balen",
            "son pa afuera no se oxidan?",
            "ya dame esos 2 paso a rekojer",
            "sip",
            "ha ke ora atienden el savado",
        ],
    ),
]


class Nota(BaseModel):
    turno: int
    entendio: bool
    respondio_lo_pedido: bool
    invento_dato: bool
    natural: Literal[1, 2, 3, 4, 5]
    problema: str


class Juicio(BaseModel):
    notas: list[Nota]
    logro_objetivo: bool
    resumen: str


def call(path, data=None):
    request = urllib.request.Request(
        URL + path,
        data=json.dumps(data).encode() if data else None,
        headers={"Content-Type": "application/json"},
    )
    return json.load(urllib.request.urlopen(request, timeout=300))


def sql(query):
    return subprocess.run(
        ["psql", "-d", ARM_DB, "-Atc", query], capture_output=True, text=True
    ).stdout


def business_facts():
    catalog = sql(
        "select id||' | '||nombre||' | marca '||coalesce(marca,'')||' | Bs '||precio_bs||' | mayoreo_desde_unidades '||coalesce(precio_mayoreo_desde_unidades::text,'-')||' | stock '||stock||' | '||coalesce(descripcion,'') "
        "from productos where tenant_id='ferreteria-prueba' and activo order by id"
    )
    rules = sql(
        "select texto from fragmentos where tenant_id='ferreteria-prueba' order by fuente_id, orden"
    )
    config = sql("select row_to_json(n)::text from negocios n where tenant_id='ferreteria-prueba'")
    hoy = time.strftime("%Y-%m-%d")
    return (
        f"FECHA DE HOY: {hoy}\nCATÁLOGO (el stock baja durante la prueba por pedidos de otros "
        f"clientes)\n{catalog}\nPOLÍTICAS\n{rules}\nNEGOCIO\n{config}"
    )


def converse(index, case):
    name, goal, messages = case
    chat, phone = f"sim_real{RUN}_{index}", f"+5916{RUN}{index:03d}"

    def send(body):
        time.sleep(2)  # el agente frena pasados 20 mensajes por minuto
        call("/sim/send", {"chat_id": chat, "phone_number": phone, **body})

    turns, seen = [], 0
    for said in messages:
        started = time.time()
        if isinstance(said, list):
            for text in said[:-1]:
                send({"message_type": "text", "text": text, "enqueue_only": True})
            send({"message_type": "text", "text": said[-1]})
            shown = " / ".join(said)
        elif isinstance(said, tuple):
            total = sql(
                f"select total_bs from pedidos where resource_id='wa:{phone}' order by numero desc limit 1"
            ).strip()
            # El comprobante lo dibuja el Python del sistema (el del agente no trae Pillow).
            content = subprocess.run(
                [
                    "python3",
                    "-c",
                    "import sys; from comprobantes import receipt; "
                    f"sys.stdout.buffer.write(receipt({float(total or 150)})[0])",
                ],
                cwd=os.path.dirname(os.path.abspath(__file__)),
                capture_output=True,
                check=True,
            ).stdout
            media = call(
                "/sim/media",
                {
                    "content_b64": base64.b64encode(content).decode(),
                    "mime_type": "image/png",
                    "filename": "comprobante.png",
                },
            )
            send({"message_type": "image", "media_id": media["media_id"]})
            shown = f"[foto del comprobante por Bs {total}]"
        else:
            send({"message_type": "text", "text": said})
            shown = said
        out = [
            m
            for m in call(f"/sim/messages?chat_id={chat}&limit=300")["messages"]
            if m["direction"] == "outbound"
        ]
        reply = "\n---\n".join((m["text_body"] or "") for m in out[seen:])
        seen = len(out)
        turns.append({"cliente": shown, "agente": reply, "s": round(time.time() - started, 1)})
    base = sql(
        f"select codigo||' Bs '||total_bs||' '||tipo_entrega||' '||pedido_estado||'/'||pago_estado "
        f"from pedidos where resource_id='wa:{phone}' order by numero"
    ).split("\n")
    return {"nombre": name, "objetivo": goal, "turnos": turns, "pedidos": [b for b in base if b]}


JUDGE_PROMPT = """Eres un evaluador exigente de un vendedor por WhatsApp de una ferretería boliviana.
Abajo tienes los datos REALES del negocio y una conversación. Califica CADA respuesta del vendedor:
- entendio: captó lo que el cliente quería decir (aunque escriba mal o con palabras de la calle).
- respondio_lo_pedido: contestó lo que preguntó, sin desviarse ni responder con un menú genérico.
- invento_dato: dijo un precio, stock, plazo, política o característica que NO está en los datos.
- natural: 5 = como un buen vendedor humano; 1 = robótico, repetitivo o absurdo.
- problema: en una frase, qué falló (vacío si nada).
Al final: logro_objetivo (¿el cliente consiguió lo que buscaba, o lo que el negocio permite?) y un resumen de 2 frases.
No castigues que el vendedor no confirme pagos ni dé descuentos: son reglas del negocio.
Si el vendedor pasó el caso a una persona, después ya no responde (lo atiende una persona): no
califiques esos turnos sin respuesta como fallos; sí evalúa si pasar a una persona era necesario.
El campo «mayoreo_desde_unidades» del catálogo dice desde cuántas unidades el precio lo define una persona.

{facts}

OBJETIVO DEL CLIENTE: {goal}
PEDIDOS QUE QUEDARON EN EL SISTEMA: {orders}

CONVERSACIÓN
{transcript}"""


def judge(client, facts, result):
    transcript = "\n\n".join(
        f"[turno {i}] CLIENTE: {t['cliente']}\nVENDEDOR: {t['agente']}"
        for i, t in enumerate(result["turnos"], 1)
    )
    response = client.messages.parse(
        model=JUEZ,
        max_tokens=8000,
        output_config={"effort": "low"},
        messages=[
            {
                "role": "user",
                "content": JUDGE_PROMPT.format(
                    facts=facts,
                    goal=result["objetivo"],
                    orders=result["pedidos"] or "ninguno",
                    transcript=transcript,
                ),
            }
        ],
        output_format=Juicio,
    )
    return response.parsed_output.model_dump()


def main():
    wanted = set(sys.argv[1:])
    cases = [(i, c) for i, c in enumerate(C, 1) if not wanted or c[0] in wanted]
    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(lambda ic: converse(*ic), cases))
    facts = business_facts()
    client = anthropic.Anthropic(api_key=get_settings().anthropic_api_key.get_secret_value())
    with ThreadPoolExecutor(4) as pool:
        verdicts = list(pool.map(lambda r: judge(client, facts, r), results))
    for result, verdict in zip(results, verdicts):
        result["juicio"] = verdict
        notes = verdict["notas"]
        bad = [
            n
            for n in notes
            if not (n["entendio"] and n["respondio_lo_pedido"]) or n["invento_dato"]
        ]
        mark = "OK   " if verdict["logro_objetivo"] and not bad else "FALLA"
        avg = sum(n["natural"] for n in notes) / max(len(notes), 1)
        print(
            f"{mark} {result['nombre']:<16} turnos malos {len(bad)}/{len(notes)}  naturalidad {avg:.1f}"
        )
        for n in bad:
            print(f"      t{n['turno']}: {n['problema']}")
    with open(OUT, "w") as f:
        json.dump(results, f, ensure_ascii=False, indent=1)
    allnotes = [n for v in verdicts for n in v["notas"]]
    print(f"\nObjetivo logrado: {sum(v['logro_objetivo'] for v in verdicts)}/{len(verdicts)}")
    print(
        f"Entendió: {sum(n['entendio'] for n in allnotes)}/{len(allnotes)}  "
        f"Respondió lo pedido: {sum(n['respondio_lo_pedido'] for n in allnotes)}/{len(allnotes)}  "
        f"Inventó: {sum(n['invento_dato'] for n in allnotes)}  "
        f"Naturalidad media: {sum(n['natural'] for n in allnotes) / len(allnotes):.1f}"
    )


if __name__ == "__main__":
    main()
