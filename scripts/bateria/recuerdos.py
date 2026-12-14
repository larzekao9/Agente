"""Prueba la búsqueda en la conversación (RAG): qué recuerda el agente de lo hablado antes.

Uso: con los dos servidores sobre copias (ver README), `python3 scripts/bateria/recuerdos.py`.
Por cada pregunta dice qué contestó; abajo, qué fragmentos encontraron los vectores.
"""

import json
import os
import subprocess
import time
import unicodedata
import urllib.request

URL = os.environ.get("BATERIA_URL", "http://127.0.0.1:8001")
DB = os.environ.get("BATERIA_WA_DB", "bateria_wa")
RUN = str(int(time.time()))[-5:]

CONTADO = [
    "hola, soy Ramiro",
    "estoy pintando el cuarto de mi hija, la pared es color celeste",
    "tambien tengo una fuga en la cocina, el tubo es de 3/4",
    "mi presupuesto para todo es de 500 bolivianos",
    "solo puedo pasar a recoger el sabado en la mañana",
    "la puerta de mi taller es de madera muy pesada",
]
# Charla de por medio, para que lo contado salga de «lo último».
RELLENO = [
    "a que hora atienden?",
    "donde quedan?",
    "que politicas tienen?",
    "como puedo pagar?",
    "hacen delivery?",
    "que tienen de tornilleria?",
    "que tienen de cerraduras?",
    "gracias",
]
# (pregunta, lo que debe aparecer en la respuesta)
PREGUNTAS = [
    ("como me llamo?", "ramiro"),
    ("de que color te dije que era la pared?", "celeste"),
    ("y para que cuarto era la pintura?", "hija"),
    ("te acuerdas de que medida era mi tubo?", "3/4"),
    ("cuanto dije que tenia para gastar?", "500"),
    ("que dia puedo ir a recoger, segun lo que te conte?", "sabado"),
    ("de que material es la puerta de mi taller?", "madera"),
    ("con lo que te conte de la cocina, que llave me sirve?", "3/4"),
]


def call(path, data=None):
    request = urllib.request.Request(
        URL + path,
        data=json.dumps(data).encode() if data else None,
        headers={"Content-Type": "application/json"},
    )
    return json.load(urllib.request.urlopen(request, timeout=200))


def say(chat, phone, text):
    time.sleep(3.2)  # el agente frena pasados 20 mensajes por minuto
    call("/sim/send", {"chat_id": chat, "phone_number": phone, "message_type": "text", "text": text})
    messages = call(f"/sim/messages?chat_id={chat}&limit=200")["messages"]
    replies = [m["text_body"] for m in messages if m["direction"] == "outbound"]
    return (replies[-1] or "").replace("\n", " ")


def plain(text):
    return unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().lower()


def ask(chat, phone, question, expected, forbidden=False):
    reply = say(chat, phone, question)
    found = expected in plain(reply)
    good = not found if forbidden else found
    print(f"{'OK   ' if good else 'FALLA'} {question}\n      -> {reply[:260]}")
    return good


def client(n):
    return f"sim_rec{RUN}_{n}", f"+5913{RUN}{n:03d}"


def main():
    chat, phone = client(1)
    for text in CONTADO + RELLENO:
        say(chat, phone, text)

    print("\n== El mismo cliente pregunta por lo que contó")
    results = [ask(chat, phone, q, e) for q, e in PREGUNTAS]
    print(f"-- recordó {sum(results)}/{len(results)}")

    print("\n== Otro cliente pregunta lo mismo (no debe saber nada del primero)")
    other = client(2)
    say(*other, "hola")
    leaks = [ask(*other, q, e, forbidden=True) for q, e in PREGUNTAS[:5]]
    print(f"-- sin fugas {sum(leaks)}/{len(leaks)}")

    print("\n== Después de «borra mis datos»")
    say(chat, phone, "borra mis datos")
    print("  ", say(chat, phone, "confirmo borrar mis datos")[:200])
    gone = [ask(chat, phone, q, e, forbidden=True) for q, e in PREGUNTAS[:5]]
    print(f"-- olvidó {sum(gone)}/{len(gone)}")

    query = (
        "select role, left(replace(content, chr(10), ' '), 70) from conversation_vectors "
        f"where customer_id in (select customer_id from conversations where external_conversation_id like 'sim_rec{RUN}%') "
        "and role='user' order by said_at"
    )
    print("\n== Fragmentos guardados del cliente")
    subprocess.run(["psql", "-d", DB, "-Atc", query], check=False)
    print("chats:", client(1)[0], client(2)[0])


if __name__ == "__main__":
    main()
