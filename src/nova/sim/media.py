"""Gestión local de adjuntos y galería de stickers para el simulador (/sim/media)."""

import base64
import json
import os
import re
import uuid
from pathlib import Path
from typing import Literal

from pydantic import BaseModel

SIM_MAX_IMAGE_BYTES = 5 * 1024 * 1024  # 5 MB (§3.2)
SIM_MAX_DOCUMENT_BYTES = 100 * 1024 * 1024  # 100 MB (§3.2)
SIM_MAX_AUDIO_BYTES = 16 * 1024 * 1024  # 16 MB
SIM_MAX_STICKER_BYTES = 1 * 1024 * 1024  # 1 MB

SimMediaKind = Literal["image", "document", "audio", "sticker"]

_MIME_TO_KIND: dict[str, SimMediaKind] = {
    "image/jpeg": "image",
    "image/png": "image",
    "image/webp": "image",
    "application/pdf": "document",
    "audio/ogg": "audio",
    "audio/mpeg": "audio",
    "audio/mp4": "audio",
    "audio/webm": "audio",
}

# Mini WebP válido 1x1 lossless para galería local de stickers sin archivos externos
_MINIMAL_WEBP_BYTES = base64.b64decode("UklGRhoAAABXRUJQVlA4TA0AAAAvAAAAEAcQERGIiP4HAA==")

STICKER_GALLERY: dict[str, dict[str, str]] = {
    "ok": {"id": "ok", "label": "👍 Todo bien", "emoji": "👍"},
    "pago": {"id": "pago", "label": "💸 Pago enviado", "emoji": "💸"},
    "gracias": {"id": "gracias", "label": "🙌 Gracias", "emoji": "🙌"},
    "pedido": {"id": "pedido", "label": "📦 Mi pedido", "emoji": "📦"},
}


class SimMediaValidationError(ValueError):
    """Error cuando un archivo subido al simulador supera límites o tipo permitido."""


class SimStoredMedia(BaseModel):
    """Metadatos de un adjunto temporal subido desde la barra del simulador."""

    media_id: str
    kind: SimMediaKind
    mime_type: str
    size_bytes: int
    filename: str


def _max_bytes_for_kind(kind: SimMediaKind) -> int:
    if kind == "image":
        return SIM_MAX_IMAGE_BYTES
    if kind == "document":
        return SIM_MAX_DOCUMENT_BYTES
    if kind == "sticker":
        return SIM_MAX_STICKER_BYTES
    return SIM_MAX_AUDIO_BYTES


class SimMediaStore:
    """Almacén local de desarrollo para adjuntos servidos por GET /sim/media/{id}."""

    def __init__(self, base_dir: str | Path = "./storage/sim_media") -> None:
        self._base_dir = Path(base_dir).resolve()
        self._base_dir.mkdir(parents=True, exist_ok=True)

    def save(
        self,
        *,
        content: bytes,
        mime_type: str,
        filename: str | None = None,
        as_sticker: bool = False,
    ) -> SimStoredMedia:
        norm_mime = mime_type.split(";")[0].strip().lower()
        if norm_mime not in _MIME_TO_KIND:
            raise SimMediaValidationError(
                f"Tipo de archivo no soportado por Nova: '{norm_mime}'. "
                "Permitidos: JPEG, PNG, WebP, PDF y audio (OGG/MP3/MP4/WebM)."
            )

        kind: SimMediaKind = (
            "sticker" if (as_sticker and norm_mime == "image/webp") else _MIME_TO_KIND[norm_mime]
        )
        if as_sticker and norm_mime != "image/webp":
            raise SimMediaValidationError("Los stickers deben ser formato image/webp")

        size = len(content)
        if size == 0:
            raise SimMediaValidationError("El archivo está vacío")

        limit = _max_bytes_for_kind(kind)
        if size > limit:
            limit_mb = limit // (1024 * 1024)
            raise SimMediaValidationError(
                f"El archivo ({kind}) supera el límite de {limit_mb} MB ({size} bytes)"
            )

        media_id = f"smedia_{uuid.uuid4().hex[:16]}"
        safe_name = re.sub(r"[^a-zA-Z0-9._-]", "_", (filename or f"{media_id}.bin"))[:80]

        bin_path = self._base_dir / f"{media_id}.bin"
        meta_path = self._base_dir / f"{media_id}.json"

        record = SimStoredMedia(
            media_id=media_id,
            kind=kind,
            mime_type=norm_mime,
            size_bytes=size,
            filename=safe_name,
        )
        bin_path.write_bytes(content)
        os.chmod(bin_path, 0o600)
        meta_path.write_text(record.model_dump_json(), encoding="utf-8")
        return record

    def load(self, media_id: str) -> tuple[SimStoredMedia, bytes]:
        if not re.fullmatch(r"smedia_[a-f0-9]{16}", media_id):
            raise FileNotFoundError(media_id)
        meta_path = self._base_dir / f"{media_id}.json"
        bin_path = self._base_dir / f"{media_id}.bin"
        if not meta_path.exists() or not bin_path.exists():
            raise FileNotFoundError(media_id)
        meta = SimStoredMedia.model_validate(json.loads(meta_path.read_text(encoding="utf-8")))
        return (meta, bin_path.read_bytes())


def get_builtin_sticker_bytes(sticker_id: str) -> bytes:
    """Devuelve bytes WebP válidos para un sticker de la galería integrada."""
    if sticker_id not in STICKER_GALLERY:
        raise KeyError(sticker_id)
    return _MINIMAL_WEBP_BYTES
