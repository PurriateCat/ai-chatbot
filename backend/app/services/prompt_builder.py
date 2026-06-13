import logging
from datetime import datetime, timezone

from sqlalchemy.ext.asyncio import AsyncSession

from ..config import settings
from ..models import Character, Conversation
from . import compaction, events, memory, mood, timeutil, trust, uploads, world
from .templates import render

# Dedicated logger for the verbose full-prompt / reply dumps (LOG_PROMPTS).
prompt_logger = logging.getLogger("app.prompt")


def log_chat_prompt(
    messages: list[dict],
    conversation: Conversation,
    character: Character,
    *,
    is_proactive: bool = False,
    delayed: bool = False,
    callback: str = "",
    event: str = "",
) -> None:
    """When LOG_PROMPTS is on, dump the full message list sent to the model —
    the system prompt (persona + memory + trust + world + summary) plus the
    whole un-compacted user<->assistant history."""
    if not settings.log_prompts:
        return
    header = (
        f"conv={conversation.id} char={character.name!r} "
        f"proactive={is_proactive} delayed={delayed}"
        + (f" callback={callback!r}" if callback else "")
        + (f" event={event!r}" if event else "")
        + f" | {len(messages)} messages"
    )
    chars = 0
    lines = [f"╔═══ CHAT PROMPT ({header}) ═══"]
    for m in messages:
        content = m.get("content") or ""
        if isinstance(content, list):
            # Multimodal content: join text parts, note images.
            content = "\n".join(
                p.get("text", "") if p.get("type") == "text" else "[image]"
                for p in content
            )
        chars += len(content)
        lines.append(f"╟─ [{m.get('role', '?')}] " + "─" * 40)
        lines.append(content)
    lines.append(f"╚═══ END PROMPT (~{chars} chars, ~{chars // 4} tokens est) ═══")
    prompt_logger.info("\n".join(lines))


def log_reply(conversation: Conversation, content: str, *, kind: str = "text") -> None:
    """When LOG_PROMPTS is on, dump the assistant's generated reply."""
    if not settings.log_prompts:
        return
    prompt_logger.info(
        "╭─ REPLY (conv=%s, %s) ─╮\n%s\n╰─ END REPLY ─╯",
        conversation.id,
        kind,
        content,
    )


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
    event: str = "",
) -> list[dict]:
    """Assemble the full message list (system + recent turns) for a generation."""
    trust_now = await trust.current_trust(db, conversation.id)
    interests = await memory.get_interests(db, conversation.id)
    recent = await compaction.get_uncompacted(db, conversation.id)

    life_events = []
    if settings.life_events_enabled:
        life_events = await events.get_recent_events(db, conversation.id)

    # Retrieve memories relevant to the current context (last few messages).
    query_text = "\n".join(m.content for m in recent[-6:] if m.content)
    memories = await memory.get_relevant_memories(db, conversation.id, query_text)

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

    phase = trust_now["phase"]

    system_prompt = render(
        "system.j2",
        character_name=character.name,
        persona=character.persona_prompt,
        appearance=character.appearance,
        trust=trust_now["dimensions"],
        trust_rationale=trust_now["rationale"],
        relationship_phase=phase,
        memories=[
            {"content": m.content, "category": m.category, "importance": m.importance}
            for m in memories
            if m.subject != "self"
        ],
        self_memories=[
            {"content": m.content, "category": m.category, "importance": m.importance}
            for m in memories
            if m.subject == "self"
        ],
        interests=[{"topic": i.topic, "score": i.score} for i in interests],
        summary=conversation.summary,
        silence_note=_silence_note(conversation, is_proactive),
        is_proactive=is_proactive,
        delayed=delayed,
        delay_human=delay_human,
        callback=callback,
        event=event,
        life_events=[{"summary": e.summary} for e in life_events],
        world=world_ctx,
        mood=mood_ctx,
        tools_enabled=settings.tools_enabled,
        **time_ctx,
    )

    messages: list[dict] = [{"role": "system", "content": system_prompt}]
    for m in recent:
        # A user message with an attached image becomes multimodal content so a
        # vision model can actually see it. The image is inlined as a base64
        # data-URI because OpenRouter can't fetch our local /media URLs.
        if settings.vision_enabled and m.role == "user" and m.image_url:
            parts: list[dict] = []
            if m.content:
                parts.append({"type": "text", "text": m.content})
            data_uri = uploads.to_data_uri(m.image_url)
            if data_uri:
                parts.append(
                    {"type": "image_url", "image_url": {"url": data_uri}}
                )
            messages.append({"role": "user", "content": parts or m.content or "[image]"})
        else:
            messages.append({"role": m.role, "content": m.content})

    log_chat_prompt(
        messages,
        conversation,
        character,
        is_proactive=is_proactive,
        delayed=delayed,
        callback=callback,
        event=event,
    )
    return messages
