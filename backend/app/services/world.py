"""Background simulation of the character's day (a lightweight "world state")
and the deferral of replies when the character is unavailable."""

import logging
import random
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .. import openrouter
from ..config import settings
from ..models import (
    Character,
    Conversation,
    ScheduledMessage,
    WorldState,
    utcnow,
)
from . import timeutil
from .templates import render

logger = logging.getLogger(__name__)

VALID_AVAILABILITY = {"available", "busy", "away", "asleep"}

# Base reply delay (seconds) implied by each availability, before jitter + cap.
_DELAY_BASE = {
    "available": 0,
    "busy": 70,
    "away": 150,
    "asleep": 10_000,  # effectively "capped to max"
}


def world_dict(ws: WorldState) -> dict:
    return {
        "activity": ws.activity,
        "availability": ws.availability,
        "location": ws.location,
        "mood": ws.mood,
        "note": ws.note,
        "busy_until": ws.busy_until,
    }


async def get_or_create_world_state(
    db: AsyncSession, conversation_id: int
) -> WorldState:
    res = await db.execute(
        select(WorldState).where(WorldState.conversation_id == conversation_id)
    )
    ws = res.scalar_one_or_none()
    if ws is None:
        ws = WorldState(conversation_id=conversation_id)
        db.add(ws)
        await db.commit()
        await db.refresh(ws)
    return ws


def compute_delay(ws: WorldState) -> int:
    """How long (seconds) the character would take to reply, given their state."""
    if not settings.world_state_enabled:
        return 0
    base = _DELAY_BASE.get(ws.availability, 0)
    if base <= 0:
        return 0
    jittered = base * random.uniform(0.7, 1.3)
    return int(min(settings.max_reply_delay_seconds, max(1, jittered)))


async def update_world_state(
    db: AsyncSession, conversation: Conversation, character: Character
) -> WorldState:
    """Advance the character's day one step via the model."""
    ws = await get_or_create_world_state(db, conversation.id)
    prompt = render(
        "world_state.j2",
        character_name=character.name,
        persona=character.persona_prompt,
        previous=world_dict(ws),
        **timeutil.format_now(),
    )
    try:
        result = await openrouter.complete_json(
            [{"role": "user", "content": prompt}], temperature=0.7
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("world state update failed (conv=%s): %s", conversation.id, exc)
        return ws

    avail = result.get("availability")
    if avail in VALID_AVAILABILITY:
        ws.availability = avail
    if result.get("activity"):
        ws.activity = str(result["activity"])[:255]
    ws.location = str(result.get("location") or "")[:255]
    if result.get("mood"):
        ws.mood = str(result["mood"])[:120]
    ws.note = str(result.get("note") or "")
    ws.busy_until = str(result.get("busy_until") or "")[:32]
    db.add(ws)
    await db.commit()
    await db.refresh(ws)
    logger.info(
        "World state (conv=%s): %s — %s%s",
        conversation.id,
        ws.availability,
        ws.activity,
        f" until {ws.busy_until}" if ws.busy_until else "",
    )
    return ws


async def world_sweep(db: AsyncSession) -> None:
    """Update world state for recently-active conversations whose state is stale."""
    if not settings.world_state_enabled:
        return
    now = datetime.now(timezone.utc)
    stale_before = now - timedelta(seconds=settings.world_state_update_interval_seconds)
    active_after = now - timedelta(seconds=settings.world_state_active_window_seconds)

    res = await db.execute(
        select(Conversation).where(Conversation.last_message_at >= active_after)
    )
    conversations = list(res.scalars().all())
    updated = 0
    for conversation in conversations:
        ws = await get_or_create_world_state(db, conversation.id)
        if timeutil.as_utc(ws.updated_at) and timeutil.as_utc(ws.updated_at) > stale_before:
            continue
        character = await db.get(Character, conversation.character_id)
        if character is None:
            continue
        try:
            await update_world_state(db, conversation, character)
            updated += 1
        except Exception:  # noqa: BLE001
            logger.exception("world update failed (conv=%s)", conversation.id)
    if updated:
        logger.debug("World sweep updated %d conversation(s)", updated)


# ---------- deferred replies ----------
async def has_pending_reply(db: AsyncSession, conversation_id: int) -> bool:
    res = await db.execute(
        select(ScheduledMessage.id).where(
            ScheduledMessage.conversation_id == conversation_id,
            ScheduledMessage.delivered.is_(False),
        ).limit(1)
    )
    return res.scalar_one_or_none() is not None


async def schedule_reply(
    db: AsyncSession, conversation: Conversation, delay_seconds: int, reason: str = ""
) -> ScheduledMessage | None:
    """Defer the character's reply. One pending reply per conversation is enough —
    when it fires it will address every message that arrived in the meantime."""
    if await has_pending_reply(db, conversation.id):
        return None
    sm = ScheduledMessage(
        conversation_id=conversation.id,
        due_at=utcnow() + timedelta(seconds=delay_seconds),
        reason=reason[:255],
    )
    db.add(sm)
    await db.commit()
    await db.refresh(sm)
    logger.info(
        "Deferred reply (conv=%s, in ~%ss, reason=%r)",
        conversation.id,
        delay_seconds,
        reason,
    )
    return sm


async def cancel_pending_replies(db: AsyncSession, conversation_id: int) -> None:
    """Mark pending scheduled replies delivered (we're answering live instead)."""
    res = await db.execute(
        select(ScheduledMessage).where(
            ScheduledMessage.conversation_id == conversation_id,
            ScheduledMessage.delivered.is_(False),
        )
    )
    changed = False
    for sm in res.scalars().all():
        sm.delivered = True
        db.add(sm)
        changed = True
    if changed:
        await db.commit()
