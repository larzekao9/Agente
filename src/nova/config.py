"""Configuración tipada y gestión de secretos para Nova."""

from functools import lru_cache
from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Configuración cargada desde variables de entorno y archivo .env."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Entorno general
    nova_env: Literal["development", "staging", "production"] = "development"
    nova_log_level: str = "INFO"
    nova_default_tenant_id: str = "default"
    nova_degradation_mode: str = "normal"

    # Versioned AES-256-GCM keys outside PostgreSQL. JSON: {"v1": "<64 hex digits>"}.
    operation_keys: SecretStr = SecretStr("")
    operation_active_key: SecretStr = SecretStr("")

    # PostgreSQL + pgvector
    database_url: str = "postgresql://larzekao@localhost:5432/nova_whatsapp"
    database_test_url: str = "postgresql://larzekao@localhost:5432/nova_whatsapp_test"

    # Gateway de modelos (D3)
    model_provider: Literal["ollama", "hosted", "responses"] = "ollama"
    ollama_base_url: str = "http://localhost:11434"
    ollama_chat_model: str = "qwen3:8b"
    ollama_fallback_model: str = "llama3.2:latest"
    ollama_router_model: str = "llama3.2:latest"
    ollama_vision_model: str = "qwen2.5vl:7b"
    ollama_embedding_model: str = "bge-m3"
    ollama_embedding_dim: int = Field(default=1024, gt=0)
    ollama_num_ctx: int = Field(default=8192, ge=2048)
    ollama_keep_alive: str = "15m"
    ollama_timeout_seconds: float = Field(default=30.0, gt=0.0)

    # Modelo en la nube (MODEL_PROVIDER=hosted): cualquier API compatible con OpenAI
    hosted_base_url: str = ""
    hosted_api_key: SecretStr = SecretStr("")
    hosted_model: str = ""
    # Opcional: uno más barato para lo simple. Vacío = el mismo.
    hosted_router_model: str = ""
    # Protocolo Responses API; vacío en respaldo = no hay respaldo automático.
    hosted_fallback_model: str = ""
    hosted_vision_model: str = ""
    hosted_timeout_seconds: float = Field(default=30.0, gt=0.0)

    @property
    def semantic_memory_enabled(self) -> bool:
        """No mezclar vectores antiguos ni llamar a Ollama en modo responses."""
        return self.model_provider != "responses"

    # Canal WhatsApp (Kapso) - Fase 1
    kapso_api_base_url: str = "https://api.kapso.ai"
    kapso_api_key: SecretStr = SecretStr("")
    kapso_webhook_secret: SecretStr = SecretStr("")
    kapso_phone_number_id: str = ""
    # Varios negocios: un JSON por número de WhatsApp (ver `channel/tenants.py`).
    # El modelo decide cada turno; en False se usan las reglas (para comparar).
    nova_model_brain: bool = True
    nova_whatsapp_numbers: SecretStr = SecretStr("")

    # Entrada: se espera a que el cliente termine de escribir antes de contestar.
    message_wait_seconds: float = Field(default=6.0, ge=0.0, le=60.0)
    message_wait_max_seconds: float = Field(default=30.0, ge=0.0, le=120.0)
    # Modelo de whisper.cpp para notas de voz sin transcripción. Vacío = no transcribir.
    whisper_model: str = ""

    # Almacenamiento privado de comprobantes (D5)
    storage_backend: Literal["local", "s3"] = "local"
    storage_local_dir: str = "./storage/receipts"

    # Integración HTTP con el ARM (Fase 2)
    arm_enabled: bool = True
    arm_api_base_url: str = "http://localhost:3000"
    arm_api_key: SecretStr = SecretStr("")
    arm_timeout_seconds: float = Field(default=10.0, gt=0.0)
    # Caché de consultas al ARM (0 la apaga). El catálogo lleva precio y stock: poco tiempo.
    arm_cache_catalog_seconds: float = Field(default=120.0, ge=0.0)
    arm_cache_info_seconds: float = Field(default=900.0, ge=0.0)
    # Días que se guardan recuerdos, resúmenes, temas y fragmentos (0 = sin vencimiento).
    memory_retention_days: int = Field(default=90, ge=0)
    # Mensajes que se atienden de un mismo cliente (0 = sin freno).
    customer_messages_per_minute: int = Field(default=20, ge=0)
    customer_messages_per_hour: int = Field(default=150, ge=0)
    # Cada cuántos segundos se vacía la cola de salida (0 = apagado; sin valor: solo en producción).
    outbox_worker_seconds: int | None = Field(default=None, ge=0)
    # Plazo del turno del agente en segundos (0 = sin plazo).
    turn_timeout_seconds: float = Field(default=45.0, ge=0.0)
    # Contacto del negocio que se ofrece si el cliente pide una persona y no hay destino humano
    # configurado (Agente #10). Vacío = no se ofrece ninguno.
    human_contact: str = ""
    # Inbox durable (Agente #9). Cada cuántos segundos busca pendientes el worker
    # (0 = apagado; sin valor: solo fuera de desarrollo, donde el simulador decide).
    inbox_worker_seconds: int | None = Field(default=None, ge=0)
    inbox_worker_concurrency: int = Field(default=4, ge=1, le=32)
    # Intentos por mensaje antes de darlo por fallido y pasar la conversación a una persona.
    inbox_max_attempts: int = Field(default=5, ge=1, le=20)
    # Publicación por etapas (ADR-004): separa I/O externo de la transacción de publicación.
    # Por defecto activa; poner en False solo para rollback controlado al modo legado.
    staged_turn_runtime: bool = True
    # Margen sobre el plazo del turno: pasado esto, el turno se corta y el lease vence.
    inbox_lease_margin_seconds: float = Field(default=60.0, ge=5.0)
    # Un envío en curso más viejo que esto quedó a medias: se marca dudoso y no se reenvía.
    outbox_sending_stale_seconds: int = Field(default=300, ge=30)
    arm_read_retries: int = Field(default=2, ge=0, le=5)
    # Token de las rutas de desarrollo del ARM (/api/dev/*) del simulador de chat.
    # Vacío = desactivado.
    arm_dev_token: SecretStr = SecretStr("")

    # Eventos firmados del ARM hacia el agente (Fase 3)
    arm_events_secret: SecretStr = SecretStr("")
    arm_events_tolerance_seconds: int = Field(default=300, gt=0)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Devuelve instancia cacheada de Settings."""
    return Settings()
