"""Character lifecycle operations that span multiple tables (deletion)."""

import logging
import os

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import settings
from ..models import (
    Character,
    Conversation,
    CreationSession,
    Interest,
    Memory,
    Message,
    MoodState,
    ScheduledMessage,
    TrustState,
    WorldState,
)

logger = logging.getLogger(__name__)

# Child tables keyed by conversation_id, deleted before the conversation itself.
_CONVERSATION_CHILDREN = (
    Message,
    Memory,
    TrustState,
    MoodState,
    WorldState,
    Interest,
    ScheduledMessage,
)


def _remove_media_files(urls: list[str]) -> None:
    """Best-effort delete of on-disk media (avatars, chat images, voice notes).
    Runs after the DB commit, so a filesystem error can't abort the deletion."""
    base = os.path.normpath(settings.media_dir)
    for url in urls:
        if not url or not url.startswith("/media/"):
            continue
        path = os.path.normpath(os.path.join(base, url[len("/media/"):]))
        if not path.startswith(base):  # guard against path traversal
            continue
        try:
            os.remove(path)
        except FileNotFoundError:
            pass
        except OSError as exc:  # noqa: BLE001
            logger.warning("Could not remove media file %s: %s", path, exc)


async def delete_character(db: AsyncSession, character: Character) -> None:
    """Delete a character and everything attached to it: its conversation and all
    per-conversation state (messages, memories, trust/mood/world, interests,
    scheduled replies), plus any creation session. There is no DB- or ORM-level
    cascade, so we delete children explicitly in FK-safe order in one transaction.
    """
    char_id = character.id
    conv_ids = list(
        (
            await db.execute(
                select(Conversation.id).where(
                    Conversation.character_id == char_id
                )
            )
        )
        .scalars()
        .all()
    )

    media_urls: list[str] = []
    if character.avatar_url:
        media_urls.append(character.avatar_url)

    if conv_ids:
        rows = await db.execute(
            select(Message.audio_url, Message.image_url).where(
                Message.conversation_id.in_(conv_ids)
            )
        )
        for audio_url, image_url in rows.all():
            if audio_url:
                media_urls.append(audio_url)
            if image_url:
                media_urls.append(image_url)

        for model in _CONVERSATION_CHILDREN:
            await db.execute(
                delete(model).where(model.conversation_id.in_(conv_ids))
            )
        await db.execute(delete(Conversation).where(Conversation.id.in_(conv_ids)))

    # Creation sessions reference the character (nullable FK) — drop them too.
    await db.execute(
        delete(CreationSession).where(CreationSession.character_id == char_id)
    )
    await db.delete(character)
    await db.commit()

    _remove_media_files(media_urls)
    logger.info(
        "Deleted character %s (%s): %d conversation(s), %d media file(s)",
        char_id,
        character.name,
        len(conv_ids),
        len(media_urls),
    )
