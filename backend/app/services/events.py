"""The character's own inner life: between chats it experiences notable events,
primed by what it knows about the user. Two payoffs — it stays consistent when
asked about its day, and an emotionally notable event connected to the user can
motivate a proactive reach-out ("had a track at the studio that reminded me of
our battle…").

Leaf-ish: depends on world + memory + openrouter/templates/timeutil/config, none
of which depend back on it. The proactive/scheduler layer drives the sweep and
the reach-out selection.
"""

import logging
import random
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .. import openrouter
from ..config import settings
from ..models import Character, Conversation, LifeEvent
from . import memory, timeutil, world
from .templates import render

logger = logging.getLogger(__name__)


def _clamp_valence(raw) -> int:
    try:
        return max(-100, min(100, int(raw)))
    except (TypeError, ValueError):
        return 0


async def get_recent_events(
    db: AsyncSession, conversation_id: int, limit: int | None = None
) -> list[LifeEvent]:
    """Recent events to inject into the chat prompt, newest first, within the
    freshness window so a stale life isn't dredged up."""
    limit = limit or settings.life_event_recent_count
    cutoff = datetime.now(timezone.utc) - timedelta(
        hours=settings.life_event_max_age_hours
    )
    res = await db.execute(
        select(LifeEvent)
        .where(
            LifeEvent.conversation_id == conversation_id,
            LifeEvent.happened_at >= cutoff,
        )
        .order_by(LifeEvent.happened_at.desc())
        .limit(limit)
    )
    return list(res.scalars().all())


async def get_shareable_event(
    db: AsyncSession, conversation_id: int
) -> LifeEvent | None:
    """The best un-shared event worth proactively bringing up: notable enough,
    still fresh, ideally connected to the user. Used by the proactive sweep."""
    cutoff = datetime.now(timezone.utc) - timedelta(
        hours=settings.life_event_max_age_hours
    )
    res = await db.execute(
        select(LifeEvent)
        .where(
            LifeEvent.conversation_id == conversation_id,
            LifeEvent.shared.is_(False),
            LifeEvent.worth_sharing.is_(True),
            LifeEvent.happened_at >= cutoff,
        )
        .order_by(LifeEvent.happened_at.desc())
    )
    candidates = [
        e
        for e in res.scalars().all()
        if abs(e.valence) >= settings.life_event_min_valence_to_share
    ]
    if not candidates:
        return None
    # Prefer ones that tie back to the user (more "thought of you"), then recency.
    candidates.sort(key=lambda e: (bool(e.relates_to), e.happened_at), reverse=True)
    return candidates[0]


async def mark_shared(db: AsyncSession, event: LifeEvent) -> None:
    event.shared = True
    db.add(event)
    await db.commit()


async def _last_event_at(db: AsyncSession, conversation_id: int) -> datetime | None:
    res = await db.execute(
        select(LifeEvent.happened_at)
        .where(LifeEvent.conversation_id == conversation_id)
        .order_by(LifeEvent.happened_at.desc())
        .limit(1)
    )
    return res.scalar_one_or_none()


async def generate_event(
    db: AsyncSession, conversation: Conversation, character: Character
) -> LifeEvent | None:
    """Roll a single life event from the persona + world history, primed with
    what the character knows about the user. May produce nothing (most ticks)."""
    ws = None
    world_ctx = None
    history = []
    if settings.world_state_enabled:
        ws = await world.get_or_create_world_state(db, conversation.id)
        world_ctx = world.world_dict(ws)
        history = list(ws.history or [])

    user_mems = await memory.get_memories(
        db, conversation.id, limit=8, subject="user"
    )
    interests = await memory.get_interests(db, conversation.id, limit=6)
    recent_events = await get_recent_events(db, conversation.id)

    prompt = render(
        "life_event.j2",
        character_name=character.name,
        persona=character.persona_prompt,
        world=world_ctx,
        world_history=history,
        recent_events=[{"summary": e.summary} for e in recent_events],
        user_facts=[m.content for m in user_mems],
        interests=[i.topic for i in interests],
        **timeutil.format_now(),
    )
    try:
        result = await openrouter.complete_json(
            [{"role": "user", "content": prompt}], temperature=0.8, tag="life_event"
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("life event generation failed (conv=%s): %s", conversation.id, exc)
        return None

    if not result.get("happened"):
        return None
    summary = (result.get("summary") or "").strip()
    if not summary:
        return None

    event = LifeEvent(
        conversation_id=conversation.id,
        summary=summary[:1000],
        valence=_clamp_valence(result.get("valence")),
        relates_to=str(result.get("relates_to") or "")[:255],
        worth_sharing=bool(result.get("worth_sharing")),
    )
    db.add(event)
    await db.commit()
    await db.refresh(event)
    logger.info(
        "Life event (conv=%s, valence=%d, share=%s): %s",
        conversation.id,
        event.valence,
        event.worth_sharing,
        event.summary,
    )
    return event


async def events_sweep(db: AsyncSession) -> None:
    """For recently-active conversations, occasionally roll a life event —
    gated by a per-conversation min interval plus a random chance so the
    character's life unfolds organically rather than on a clock."""
    if not settings.life_events_enabled:
        return
    now = datetime.now(timezone.utc)
    active_after = now - timedelta(seconds=settings.world_state_active_window_seconds)
    res = await db.execute(
        select(Conversation).where(Conversation.last_message_at >= active_after)
    )
    conversations = list(res.scalars().all())

    generated = 0
    for conversation in conversations:
        # Don't manufacture a separate "day" while the user is right there, or
        # while the character is asleep (nothing's happening to recall).
        if settings.world_state_enabled:
            ws = await world.get_or_create_world_state(db, conversation.id)
            if ws.user_present or ws.availability == "asleep":
                continue

        last_at = await _last_event_at(db, conversation.id)
        if last_at is not None:
            since = (now - timeutil.as_utc(last_at)).total_seconds()
            if since < settings.life_event_min_interval_seconds:
                continue

        if random.random() > settings.life_event_generation_chance:
            continue

        character = await db.get(Character, conversation.character_id)
        if character is None:
            continue
        try:
            if await generate_event(db, conversation, character):
                generated += 1
        except Exception:  # noqa: BLE001
            logger.exception("life event generation failed (conv=%s)", conversation.id)
    if generated:
        logger.debug("Life-event sweep generated %d event(s)", generated)
