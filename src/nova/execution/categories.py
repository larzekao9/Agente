"""«¿Qué categorías tienen?»: se contesta por código, con las categorías reales del ARM."""

import re

from nova.execution.commerce_flow import normalize

MENU_TITLE = "Tenemos estas categorías:"
_ITEM_RE = re.compile(r"^(\d{1,2})\. (.+)$", re.M)
_KINDS_RE = re.compile(r"\b(que|cuales) (tipos?|clases?) de (productos|cosas)\b|\brubros?\b")


def asks_categories(text: str) -> bool:
    """Vale aunque llegue en pedazos («cuales / son tu / s cate / gorias»)."""
    said = normalize(text)
    if len(said.split()) > 9:
        return False
    return "categoria" in re.sub(r"[^a-z0-9]", "", said) or bool(_KINDS_RE.search(said))


def category_menu(categories: list[str]) -> str:
    listed = "\n".join(f"{i}. {name}" for i, name in enumerate(categories, start=1))
    return f"{MENU_TITLE}\n{listed}\n¿Cuál quieres ver? Escribe el número o el nombre."


def chosen_category(text: str, last_reply: str) -> str | None:
    """La categoría elegida del menú que acabamos de mostrar, por número o por nombre."""
    if MENU_TITLE not in last_reply:
        return None
    items = {int(n): name.strip() for n, name in _ITEM_RE.findall(last_reply)}
    said = normalize(text).strip(" .!¡¿?")
    if number := re.fullmatch(r"(?:(?:la|el)\s+)?(?:(?:opcion|numero)\s+)?(\d{1,2})", said):
        return items.get(int(number.group(1)))
    named = [name for name in items.values() if normalize(name) in said]
    return max(named, key=len) if named else None
