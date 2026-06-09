"""Scheduled callbacks: when a time-bound plan the user mentioned comes due,
the character follows up on it on its own ("how'd the interview go?")."""

import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import settings
from ..models import Character, Conversation, Memory
from . import chat_service, timeutil, world

logger = logging.getLogger(__name__)


async def run_sweep(db: AsyncSession) -> None:
    if not settings.callbacks_enabled:
        return
    now = datetime.now(timezone.utc)
    res = await db.execute(
        select(Memory)
        .where(
            Memory.due_at.is_not(None),
            Memory.due_at <= now,
            Memory.followed_up.is_(False),
        )
        .order_by(Memory.due_at)
    )
    due = list(res.scalars().all())
    if due:
        logger.debug("Callback sweep: %d due follow-up(s)", len(due))

    sent = 0
    for mem in due:
        conversation = await db.get(Conversation, mem.conversation_id)
        character = (
            await db.get(Character, conversation.character_id) if conversation else None
        )
        if conversation is None or character is None:
            mem.followed_up = True
            db.add(mem)
            await db.commit()
            continue

        due_utc = timeutil.as_utc(mem.due_at)
        # Too stale (user was away for days) → drop quietly.
        if now - due_utc > timedelta(hours=settings.callback_max_age_hours):
            logger.info("Dropping stale callback (conv=%s, mem=%s)", conversation.id, mem.id)
            mem.followed_up = True
            db.add(mem)
            await db.commit()
            continue

        # Don't pile on if the character is already several messages ahead.
        if conversation.proactive_streak >= settings.proactive_max_streak:
            continue

        # Don't interrupt an active exchange.
        last = timeutil.as_utc(conversation.last_message_at)
        if last and (now - last).total_seconds() < settings.callback_min_idle_seconds:
            continue

        # Respect sleep / deep night — postpone (leave un-followed-up).
        if settings.world_state_enabled:
            ws = await world.get_or_create_world_state(db, conversation.id)
            if ws.availability == "asleep":
                continue
        if timeutil.time_of_day(timeutil.now_local()) == "night":
            continue

        msg = await chat_service.generate_reply(
            db, conversation, character, is_proactive=True, callback=mem.content
        )
        mem.followed_up = True
        db.add(mem)
        await db.commit()
        if msg is not None:
            sent += 1
            logger.info("Sent callback (conv=%s, mem=%s)", conversation.id, mem.id)
            await chat_service.run_post_turn(conversation.id, character.id)

    if sent:
        logger.info("Callback sweep sent %d follow-up(s)", sent)
