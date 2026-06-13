import logging
import os
from uuid import uuid4

from sqlalchemy.ext.asyncio import AsyncSession

from .. import openrouter
from ..config import settings
from ..database import AsyncSessionLocal
from ..models import Character

logger = logging.getLogger(__name__)

_ANIME_PREFIX = (
    "anime style portrait, digital art, high quality, detailed face, "
    "clean linework, soft studio lighting, vibrant colors, "
)


def _build_prompt(character: Character) -> str:
    parts = [_ANIME_PREFIX]
    if character.appearance:
        parts.append(character.appearance)
    parts.append(f"character named {character.name}")
    return ", ".join(parts)


async def generate_and_save(db: AsyncSession, character: Character) -> str | None:
    """Generate an anime avatar, save to disk, update character.avatar_url. Returns the URL or None on failure."""
    prompt = _build_prompt(character)
    try:
        img_bytes = await openrouter.generate_image(prompt, seed=character.avatar_seed or None)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Avatar generation failed (char=%s): %s", character.id, exc)
        return None

    avatars_dir = os.path.join(settings.media_dir, "avatars")
    os.makedirs(avatars_dir, exist_ok=True)
    filename = f"{uuid4().hex}.png"
    filepath = os.path.join(avatars_dir, filename)
    with open(filepath, "wb") as fh:
        fh.write(img_bytes)

    rel_url = f"/media/avatars/{filename}"
    character.avatar_url = rel_url
    db.add(character)
    await db.commit()
    logger.info("Avatar saved (char=%s, url=%s)", character.id, rel_url)
    return rel_url


async def generate_background(character_id: int) -> None:
    """Background-task entry point: opens its own DB session."""
    async with AsyncSessionLocal() as db:
        character = await db.get(Character, character_id)
        if character and settings.avatar_enabled:
            await generate_and_save(db, character)
