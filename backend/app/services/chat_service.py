import asyncio
import json
import logging
import random
import re
from collections.abc import AsyncGenerator

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .. import openrouter
from ..config import settings
from ..database import AsyncSessionLocal
from ..models import Character, Conversation, Message, ScheduledMessage
from ..models import utcnow
from . import compaction, image, mood, prompt_builder, tools, trust, voice, world

logger = logging.getLogger(__name__)

CHAT_TEMPERATURE = 0.85


def _split_bubbles(text: str) -> list[str]:
    """Split a reply into separate chat bubbles on blank/newline boundaries."""
    parts = [p.strip() for p in re.split(r"\n+", text) if p.strip()]
    return parts or [text.strip()]


def _typing_delay(text: str) -> float:
    """A realistic 'typing' pause for a bubble, scaled to its length."""
    secs = len(text) / max(1.0, settings.typing_chars_per_second)
    secs = max(settings.typing_min_seconds, min(settings.typing_max_seconds, secs))
    return secs * random.uniform(0.8, 1.2)


def _voice_text(arguments: str) -> str:
    try:
        data = json.loads(arguments) if arguments and arguments.strip() else {}
    except json.JSONDecodeError:
        return ""
    return str(data.get("text", "")).strip() if isinstance(data, dict) else ""


def _image_args(arguments: str) -> tuple[str, str]:
    """Parse the send_image tool args into (description, caption)."""
    try:
        data = json.loads(arguments) if arguments and arguments.strip() else {}
    except json.JSONDecodeError:
        return "", ""
    if not isinstance(data, dict):
        return "", ""
    return (
        str(data.get("description", "")).strip(),
        str(data.get("caption", "")).strip(),
    )


def _visit_scene(arguments: str) -> str:
    """Parse the start_visit tool args into the scene description."""
    try:
        data = json.loads(arguments) if arguments and arguments.strip() else {}
    except json.JSONDecodeError:
        return ""
    return str(data.get("scene", "")).strip() if isinstance(data, dict) else ""


# Result strings fed back to the model after a visit tool flips the state, so
# the model rewrites the *same* turn in the right frame (the system prompt for
# this turn was built before the tool ran; subsequent turns get system.j2's
# visit block from the persisted state).
_VISIT_STARTED_RESULT = (
    "The user is now here with you in person. You're no longer texting — you're "
    "physically together. Respond in the moment: what you say out loud, what "
    "you're doing, the scene around you. Call end_visit when they leave."
)
_VISIT_ENDED_RESULT = (
    "The visit is over — you're apart again, back to texting. Reply as a normal "
    "text message."
)


async def get_recent_messages(
    db: AsyncSession, conversation_id: int, limit: int = 8
) -> list[Message]:
    res = await db.execute(
        select(Message)
        .where(Message.conversation_id == conversation_id)
        .order_by(Message.id.desc())
        .limit(limit)
    )
    return list(reversed(res.scalars().all()))


async def add_user_message(
    db: AsyncSession,
    conversation: Conversation,
    content: str,
    image_url: str = "",
) -> Message:
    msg = Message(
        conversation_id=conversation.id,
        role="user",
        content=content,
        image_url=image_url,
    )
    db.add(msg)
    now = utcnow()
    conversation.last_message_at = now
    conversation.last_message_role = "user"
    conversation.last_user_message_at = now
    conversation.proactive_streak = 0
    db.add(conversation)
    await db.commit()
    await db.refresh(msg)
    return msg


async def _persist_assistant(
    db: AsyncSession,
    conversation: Conversation,
    content: str,
    is_proactive: bool,
) -> Message:
    msg = Message(
        conversation_id=conversation.id,
        role="assistant",
        content=content,
        is_proactive=is_proactive,
    )
    db.add(msg)
    conversation.last_message_at = utcnow()
    conversation.last_message_role = "assistant"
    if is_proactive:
        conversation.proactive_streak += 1
    db.add(conversation)
    await db.commit()
    await db.refresh(msg)
    return msg


async def _send_voice_note(
    db: AsyncSession,
    conversation: Conversation,
    transcript: str,
    is_proactive: bool,
) -> Message | None:
    """Synthesize a voice note and persist it as an assistant message."""
    audio_url = await voice.synthesize_to_file(transcript)
    if not audio_url:
        return None
    msg = Message(
        conversation_id=conversation.id,
        role="assistant",
        content=transcript,
        audio_url=audio_url,
        is_proactive=is_proactive,
    )
    db.add(msg)
    conversation.last_message_at = utcnow()
    conversation.last_message_role = "assistant"
    if is_proactive:
        conversation.proactive_streak += 1
    db.add(conversation)
    await db.commit()
    await db.refresh(msg)
    return msg


async def _send_image(
    db: AsyncSession,
    conversation: Conversation,
    character: Character,
    description: str,
    caption: str,
    is_proactive: bool,
) -> Message | None:
    """Generate a picture and persist it as an assistant message."""
    prompt = image.build_character_image_prompt(character, description)
    image_url = await image.generate_to_file(
        prompt, seed=character.avatar_seed or None
    )
    if not image_url:
        return None
    msg = Message(
        conversation_id=conversation.id,
        role="assistant",
        content=caption,
        image_url=image_url,
        is_proactive=is_proactive,
    )
    db.add(msg)
    conversation.last_message_at = utcnow()
    conversation.last_message_role = "assistant"
    if is_proactive:
        conversation.proactive_streak += 1
    db.add(conversation)
    await db.commit()
    await db.refresh(msg)
    return msg


async def stream_reply(
    db: AsyncSession,
    conversation: Conversation,
    character: Character,
    *,
    is_proactive: bool = False,
) -> AsyncGenerator[dict, None]:
    """Stream a reply, running an agentic tool loop if the model asks for tools.

    With pacing on (default), the full reply is generated, split into bubbles and
    delivered with realistic typing pauses: {"type":"typing"} then
    {"type":"bubble","text"} per bubble. With pacing off, raw token
    {"type":"delta","text"} events stream live. Also emits {"type":"tool",...}
    and {"type":"voice",...}, then a terminal {"type":"done"|"error"}.
    """
    logger.info(
        "Generating reply (conv=%s, char=%s, proactive=%s)",
        conversation.id,
        character.id,
        is_proactive,
    )
    base_messages = await prompt_builder.build_chat_messages(
        db, conversation, character, is_proactive=is_proactive
    )
    messages = list(base_messages)
    active_tools = tools.chat_tools()
    produced: list[str] = []
    voice_sent = False
    image_sent = False

    try:
        for round_i in range(settings.tool_max_rounds + 1):
            # On the final allowed round, drop tools to force a text answer.
            use_tools = active_tools if round_i < settings.tool_max_rounds else None
            round_content: list[str] = []
            completion: dict | None = None
            async for ev in openrouter.stream_turn(
                messages, temperature=CHAT_TEMPERATURE, tools=use_tools
            ):
                if ev["type"] == "content":
                    if ev["text"]:
                        round_content.append(ev["text"])
                        produced.append(ev["text"])
                        if not settings.pacing_enabled:
                            yield {"type": "delta", "text": ev["text"]}
                elif ev["type"] == "complete":
                    completion = ev

            tool_calls = completion["tool_calls"] if completion else None
            if not tool_calls:
                break

            messages.append(
                {
                    "role": "assistant",
                    "content": "".join(round_content) or None,
                    "tool_calls": tool_calls,
                }
            )
            for tc in tool_calls:
                fn = tc.get("function") or {}
                name = fn.get("name", "")
                arguments = fn.get("arguments", "")
                logger.info("Tool call (conv=%s): %s %s", conversation.id, name, arguments[:200])
                yield {"type": "tool", "name": name, "arguments": arguments}

                if name == "send_voice_note":
                    transcript = _voice_text(arguments)
                    vmsg = (
                        await _send_voice_note(
                            db, conversation, transcript, is_proactive
                        )
                        if transcript
                        else None
                    )
                    if vmsg is not None:
                        voice_sent = True
                        yield {
                            "type": "voice",
                            "message_id": vmsg.id,
                            "content": vmsg.content,
                            "audio_url": vmsg.audio_url,
                            "is_proactive": is_proactive,
                            "created_at": vmsg.created_at.isoformat(),
                        }
                        result = "Voice note delivered to the user."
                    else:
                        result = "Voice note couldn't be sent; reply with text instead."
                elif name == "send_image":
                    description, caption = _image_args(arguments)
                    imsg = (
                        await _send_image(
                            db, conversation, character, description, caption, is_proactive
                        )
                        if description
                        else None
                    )
                    if imsg is not None:
                        image_sent = True
                        yield {
                            "type": "image",
                            "message_id": imsg.id,
                            "content": imsg.content,
                            "image_url": imsg.image_url,
                            "is_proactive": is_proactive,
                            "created_at": imsg.created_at.isoformat(),
                        }
                        result = "Picture delivered to the user."
                    else:
                        result = "Picture couldn't be sent; reply with text instead."
                elif name == "start_visit":
                    scene = _visit_scene(arguments)
                    await world.start_visit(db, conversation.id, scene)
                    yield {"type": "visit", "state": "started", "scene": scene}
                    result = _VISIT_STARTED_RESULT
                elif name == "end_visit":
                    await world.end_visit(db, conversation.id)
                    yield {"type": "visit", "state": "ended", "scene": ""}
                    result = _VISIT_ENDED_RESULT
                else:
                    result = await tools.execute_tool(name, arguments)

                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": tc.get("id", ""),
                        "content": result,
                    }
                )
    except Exception:  # noqa: BLE001
        logger.exception("streaming failed (conv=%s)", conversation.id)
        if not produced and not voice_sent and not image_sent:
            # Resilient fallback (e.g. model rejects tools): plain answer.
            try:
                async for delta in openrouter.stream_chat(
                    base_messages, temperature=CHAT_TEMPERATURE
                ):
                    produced.append(delta)
                    if not settings.pacing_enabled:
                        yield {"type": "delta", "text": delta}
            except Exception:  # noqa: BLE001
                logger.exception("fallback stream failed (conv=%s)", conversation.id)

    content = "".join(produced).strip()
    if not content:
        if voice_sent or image_sent:
            # The voice note / picture is the whole reply; nothing more to persist.
            yield {"type": "done", "message_id": None, "content": "", "media_only": True}
            return
        logger.warning("Empty reply (conv=%s)", conversation.id)
        yield {"type": "error", "detail": "empty_response"}
        return

    # Deliver as paced bubbles with typing pauses (the human-feeling path).
    if settings.pacing_enabled:
        for bubble in _split_bubbles(content):
            yield {"type": "typing"}
            await asyncio.sleep(_typing_delay(bubble))
            yield {"type": "bubble", "text": bubble}

    msg = await _persist_assistant(db, conversation, content, is_proactive)
    prompt_builder.log_reply(conversation, content)
    logger.info(
        "Reply persisted (conv=%s, msg=%s, chars=%d)",
        conversation.id,
        msg.id,
        len(content),
    )
    yield {
        "type": "done",
        "message_id": msg.id,
        "content": content,
        "is_proactive": is_proactive,
        "created_at": msg.created_at.isoformat(),
    }


async def generate_reply(
    db: AsyncSession,
    conversation: Conversation,
    character: Character,
    *,
    is_proactive: bool = False,
    delayed: bool = False,
    callback: str = "",
    event: str = "",
) -> Message | None:
    """Non-streaming generation (proactive worker + deferred-reply dispatch +
    scheduled callbacks), with the same agentic tool loop as the streaming path."""
    base_messages = await prompt_builder.build_chat_messages(
        db,
        conversation,
        character,
        is_proactive=is_proactive,
        delayed=delayed,
        callback=callback,
        event=event,
    )
    messages = list(base_messages)
    active_tools = tools.chat_tools()
    content = ""
    last_voice: Message | None = None
    last_image: Message | None = None
    try:
        for round_i in range(settings.tool_max_rounds + 1):
            use_tools = active_tools if round_i < settings.tool_max_rounds else None
            turn = await openrouter.complete_turn(
                messages, temperature=CHAT_TEMPERATURE, tools=use_tools
            )
            tool_calls = turn["tool_calls"]
            if not tool_calls:
                content = turn["content"]
                break
            messages.append(
                {
                    "role": "assistant",
                    "content": turn["content"] or None,
                    "tool_calls": tool_calls,
                }
            )
            for tc in tool_calls:
                fn = tc.get("function") or {}
                name = fn.get("name", "")
                arguments = fn.get("arguments", "")
                if name == "send_voice_note":
                    transcript = _voice_text(arguments)
                    vmsg = (
                        await _send_voice_note(
                            db, conversation, transcript, is_proactive
                        )
                        if transcript
                        else None
                    )
                    if vmsg is not None:
                        last_voice = vmsg
                        result = "Voice note delivered to the user."
                    else:
                        result = "Voice note couldn't be sent; reply with text instead."
                elif name == "send_image":
                    description, caption = _image_args(arguments)
                    imsg = (
                        await _send_image(
                            db, conversation, character, description, caption, is_proactive
                        )
                        if description
                        else None
                    )
                    if imsg is not None:
                        last_image = imsg
                        result = "Picture delivered to the user."
                    else:
                        result = "Picture couldn't be sent; reply with text instead."
                elif name == "start_visit":
                    await world.start_visit(db, conversation.id, _visit_scene(arguments))
                    result = _VISIT_STARTED_RESULT
                elif name == "end_visit":
                    await world.end_visit(db, conversation.id)
                    result = _VISIT_ENDED_RESULT
                else:
                    result = await tools.execute_tool(name, arguments)
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": tc.get("id", ""),
                        "content": result,
                    }
                )
    except Exception as exc:  # noqa: BLE001
        logger.warning("generate_reply tool loop failed: %s", exc)
        if not content and last_voice is None and last_image is None:
            try:
                content = await openrouter.complete(
                    base_messages, temperature=CHAT_TEMPERATURE
                )
            except Exception as exc2:  # noqa: BLE001
                logger.warning("generate_reply fallback failed: %s", exc2)
                return None

    content = content.strip()
    if not content:
        # A voice note or picture alone is a complete reply.
        return last_image or last_voice
    prompt_builder.log_reply(conversation, content)
    return await _persist_assistant(db, conversation, content, is_proactive)


async def dispatch_due_replies() -> None:
    """Deliver deferred replies whose time has come (called by the scheduler)."""
    async with AsyncSessionLocal() as db:
        res = await db.execute(
            select(ScheduledMessage)
            .where(
                ScheduledMessage.delivered.is_(False),
                ScheduledMessage.due_at <= utcnow(),
            )
            .order_by(ScheduledMessage.due_at)
        )
        due = list(res.scalars().all())
        for sm in due:
            conversation = await db.get(Conversation, sm.conversation_id)
            character = (
                await db.get(Character, conversation.character_id)
                if conversation
                else None
            )
            sm.delivered = True
            db.add(sm)
            await db.commit()
            if conversation is None or character is None:
                continue
            logger.info("Dispatching deferred reply (conv=%s)", conversation.id)
            msg = await generate_reply(db, conversation, character, delayed=True)
            if msg is not None:
                await run_post_turn(conversation.id, character.id)


async def run_post_turn(conversation_id: int, character_id: int) -> None:
    """After a turn: compact if needed and re-evaluate relationship + mood.

    Runs in its own DB session so it can be scheduled as a background task.
    """
    async with AsyncSessionLocal() as db:
        conversation = await db.get(Conversation, conversation_id)
        character = await db.get(Character, character_id)
        if conversation is None or character is None:
            return
        logger.debug("Post-turn upkeep (conv=%s)", conversation_id)
        try:
            await compaction.maybe_compact(db, conversation, character)
        except Exception:  # noqa: BLE001
            logger.exception("post-turn compaction failed")

        recent = await get_recent_messages(db, conversation_id, limit=8)
        transcript = [{"role": m.role, "content": m.content} for m in recent]
        if not transcript:
            return
        try:
            await trust.update_trust(db, conversation, character, transcript)
        except Exception:  # noqa: BLE001
            logger.exception("post-turn trust update failed")
        # Let the world state catch up to what was just said before mood reads it:
        # the sim still leads on its own schedule, but a clear transition in the
        # chat ("heading out", "going to bed") should land in the state now rather
        # than wait for the hold to expire. world_state.j2 is continuity-biased.
        if settings.world_state_enabled:
            try:
                await world.update_world_state(db, conversation, character)
            except Exception:  # noqa: BLE001
                logger.exception("post-turn world update failed")
        try:
            await mood.update_mood(db, conversation, character, transcript)
        except Exception:  # noqa: BLE001
            logger.exception("post-turn mood update failed")
