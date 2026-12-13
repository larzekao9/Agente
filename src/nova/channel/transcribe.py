"""Transcripción local de notas de voz con whisper.cpp.

Solo se usa cuando el canal no trae la transcripción y hay un modelo configurado
(`WHISPER_MODEL`). El resultado es texto del cliente: pasa por los mismos filtros.
"""

import asyncio
import shutil
import tempfile
from pathlib import Path

import structlog

from nova.config import Settings

logger = structlog.get_logger(__name__)

_TIMEOUT_SECONDS = 90.0
_MAX_AUDIO_SECONDS = 180


async def _run(*command: str) -> str:
    process = await asyncio.create_subprocess_exec(
        *command,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        out, _ = await asyncio.wait_for(process.communicate(), timeout=_TIMEOUT_SECONDS)
    except TimeoutError:
        process.kill()
        await process.wait()
        raise
    if process.returncode != 0:
        raise RuntimeError(f"{command[0]} terminó con código {process.returncode}")
    return out.decode("utf-8", errors="ignore")


async def transcribe_audio(content: bytes, settings: Settings) -> str:
    """Devuelve lo dicho en el audio, o cadena vacía si no se puede transcribir."""
    model = Path(settings.whisper_model).expanduser() if settings.whisper_model else None
    if model is None or not model.is_file():
        return ""
    if not (shutil.which("ffmpeg") and shutil.which("whisper-cli")):
        return ""
    try:
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "audio"
            wav = Path(folder) / "audio.wav"
            source.write_bytes(content)
            await _run(
                "ffmpeg", "-nostdin", "-loglevel", "error", "-protocol_whitelist", "file",
                "-t", str(_MAX_AUDIO_SECONDS), "-i", str(source),
                "-ar", "16000", "-ac", "1", str(wav),
            )  # fmt: skip
            out = await _run(
                "whisper-cli", "-m", str(model), "-l", "es", "-nt", "-np", "-f", str(wav)
            )
    except (OSError, RuntimeError, TimeoutError) as exc:
        logger.warning("audio_transcription_failed", error=str(exc)[:120])
        return ""
    text = " ".join(out.split())
    # whisper marca el silencio o el ruido entre corchetes o paréntesis.
    return "" if text.startswith(("[", "(")) and text.endswith(("]", ")")) else text
