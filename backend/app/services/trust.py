import logging

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .. import openrouter
from ..models import Character, Conversation, TrustState
from .templates import render

logger = logging.getLogger(__name__)

DEFAULT_DIMENSIONS: dict[str, int] = {
    "trust": 0,
    "affection": 0,
    "attraction": 0,
    "comfort": 0,
    "respect": 0,
}


def compute_phase(dimensions: dict) -> str:
    """Derive a relationship stage label from the current trust dimensions."""
    t = dimensions.get("trust", 0)
    a = dimensions.get("affection", 0)
    c = dimensions.get("comfort", 0)
    r = dimensions.get("respect", 0)
    x = dimensions.get("attraction", 0)
    avg = (t + a + c + r + x) / 5

    if t <= -40 or avg <= -20:
        return "estranged"
    if t < 0 or avg < 0:
        return "strained"
    if avg < 15:
        return "stranger"
    if avg < 30:
        return "acquaintance"
    if avg < 55:
        return "friend"
    if avg < 75:
        return "close friend"
    return "intimate"


def _clamp(v) -> int:
    try:
        return max(-100, min(100, int(round(float(v)))))
    except (TypeError, ValueError):
        return 0


async def get_or_create_trust(
    db: AsyncSession, conversation_id: int
) -> TrustState:
    res = await db.execute(
        select(TrustState).where(TrustState.conversation_id == conversation_id)
    )
    state = res.scalar_one_or_none()
    if state is None:
        state = TrustState(
            conversation_id=conversation_id,
            dimensions=dict(DEFAULT_DIMENSIONS),
            rationale="",
            phase=compute_phase(DEFAULT_DIMENSIONS),
        )
        db.add(state)
        await db.commit()
        await db.refresh(state)
    return state


async def update_trust(
    db: AsyncSession,
    conversation: Conversation,
    character: Character,
    transcript: list[dict],
) -> TrustState | None:
    """Re-evaluate the relationship dimensions from a recent transcript."""
    state = await get_or_create_trust(db, conversation.id)
    current = {**DEFAULT_DIMENSIONS, **(state.dimensions or {})}
    prompt = render(
        "trust_update.j2",
        character_name=character.name,
        current=current,
        transcript=transcript,
    )
    try:
        result = await openrouter.complete_json(
            [{"role": "user", "content": prompt}], temperature=0.2
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("trust update failed: %s", exc)
        return state

    dims = result.get("dimensions") or {}
    new_dims = dict(current)
    for key in DEFAULT_DIMENSIONS:
        if key in dims:
            new_dims[key] = _clamp(dims[key])
    state.dimensions = new_dims
    state.phase = compute_phase(new_dims)
    if result.get("rationale"):
        state.rationale = str(result["rationale"])[:500]
    db.add(state)
    await db.commit()
    await db.refresh(state)
    deltas = {k: new_dims[k] - current[k] for k in DEFAULT_DIMENSIONS if new_dims[k] != current[k]}
    logger.info(
        "Trust updated (conv=%s): %s%s",
        conversation.id,
        new_dims,
        f" changes={deltas}" if deltas else " (no change)",
    )
    return state
