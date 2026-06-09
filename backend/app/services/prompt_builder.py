from datetime import datetime, timezone

from sqlalchemy.ext.asyncio import AsyncSession

from ..config import settings
from ..models import Character, Conversation
from . import compaction, memory, mood, timeutil, trust, world
from .trust import compute_phase
from .templates import render


def _silence_note(conversation: Conversation, is_proactive: bool) -> str:
    last_user = timeutil.as_utc(conversation.last_user_message_at)
    if last_user is None:
        return ""
    seconds = (datetime.now(timezone.utc) - last_user).total_seconds()
    human = timeutil.humanize_delta(seconds)
    if is_proactive:
        return f"The user last wrote about {human} ago."
    if seconds > 3 * 3600:
        return f"It's been about {human} since the user last wrote before this."
    return ""


async def build_chat_messages(
    db: AsyncSession,
    conversation: Conversation,
    character: Character,
    *,
    is_proactive: bool = False,
    delayed: bool = False,
    callback: str = "",
) -> list[dict]:
    """Assemble the full message list (system + recent turns) for a generation."""
    trust_state = await trust.get_or_create_trust(db, conversation.id)
    memories = await memory.get_memories(db, conversation.id)
    interests = await memory.get_interests(db, conversation.id)
    recent = await compaction.get_uncompacted(db, conversation.id)

    world_ctx = None
    if settings.world_state_enabled:
        ws = await world.get_or_create_world_state(db, conversation.id)
        world_ctx = world.world_dict(ws)

    mood_ctx = None
    if settings.mood_enabled:
        current = await mood.current_mood(db, conversation.id)
        mood_ctx = {**current["dimensions"], "label": current["label"]}

    delay_human = ""
    if delayed and conversation.last_user_message_at is not None:
        seconds = (
            datetime.now(timezone.utc)
            - timeutil.as_utc(conversation.last_user_message_at)
        ).total_seconds()
        delay_human = timeutil.humanize_delta(seconds)

    time_ctx = timeutil.format_now()

    phase = trust_state.phase or compute_phase(trust_state.dimensions or {})

    system_prompt = render(
        "system.j2",
        character_name=character.name,
        persona=character.persona_prompt,
        appearance=character.appearance,
        trust=trust_state.dimensions or {},
        trust_rationale=trust_state.rationale,
        relationship_phase=phase,
        memories=[
            {"content": m.content, "category": m.category, "importance": m.importance}
            for m in memories
        ],
        interests=[{"topic": i.topic, "score": i.score} for i in interests],
        summary=conversation.summary,
        silence_note=_silence_note(conversation, is_proactive),
        is_proactive=is_proactive,
        delayed=delayed,
        delay_human=delay_human,
        callback=callback,
        world=world_ctx,
        mood=mood_ctx,
        tools_enabled=settings.tools_enabled,
        **time_ctx,
    )

    messages: list[dict] = [{"role": "system", "content": system_prompt}]
    for m in recent:
        messages.append({"role": m.role, "content": m.content})
    return messages
