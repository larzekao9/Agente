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

    # PostgreSQL + pgvector
    database_url: str = "postgresql://larzekao@localhost:5432/nova_whatsapp"
    database_test_url: str = "postgresql://larzekao@localhost:5432/nova_whatsapp_test"

    # Gateway de modelos (por defecto Anthropic Claude; embeddings opcionales en Ollama)
    model_provider: Literal["ollama", "hosted", "anthropic"] = "anthropic"
    memoria_vectorial: bool = True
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

    # Claude (MODEL_PROVIDER=anthropic). Los embeddings y la visión siguen en Ollama.
    anthropic_api_key: SecretStr = SecretStr("")
    anthropic_model: str = "claude-haiku-5-5"
    # Vacío = api.anthropic.com. Con un router compatible: su dirección sin «/v1» (el SDK la añade).
    anthropic_base_url: str = ""
    # Si esa no contesta, se prueba con esta otra antes de hacer esperar al cliente (vacío = no).
    # Tiene que aceptar `thinking: disabled`: Sonnet 5.5 y 5.6 lo rechazan. Puede ser otra cuenta.
    anthropic_model_respaldo: str = "claude-sonnet-5"
    anthropic_api_key_respaldo: SecretStr = SecretStr("")
    anthropic_base_url_respaldo: str = ""
    # Quién lee las fotos (comprobantes). Vacío = la principal; si no puede, la de respaldo.
    # Hace falta cuando la principal no acepta imágenes. Sin clave propia usa la de la principal.
    anthropic_model_fotos: str = ""
    anthropic_api_key_fotos: SecretStr = SecretStr("")
    anthropic_base_url_fotos: str = ""
    # Una respuesta normal tarda 2 a 6 s. Más que esto es que se colgó: cada espera ocupa un cupo.
    anthropic_timeout_seconds: float = Field(default=20.0, gt=0.0)
    # Peticiones a Claude a la vez (los routers suelen limitarlas; con más responden 429).
    anthropic_max_concurrent: int = 3
    # Clientes que se atienden a la vez; los demás esperan en la fila. Cada uno usa una conexión.
    turnos_a_la_vez: int = Field(default=10, ge=1)
    # Tope de conexiones a PostgreSQL. Debe superar a `turnos_a_la_vez`: el resto es para recibir
    # mensajes y enviar respuestas aunque la fila esté llena.
    db_pool_max: int = Field(default=14, ge=2)
    db_pool_wait_seconds: float = Field(default=20.0, gt=0.0)
    # Cada cuánto se buscan mensajes que quedaron sin atender (0 = apagado).
    recuperar_cada_segundos: float = Field(default=30.0, ge=0.0)
    # Fecha ISO desde la que se buscan en Kapso mensajes que no llegaron (vacío = no se buscan).
    recuperar_entrantes_desde: str = ""
    recuperar_entrantes_cada: float = Field(default=45.0, ge=10.0)
    # Horas de silencio tras las que se clasifica al cliente y se le escribe una vez más (0 = no).
    seguimiento_horas: float = Field(default=0.0, ge=0.0, le=20.0)
    # Fecha ISO: a quien escribió por última vez antes no se le manda (vacío = últimas 23 h).
    seguimiento_desde: str = ""
    # Control de hechos inventados en respuestas del agente: apagado | observar | corregir.
    hechos_modo: Literal["apagado", "observar", "corregir"] = "observar"
    # Cerebro del agente: «herramientas» (con MODEL_PROVIDER=anthropic) o «actual».
    agent_mode: Literal["actual", "herramientas"] = "herramientas"
    # Trato al cliente en las respuestas del cerebro con herramientas.
    agent_trato: Literal["usted", "tu"] = "usted"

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
    # Espera para juntar mensajes seguidos del cliente en un solo turno (cada segundo se nota).
    message_wait_seconds: float = Field(default=3.0, ge=0.0, le=60.0)
    # Aviso a la bandeja del ARM tras cada turno. Las pruebas lo apagan: escribirían en el ARM real.
    arm_avisar_bandeja: bool = True
    message_wait_max_seconds: float = Field(default=30.0, ge=0.0, le=120.0)
    # Modelo de whisper.cpp para notas de voz sin transcripción. Vacío = no transcribir.
    whisper_model: str = ""

    # Almacenamiento privado de comprobantes (D5)
    storage_backend: Literal["local", "s3"] = "local"
    storage_local_dir: str = "./storage/receipts"

    # Integración HTTP con el ARM (Fase 2)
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
    arm_read_retries: int = Field(default=2, ge=0, le=5)
    # Token de las rutas de desarrollo del ARM (/api/dev/*) del simulador de chat.
    # Vacío = desactivado.
    arm_dev_token: SecretStr = SecretStr("")

    # Eventos firmados del ARM hacia el agente (Fase 3)
    arm_events_secret: SecretStr = SecretStr("")
    arm_events_tolerance_seconds: int = Field(default=300, gt=0)


def omitir_simulados(settings: Settings) -> bool:
    """Un chat simulado nunca sale por WhatsApp real; sí, si Kapso es el propio simulador."""
    return settings.nova_env == "development" and "/sim/kapso" not in settings.kapso_api_base_url


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Devuelve instancia cacheada de Settings."""
    return Settings()
