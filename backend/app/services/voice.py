"""Text-to-speech for character voice notes: synthesize via OpenRouter and
store the audio under the media directory, returning a servable URL path."""

import asyncio
import logging
import os
from uuid import uuid4

from .. import openrouter
from ..config import settings

logger = logging.getLogger(__name__)


def _write(path: str, data: bytes) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)


async def synthesize_to_file(text: str) -> str | None:
    """Return a relative URL (e.g. ``/media/voice/<id>.mp3``) or None on failure."""
    text = (text or "").strip()
    if not settings.tts_enabled or not text:
        return None
    try:
        audio = await openrouter.text_to_speech(text)
    except Exception as exc:  # noqa: BLE001
        logger.warning("TTS synthesis failed: %s", exc)
        return None
    if not audio:
        return None

    filename = f"{uuid4().hex}.{settings.tts_format}"
    path = os.path.join(settings.media_dir, "voice", filename)
    try:
        await asyncio.to_thread(_write, path, audio)
    except OSError as exc:
        logger.warning("Could not write voice file: %s", exc)
        return None
    logger.info("Voice note synthesized (%d bytes) -> %s", len(audio), filename)
    return f"/media/voice/{filename}"
