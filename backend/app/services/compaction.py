import logging

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .. import openrouter
from ..config import settings
from ..models import Character, Conversation, Message
from . import memory
from .templates import render

logger = logging.getLogger(__name__)


def _to_transcript(messages: list[Message]) -> list[dict]:
    return [{"role": m.role, "content": m.content} for m in messages]


async def get_uncompacted(db: AsyncSession, conversation_id: int) -> list[Message]:
    res = await db.execute(
        select(Message)
        .where(
            Message.conversation_id == conversation_id,
            Message.compacted.is_(False),
        )
        .order_by(Message.id)
    )
    return list(res.scalars().all())


async def maybe_compact(
    db: AsyncSession, conversation: Conversation, character: Character
) -> bool:
    """If enough new messages have accumulated, fold the oldest into the summary
    and extract durable memories from them. Returns True if compaction ran."""
    uncompacted = await get_uncompacted(db, conversation.id)
    if len(uncompacted) < settings.compaction_every_messages:
        return False

    keep = settings.keep_recent_messages
    to_fold = uncompacted[:-keep] if keep > 0 else uncompacted
    if not to_fold:
        return False

    transcript = _to_transcript(to_fold)

    prompt = render(
        "compaction.j2",
        character_name=character.name,
        summary=conversation.summary,
        transcript=transcript,
    )
    try:
        new_summary = await openrouter.complete(
            [{"role": "user", "content": prompt}], temperature=0.3, tag="compaction"
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("compaction failed for conv %s: %s", conversation.id, exc)
        return False

    conversation.summary = new_summary.strip()
    for m in to_fold:
        m.compacted = True
    db.add(conversation)
    await db.commit()

    # Persistent memory lives alongside (not instead of) compaction.
    try:
        await memory.extract_memories(db, conversation, character, transcript)
    except Exception as exc:  # noqa: BLE001
        logger.warning("memory extraction during compaction failed: %s", exc)

    logger.info(
        "Compacted %s messages for conversation %s", len(to_fold), conversation.id
    )
    return True
