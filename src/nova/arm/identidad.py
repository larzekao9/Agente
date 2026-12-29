"""Identificador del cliente ante el ARM."""

from __future__ import annotations

import re


def build_resource_id(
    *, phone_number: str | None, business_scoped_user_id: str | None = None
) -> str:
    """Identificador del cliente ante el ARM: su teléfono (llave natural entre sistemas, D6)."""
    if phone_number:
        digitos = re.sub(r"\D", "", phone_number)
        if digitos:
            return f"wa:+{digitos}"
    if business_scoped_user_id:
        return f"bsuid:{business_scoped_user_id}"
    raise ValueError("Se necesita teléfono o BSUID para identificar al cliente ante el ARM")
