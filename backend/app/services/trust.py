import logging
from datetime import datetime, timezone

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from .. import openrouter
from ..config import settings
from ..models import Character, Conversation, Message, TrustState
from . import timeutil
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
    if avg < 18:
        return "stranger"
    if avg < 35:
        return "acquaintance"
    if avg < 58:
        return "friend"
    if avg < 80:
        return "close friend"
    return "intimate"


def _clamp(v) -> int:
    try:
        return max(-100, min(100, int(round(float(v)))))
    except (TypeError, ValueError):
        return 0


def _limit_step(current: int, proposed: int) -> int:
    """Cap a single-turn move so the relationship paces slowly. Rising is capped
    tighter than falling — closeness is earned gradually, but hurtful behaviour
    can cost more in one go."""
    if proposed > current:
        return min(proposed, current + settings.trust_max_rise_per_turn)
    if proposed < current:
        return max(proposed, current - settings.trust_max_drop_per_turn)
    return proposed


def _decay(dims: dict, elapsed_seconds: float) -> dict[str, int]:
    """Pull each dimension toward 0 with a (long) half-life, so feelings cool
    when the relationship isn't being reinforced. Symmetric: positive warmth
    fades, and so do negative feelings (grudges soften over time)."""
    hl = settings.trust_decay_half_life_days * 86400
    elapsed = max(0.0, elapsed_seconds)
    factor = 0.5 ** (elapsed / hl) if hl > 0 else 1.0
    merged = {**DEFAULT_DIMENSIONS, **(dims or {})}
    return {k: int(round(merged.get(k, 0) * factor)) for k in DEFAULT_DIMENSIONS}


def _decayed_dims(state: TrustState) -> dict[str, int]:
    """Current dimensions with time-decay applied (not persisted on read)."""
    if not settings.trust_decay_enabled:
        return {**DEFAULT_DIMENSIONS, **(state.dimensions or {})}
    elapsed = (
        datetime.now(timezone.utc) - timeutil.as_utc(state.updated_at)
    ).total_seconds()
    return _decay(state.dimensions, elapsed)


async def current_trust(db: AsyncSession, conversation_id: int) -> dict:
    """Decayed dimensions + phase for injection/display (does not persist)."""
    state = await get_or_create_trust(db, conversation_id)
    dims = _decayed_dims(state)
    return {
        "dimensions": dims,
        "phase": compute_phase(dims),
        "rationale": state.rationale or "",
    }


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
    # Start from the time-decayed baseline so cooling is locked in each turn and
    # the model rates relative to where feelings actually stand now.
    current = _decayed_dims(state)

    # How long they've known each other + how much they've actually talked —
    # so the model can keep the calibration ladder honest (closeness must be
    # earned over real history, not a single warm exchange).
    created = timeutil.as_utc(conversation.created_at)
    age_seconds = (
        (datetime.now(timezone.utc) - created).total_seconds() if created else 0.0
    )
    message_count = (
        await db.execute(
            select(func.count()).select_from(Message).where(
                Message.conversation_id == conversation.id
            )
        )
    ).scalar() or 0

    prompt = render(
        "trust_update.j2",
        character_name=character.name,
        current=current,
        transcript=transcript,
        relationship_age=timeutil.humanize_delta(age_seconds),
        message_count=message_count,
        phase=compute_phase(current),
    )
    try:
        result = await openrouter.complete_json(
            [{"role": "user", "content": prompt}], temperature=0.2, tag="trust"
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("trust update failed: %s", exc)
        return state

    dims = result.get("dimensions") or {}
    new_dims = dict(current)
    for key in DEFAULT_DIMENSIONS:
        if key in dims:
            # Clamp to range, then cap how far it may move this turn.
            new_dims[key] = _limit_step(current[key], _clamp(dims[key]))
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
