"""Generate in-chat pictures the character can send: render via OpenRouter and
store the image under the media directory, returning a servable URL path.

Mirrors voice.py. Chat images are anchored on the character's appearance (and
its fixed avatar_seed) so the character looks consistent across pictures."""

import asyncio
import logging
import os
from uuid import uuid4

from .. import openrouter
from ..config import settings
from ..models import Character

logger = logging.getLogger(__name__)

_STYLE_PREFIX = "anime style, digital art, high quality, detailed, "


def build_character_image_prompt(character: Character, scene: str) -> str:
    """A scene description anchored on the character's look for consistency."""
    parts = [_STYLE_PREFIX]
    if character.appearance:
        parts.append(character.appearance)
    scene = (scene or "").strip()
    if scene:
        parts.append(scene)
    return ", ".join(parts)


def _write(path: str, data: bytes) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)


async def generate_to_file(prompt: str, seed: int | None = None) -> str | None:
    """Return a relative URL (e.g. ``/media/chat/<id>.png``) or None on failure."""
    prompt = (prompt or "").strip()
    if not settings.image_tool_enabled or not prompt:
        return None
    try:
        img = await openrouter.generate_image(prompt, seed=seed)
    except Exception as exc:  # noqa: BLE001
        logger.warning("chat image generation failed: %s", exc)
        return None
    if not img:
        return None

    filename = f"{uuid4().hex}.png"
    path = os.path.join(settings.media_dir, "chat", filename)
    try:
        await asyncio.to_thread(_write, path, img)
    except OSError as exc:
        logger.warning("Could not write chat image: %s", exc)
        return None
    logger.info("Chat image generated (%d bytes) -> %s", len(img), filename)
    return f"/media/chat/{filename}"
