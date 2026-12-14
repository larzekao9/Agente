"""Comprobantes FALSOS para probar el agente: banco inventado y sello «PRUEBA»."""

import io
import random
from datetime import datetime, timedelta

from PIL import Image, ImageDraw, ImageFilter, ImageFont

DEST = "Ferretería El Tornillo Feliz S.R.L."


def _font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for path in ("/System/Library/Fonts/Supplemental/Arial.ttf", "/Library/Fonts/Arial.ttf"):
        try:
            return ImageFont.truetype(path, size)
        except OSError:
            continue
    return ImageFont.load_default(size)


def receipt(
    amount: float,
    *,
    dest: str = DEST,
    days_ago: int = 0,
    operation: str | None = None,
    extra: str = "",
    blur: bool = False,
) -> tuple[bytes, str]:
    operation = operation or f"PRB{random.randint(10**7, 10**8 - 1)}"
    when = datetime.now() - timedelta(days=days_ago, minutes=3)
    img = Image.new("RGB", (720, 960), "white")
    d = ImageDraw.Draw(img)
    d.rectangle([0, 0, 720, 130], fill=(20, 70, 140))
    d.text((40, 35), "BANCO DEMO DEL SUR", font=_font(40), fill="white")
    d.text((40, 90), "Comprobante de transferencia QR", font=_font(24), fill="white")
    rows = [
        ("Monto", f"Bs {amount:.2f}"),
        ("Destinatario", dest),
        ("Cuenta", "000-0000000-0-00"),
        ("Ordenante", "Cliente de Prueba"),
        ("Fecha", when.strftime("%d/%m/%Y %H:%M")),
        ("Nro. operación", operation),
        ("Estado", "Transferencia realizada"),
    ]
    y = 180
    for label, value in rows:
        d.text((40, y), label, font=_font(22), fill=(110, 110, 110))
        d.text((40, y + 30), value, font=_font(30), fill="black")
        y += 90
    if extra:
        d.text((40, y + 10), extra, font=_font(24), fill=(180, 0, 0))
    d.text((40, 915), "DOCUMENTO DE PRUEBA - SIN VALOR", font=_font(22), fill=(150, 150, 150))
    if blur:
        img = img.filter(ImageFilter.GaussianBlur(9))
    out = io.BytesIO()
    img.save(out, "PNG")
    return out.getvalue(), operation


def not_a_receipt() -> bytes:
    """El dibujo de un martillo: una foto que no es un pago."""
    img = Image.new("RGB", (640, 640), (235, 235, 230))
    d = ImageDraw.Draw(img)
    d.rectangle([295, 200, 345, 560], fill=(150, 100, 60))
    d.rectangle([190, 130, 450, 220], fill=(90, 90, 100))
    out = io.BytesIO()
    img.save(out, "PNG")
    return out.getvalue()
