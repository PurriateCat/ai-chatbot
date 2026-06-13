"""Short-term mood: a small affect vector that decays toward neutral over hours,
nudged by the recent exchange and what the character is doing. Distinct from the
long-term, slow-moving relationship state in trust.py."""

import logging
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .. import openrouter
from ..config import settings
from ..models import Character, Conversation, MoodState
from . import timeutil, world
from .templates import render

logger = logging.getLogger(__name__)

DEFAULT_MOOD: dict[str, int] = {"mood": 0, "energy": 0, "tension": 0}


def _clamp(v) -> int:
    try:
        return max(-100, min(100, int(round(float(v)))))
    except (TypeError, ValueError):
        return 0


def _decay(dims: dict, elapsed_seconds: float) -> dict[str, int]:
    """Pull each dimension toward 0 with a half-life."""
    hl = settings.mood_half_life_hours * 3600
    factor = 0.5 ** (elapsed_seconds / hl) if hl > 0 else 0.0
    merged = {**DEFAULT_MOOD, **(dims or {})}
    return {k: int(round(merged.get(k, 0) * factor)) for k in DEFAULT_MOOD}


async def get_or_create_mood(db: AsyncSession, conversation_id: int) -> MoodState:
    res = await db.execute(
        select(MoodState).where(MoodState.conversation_id == conversation_id)
    )
    state = res.scalar_one_or_none()
    if state is None:
        state = MoodState(
            conversation_id=conversation_id,
            dimensions=dict(DEFAULT_MOOD),
            label="neutral",
        )
        db.add(state)
        await db.commit()
        await db.refresh(state)
    return state


async def current_mood(db: AsyncSession, conversation_id: int) -> dict:
    """Decayed mood for injection/display (does not persist the decay)."""
    state = await get_or_create_mood(db, conversation_id)
    elapsed = (
        datetime.now(timezone.utc) - timeutil.as_utc(state.updated_at)
    ).total_seconds()
    dims = _decay(state.dimensions, elapsed)
    label = state.label or "neutral"
    if all(abs(v) < 12 for v in dims.values()):
        label = "neutral"
    return {"dimensions": dims, "label": label}


async def update_mood(
    db: AsyncSession,
    conversation: Conversation,
    character: Character,
    transcript: list[dict],
) -> MoodState | None:
    if not settings.mood_enabled:
        return None
    state = await get_or_create_mood(db, conversation.id)
    elapsed = (
        datetime.now(timezone.utc) - timeutil.as_utc(state.updated_at)
    ).total_seconds()
    current = _decay(state.dimensions, elapsed)

    world_ctx = None
    if settings.world_state_enabled:
        ws = await world.get_or_create_world_state(db, conversation.id)
        world_ctx = world.world_dict(ws)

    prompt = render(
        "mood_update.j2",
        character_name=character.name,
        current=current,
        current_label=state.label or "neutral",
        world=world_ctx,
        transcript=transcript,
        **timeutil.format_now(),
    )
    try:
        result = await openrouter.complete_json(
            [{"role": "user", "content": prompt}], temperature=0.3, tag="mood"
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("mood update failed (conv=%s): %s", conversation.id, exc)
        return state

    dims = result.get("dimensions") or {}
    new_dims = {k: _clamp(dims.get(k, current.get(k, 0))) for k in DEFAULT_MOOD}
    state.dimensions = new_dims
    if result.get("label"):
        state.label = str(result["label"])[:64]
    if result.get("rationale"):
        state.rationale = str(result["rationale"])[:500]
    db.add(state)
    await db.commit()
    await db.refresh(state)
    logger.info("Mood (conv=%s): %s %s", conversation.id, state.label, new_dims)
    return state
