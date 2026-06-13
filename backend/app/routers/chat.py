import json

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.background import BackgroundTask

from ..config import settings
from ..database import get_db
from ..deps import get_current_user
from ..models import Character, Conversation, Message, User
from ..schemas import (
    InterestOut,
    LifeEventOut,
    MemoryOut,
    MessageOut,
    SendMessageRequest,
    TrustOut,
    WorldOut,
)
from ..services import chat_service, events, mood, uploads, world
from ..services.memory import get_interests, get_memories
from ..services.trust import current_trust, get_or_create_trust

router = APIRouter(prefix="/conversations", tags=["chat"])


def _sse(event: dict) -> str:
    return f"data: {json.dumps(event)}\n\n"


# Discourage any intermediary (nginx, proxies) from buffering the SSE stream.
SSE_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}


async def _get_conversation(
    db: AsyncSession, conversation_id: int, user: User
) -> tuple[Conversation, Character]:
    conversation = await db.get(Conversation, conversation_id)
    if conversation is None or conversation.user_id != user.id:
        raise HTTPException(status_code=404, detail="Conversation not found")
    character = await db.get(Character, conversation.character_id)
    if character is None:
        raise HTTPException(status_code=404, detail="Character not found")
    return conversation, character


@router.get("/{conversation_id}/messages", response_model=list[MessageOut])
async def list_messages(
    conversation_id: int,
    after: int | None = None,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    conversation, _ = await _get_conversation(db, conversation_id, user)
    q = select(Message).where(Message.conversation_id == conversation.id)
    if after is not None:
        q = q.where(Message.id > after)
    q = q.order_by(Message.id)
    res = await db.execute(q)
    return list(res.scalars().all())


@router.post("/{conversation_id}/messages")
async def send_message(
    conversation_id: int,
    payload: SendMessageRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    conversation, character = await _get_conversation(db, conversation_id, user)
    content = payload.content.strip()

    image_url = ""
    if payload.image_data:
        if not settings.vision_enabled:
            raise HTTPException(status_code=400, detail="Image upload is disabled")
        image_url, err = await uploads.store_data_uri(payload.image_data)
        if err:
            raise HTTPException(status_code=400, detail=err)

    if not content and not image_url:
        raise HTTPException(status_code=400, detail="Empty message")

    user_msg = await chat_service.add_user_message(
        db, conversation, content, image_url=image_url
    )
    user_event = {
        "type": "user",
        "message_id": user_msg.id,
        "image_url": user_msg.image_url,
        "created_at": user_msg.created_at.isoformat(),
    }

    # Is the character available to reply now, or are they "out and about"?
    delay = 0
    ws_dict = None
    if settings.world_state_enabled:
        ws = await world.get_or_create_world_state(db, conversation.id)
        ws_dict = world.world_dict(ws)
        delay = world.compute_delay(ws)

    if delay > settings.immediate_reply_threshold_seconds:
        # Defer the reply; the scheduler will generate and the client will poll.
        await world.schedule_reply(
            db, conversation, delay, reason=ws_dict["activity"] if ws_dict else ""
        )

        async def gen_delayed():
            yield _sse(user_event)
            yield _sse(
                {
                    "type": "delayed",
                    "eta_seconds": delay,
                    "availability": ws_dict["availability"],
                    "activity": ws_dict["activity"],
                    "busy_until": ws_dict.get("busy_until", ""),
                }
            )

        return StreamingResponse(
            gen_delayed(), media_type="text/event-stream", headers=SSE_HEADERS
        )

    # Available → answer live. Cancel any stale deferral first.
    if settings.world_state_enabled:
        await world.cancel_pending_replies(db, conversation.id)

    async def gen():
        yield _sse(user_event)
        async for event in chat_service.stream_reply(db, conversation, character):
            yield _sse(event)

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers=SSE_HEADERS,
        background=BackgroundTask(
            chat_service.run_post_turn, conversation.id, character.id
        ),
    )


@router.get("/{conversation_id}/trust", response_model=TrustOut)
async def get_trust(
    conversation_id: int,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    conversation, _ = await _get_conversation(db, conversation_id, user)
    state = await get_or_create_trust(db, conversation.id)
    trust_now = await current_trust(db, conversation.id)
    current_mood = (
        await mood.current_mood(db, conversation.id)
        if settings.mood_enabled
        else {"dimensions": {}, "label": ""}
    )
    return TrustOut(
        dimensions=trust_now["dimensions"],
        rationale=trust_now["rationale"],
        relationship_phase=trust_now["phase"],
        updated_at=state.updated_at,
        mood=current_mood["dimensions"],
        mood_label=current_mood["label"],
    )


@router.get("/{conversation_id}/memories", response_model=list[MemoryOut])
async def list_memories(
    conversation_id: int,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    conversation, _ = await _get_conversation(db, conversation_id, user)
    return await get_memories(db, conversation.id)


@router.get("/{conversation_id}/interests", response_model=list[InterestOut])
async def list_interests(
    conversation_id: int,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    conversation, _ = await _get_conversation(db, conversation_id, user)
    return await get_interests(db, conversation.id)


@router.get("/{conversation_id}/events", response_model=list[LifeEventOut])
async def list_events(
    conversation_id: int,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    conversation, _ = await _get_conversation(db, conversation_id, user)
    return await events.get_recent_events(db, conversation.id, limit=20)


@router.get("/{conversation_id}/world", response_model=WorldOut)
async def get_world(
    conversation_id: int,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    conversation, _ = await _get_conversation(db, conversation_id, user)
    ws = await world.get_or_create_world_state(db, conversation.id)
    return WorldOut(
        enabled=settings.world_state_enabled,
        availability=ws.availability,
        activity=ws.activity,
        location=ws.location,
        mood=ws.mood,
        busy_until=ws.busy_until,
        note=ws.note,
        user_present=bool(ws.user_present),
        visit_note=ws.visit_note or "",
    )
