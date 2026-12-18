"""Sesión del simulador de chat: con qué negocio del ARM y con qué teléfono se conversa.

Es una herramienta de desarrollo de una sola persona, así que el estado vive en memoria del proceso.
Las claves de API del ARM (una por negocio) nunca se guardan en disco ni se devuelven al navegador.
"""

import re
from dataclasses import dataclass

from nova.config import Settings

_PHONE_RE = re.compile(r"^\+?[0-9]{7,15}$")
_TENANT_RE = re.compile(r"^[A-Za-z0-9_-]{1,100}$")


@dataclass(frozen=True)
class SimSession:
    """Negocio y teléfono elegidos al entrar al chat."""

    tenant_id: str
    tenant_name: str
    phone_number: str

    @property
    def chat_id(self) -> str:
        """Identificador estable del chat de este teléfono (el negocio ya separa los chats)."""
        digits = re.sub(r"\D", "", self.phone_number)
        return f"sim_{digits}"


class _State:
    session: SimSession | None = None
    api_keys: dict[str, str] = {}


_state = _State()


def normalize_phone(raw: str) -> str:
    """Valida y normaliza un teléfono a formato +dígitos. Lanza ValueError si no es válido."""
    cleaned = re.sub(r"[\s().-]", "", raw.strip())
    if not _PHONE_RE.match(cleaned):
        raise ValueError("Teléfono inválido: usa de 7 a 15 dígitos, con o sin +")
    return cleaned if cleaned.startswith("+") else f"+{cleaned}"


def is_valid_tenant_id(tenant_id: str) -> bool:
    return bool(_TENANT_RE.match(tenant_id))


def get_session() -> SimSession | None:
    return _state.session


def set_session(session: SimSession, api_key: str) -> None:
    _state.session = session
    _state.api_keys[session.tenant_id] = api_key


def clear_session() -> None:
    _state.session = None


def reset_all() -> None:
    """Olvida sesión y claves (usado por las pruebas)."""
    _state.session = None
    _state.api_keys.clear()


def active_tenant(settings: Settings) -> str:
    """Negocio activo: el de la sesión o, sin sesión, el configurado por defecto."""
    return _state.session.tenant_id if _state.session else settings.nova_default_tenant_id


def api_key_for(tenant_id: str, settings: Settings) -> str:
    """Clave del ARM del negocio: la emitida para la sesión o, si no hay, la global."""
    if not settings.arm_enabled:
        return ""
    key = _state.api_keys.get(tenant_id)
    if key:
        return key
    if tenant_id == settings.nova_default_tenant_id:
        return settings.arm_api_key.get_secret_value()
    return ""
