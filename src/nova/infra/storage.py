"""Capa 6: Almacenamiento privado de comprobantes y medios (D5)."""

import hashlib
import os
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol

import httpx
from pydantic import BaseModel

from nova.config import Settings, get_settings

ALLOWED_MEDIA_MIME_TYPES: frozenset[str] = frozenset(
    {
        "image/jpeg",
        "image/png",
        "image/webp",
        "application/pdf",
        "audio/ogg",
        "audio/mpeg",
        "audio/mp4",
        "audio/webm",
    }
)
MAX_MEDIA_SIZE_BYTES = 10 * 1024 * 1024  # 10 MB

_MIME_TO_EXT: dict[str, str] = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "application/pdf": ".pdf",
    "audio/ogg": ".ogg",
    "audio/mpeg": ".mp3",
    "audio/mp4": ".m4a",
    "audio/webm": ".webm",
}


class MediaValidationError(ValueError):
    """Error cuando un archivo no cumple las reglas de tipo o tamaño."""


class StoredMedia(BaseModel):
    """Metadatos de un archivo almacenado de forma privada."""

    storage_backend: str
    storage_key: str
    mime_type: str
    size_bytes: int
    sha256_hex: str
    original_filename: str | None = None


class StorageBackend(Protocol):
    """Interfaz para almacenamiento privado (local en dev, S3/Blob privado en prod)."""

    def save_bytes(
        self,
        *,
        tenant_id: str,
        content: bytes,
        mime_type: str,
        original_filename: str | None = None,
    ) -> StoredMedia:
        """Valida y guarda bytes de forma privada."""
        ...

    def read_bytes(self, storage_key: str) -> bytes:
        """Lee bytes desde el almacenamiento privado."""
        ...


def _sanitize_filename(filename: str | None, mime_type: str) -> str:
    ext = _MIME_TO_EXT.get(mime_type, ".bin")
    if not filename:
        return f"media{ext}"
    clean = re.sub(r"[^a-zA-Z0-9._-]", "_", Path(filename).name)[:64]
    if not clean or clean in {".", ".."}:
        return f"media{ext}"
    return clean


class LocalPrivateStorage:
    """Almacenamiento privado en disco local con permisos restringidos (0600)."""

    def __init__(self, base_dir: str | Path) -> None:
        self._base_dir = Path(base_dir).resolve()
        self._base_dir.mkdir(parents=True, exist_ok=True)

    def save_bytes(
        self,
        *,
        tenant_id: str,
        content: bytes,
        mime_type: str,
        original_filename: str | None = None,
    ) -> StoredMedia:
        normalized_mime = mime_type.split(";")[0].strip().lower()
        if normalized_mime not in ALLOWED_MEDIA_MIME_TYPES:
            raise MediaValidationError(f"Tipo de archivo no permitido: {normalized_mime}")

        size_bytes = len(content)
        if size_bytes == 0:
            raise MediaValidationError("El archivo está vacío")
        if size_bytes > MAX_MEDIA_SIZE_BYTES:
            raise MediaValidationError(
                f"Archivo excede el límite permitido ({MAX_MEDIA_SIZE_BYTES} bytes)"
            )

        sha256_hex = hashlib.sha256(content).hexdigest()
        date_prefix = datetime.now(UTC).strftime("%Y/%m/%d")
        safe_tenant = re.sub(r"[^a-zA-Z0-9_-]", "_", tenant_id)
        safe_name = _sanitize_filename(original_filename, normalized_mime)

        rel_key = f"{safe_tenant}/{date_prefix}/{sha256_hex[:16]}_{safe_name}"
        target_path = (self._base_dir / rel_key).resolve()
        if not str(target_path).startswith(str(self._base_dir)):
            raise MediaValidationError("Ruta de almacenamiento inválida")

        target_path.parent.mkdir(parents=True, exist_ok=True)
        target_path.write_bytes(content)
        os.chmod(target_path, 0o600)

        return StoredMedia(
            storage_backend="local",
            storage_key=rel_key,
            mime_type=normalized_mime,
            size_bytes=size_bytes,
            sha256_hex=sha256_hex,
            original_filename=original_filename,
        )

    def read_bytes(self, storage_key: str) -> bytes:
        target_path = (self._base_dir / storage_key).resolve()
        if not str(target_path).startswith(str(self._base_dir)):
            raise MediaValidationError("Ruta de almacenamiento inválida")
        return target_path.read_bytes()


def get_storage_backend(settings: Settings | None = None) -> StorageBackend:
    """Factory de almacenamiento privado según configuración."""
    cfg = settings or get_settings()
    if cfg.storage_backend == "local":
        return LocalPrivateStorage(cfg.storage_local_dir)
    raise NotImplementedError(f"Storage backend no implementado aún: {cfg.storage_backend}")


async def download_and_store_media(
    *,
    url: str,
    tenant_id: str,
    storage: StorageBackend,
    expected_mime_type: str | None = None,
    original_filename: str | None = None,
    api_key: str | None = None,
    client: httpx.AsyncClient | None = None,
) -> StoredMedia:
    """Descarga un medio entrante desde Kapso y lo persiste en almacenamiento privado."""
    headers: dict[str, str] = {}
    if api_key:
        headers["X-API-Key"] = api_key

    owns_client = client is None
    http_client = client or httpx.AsyncClient(timeout=30.0, follow_redirects=True)
    try:
        response = await http_client.get(url, headers=headers)
        response.raise_for_status()
        content = response.content
        header_mime = response.headers.get("content-type")
        mime_type = expected_mime_type or header_mime or "application/octet-stream"
    finally:
        if owns_client:
            await http_client.aclose()

    return storage.save_bytes(
        tenant_id=tenant_id,
        content=content,
        mime_type=mime_type,
        original_filename=original_filename,
    )
