import logging
import random
from collections.abc import AsyncGenerator

from sqlalchemy.ext.asyncio import AsyncSession

from .. import openrouter
from ..models import Character, Conversation, CreationSession, Message, User, utcnow
from .templates import render
from . import trust

logger = logging.getLogger(__name__)

_KICKOFF = (
    "(The user just opened the character creator. Greet them warmly in one line "
    "and ask your first question to start designing their character.)"
)


def _creator_system() -> dict:
    return {"role": "system", "content": render("character_creator.j2")}


async def start_session(db: AsyncSession, user: User) -> CreationSession:
    messages = [_creator_system(), {"role": "user", "content": _KICKOFF}]
    try:
        opener = (await openrouter.complete(messages, temperature=0.8, tag="char_opener")).strip()
    except Exception as exc:  # noqa: BLE001
        logger.warning("creator opener failed: %s", exc)
        opener = (
            "Hey! Let's design your character together. To start — what should "
            "they be called, and what kind of vibe are you going for?"
        )
    session = CreationSession(
        user_id=user.id,
        messages=[{"role": "assistant", "content": opener}],
    )
    db.add(session)
    await db.commit()
    await db.refresh(session)
    logger.info("Character creator session started (id=%s, user=%s)", session.id, user.id)
    return session


def _build_creator_messages(session: CreationSession) -> list[dict]:
    return [_creator_system(), *session.messages]


async def stream_agent_reply(
    db: AsyncSession, session: CreationSession, user_content: str
) -> AsyncGenerator[dict, None]:
    # Append the user's turn first so it's part of the prompt + persisted history.
    session.messages = [*session.messages, {"role": "user", "content": user_content}]
    db.add(session)
    await db.commit()

    messages = _build_creator_messages(session)
    parts: list[str] = []
    try:
        async for delta in openrouter.stream_chat(messages, temperature=0.8):
            parts.append(delta)
            yield {"type": "delta", "text": delta}
    except Exception:  # noqa: BLE001
        logger.exception("creator streaming failed")
        if not parts:
            yield {"type": "error", "detail": "generation_failed"}
            return

    content = "".join(parts).strip()
    if not content:
        yield {"type": "error", "detail": "empty_response"}
        return

    session.messages = [*session.messages, {"role": "assistant", "content": content}]
    db.add(session)
    await db.commit()
    yield {"type": "done", "content": content}


async def finalize(
    db: AsyncSession, session: CreationSession, user: User
) -> Character:
    interview = [m for m in session.messages if m.get("role") in ("user", "assistant")]
    logger.info(
        "Finalizing character (session=%s, interview_turns=%d)",
        session.id,
        len(interview),
    )
    prompt = render("character_finalize.j2", messages=interview)
    data = await openrouter.complete_json(
        [{"role": "user", "content": prompt}], temperature=0.5, tag="char_create"
    )

    name = (data.get("name") or "Alex").strip()[:120]
    appearance = (data.get("appearance") or "").strip()
    persona = (data.get("persona_prompt") or "").strip()
    greeting = (data.get("greeting") or f"Hey, it's {name} :)").strip()

    character = Character(
        user_id=user.id,
        name=name,
        appearance=appearance,
        persona_prompt=persona,
        greeting=greeting,
        avatar_seed=random.randint(0, 2**31 - 1),
    )
    db.add(character)
    await db.commit()
    await db.refresh(character)

    conversation = Conversation(
        character_id=character.id,
        user_id=user.id,
        last_message_role="assistant",
        last_message_at=utcnow(),
    )
    db.add(conversation)
    await db.commit()
    await db.refresh(conversation)

    # Seed the chat with the character's opening text.
    db.add(
        Message(
            conversation_id=conversation.id,
            role="assistant",
            content=greeting,
            is_proactive=False,
        )
    )
    session.completed = True
    session.character_id = character.id
    db.add(session)
    await db.commit()

    # Initialise the relationship state.
    await trust.get_or_create_trust(db, conversation.id)

    logger.info(
        "Character created (id=%s, name=%r, conv=%s, user=%s)",
        character.id,
        character.name,
        conversation.id,
        user.id,
    )
    return character
