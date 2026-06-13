import logging
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .. import openrouter
from ..config import settings
from ..models import Character, Conversation
from . import chat_service, events, timeutil, trust, world
from .templates import render

logger = logging.getLogger(__name__)


async def _candidates(db: AsyncSession) -> list[Conversation]:
    res = await db.execute(
        select(Conversation).where(Conversation.last_message_role == "assistant")
    )
    return list(res.scalars().all())


async def evaluate_conversation(
    db: AsyncSession, conversation: Conversation, character: Character
) -> bool:
    """Decide whether the character should reach out, and do so if yes."""
    now = datetime.now(timezone.utc)

    if conversation.proactive_streak >= settings.proactive_max_streak:
        return False

    baseline = timeutil.as_utc(
        conversation.last_user_message_at or conversation.last_message_at
    )
    if baseline is None:
        return False
    silence = (now - baseline).total_seconds()
    if silence < settings.proactive_min_silence_seconds:
        return False

    # Don't re-ask the decision model too often once it has said "not yet".
    last_check = timeutil.as_utc(conversation.last_proactive_check_at)
    if last_check is not None:
        since_check = (now - last_check).total_seconds()
        if since_check < settings.proactive_min_silence_seconds:
            return False

    trust_now = await trust.current_trust(db, conversation.id)
    world_ctx = None
    if settings.world_state_enabled:
        ws = await world.get_or_create_world_state(db, conversation.id)
        world_ctx = world.world_dict(ws)

    # Something from the character's own life worth bringing up gives the
    # reach-out a genuine motive ("a track reminded me of you") instead of an
    # empty "you've been quiet" ping.
    pending_event = None
    if settings.life_events_enabled:
        pending_event = await events.get_shareable_event(db, conversation.id)

    time_ctx = timeutil.format_now()
    prompt = render(
        "proactive_decision.j2",
        character_name=character.name,
        trust=trust_now["dimensions"],
        world=world_ctx,
        pending_event=pending_event.summary if pending_event else "",
        silence_human=timeutil.humanize_delta(silence),
        streak=conversation.proactive_streak,
        **time_ctx,
    )

    conversation.last_proactive_check_at = now
    db.add(conversation)
    await db.commit()

    try:
        decision = await openrouter.complete_json(
            [{"role": "user", "content": prompt}], temperature=0.3, tag="proactive"
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("proactive decision failed: %s", exc)
        return False

    if not decision.get("should_message"):
        logger.info(
            "Conv %s: not reaching out (%s)",
            conversation.id,
            decision.get("reason", ""),
        )
        return False

    msg = await chat_service.generate_reply(
        db,
        conversation,
        character,
        is_proactive=True,
        event=pending_event.summary if pending_event else "",
    )
    if msg is None:
        return False

    # The event has now been brought up — don't surface it again.
    if pending_event is not None:
        await events.mark_shared(db, pending_event)

    logger.info(
        "Conv %s: sent proactive message %s%s",
        conversation.id,
        msg.id,
        " (about life event)" if pending_event else "",
    )
    # Treat it like any other turn for memory/trust upkeep.
    await chat_service.run_post_turn(conversation.id, character.id)
    return True


async def run_sweep(db: AsyncSession) -> None:
    conversations = await _candidates(db)
    logger.debug("Proactive sweep: %d candidate conversation(s)", len(conversations))
    sent = 0
    for conversation in conversations:
        character = await db.get(Character, conversation.character_id)
        if character is None:
            continue
        try:
            if await evaluate_conversation(db, conversation, character):
                sent += 1
        except Exception:  # noqa: BLE001
            logger.exception("proactive sweep failed for conv %s", conversation.id)
    if sent:
        logger.info("Proactive sweep sent %d message(s)", sent)
