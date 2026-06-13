import json
import random

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, status
from fastapi.responses import StreamingResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..database import get_db
from ..deps import get_current_user
from ..models import Character, Conversation, CreationSession, User
from ..schemas import (
    AvatarOut,
    AvatarRegenerateRequest,
    CharacterDetail,
    CharacterSummary,
    CreatorFinalizeResponse,
    CreatorMessageRequest,
    CreatorStartResponse,
)
from ..services import avatar, character_creator, character_service

router = APIRouter(prefix="/characters", tags=["characters"])


def _sse(event: dict) -> str:
    return f"data: {json.dumps(event)}\n\n"


async def _get_session(
    db: AsyncSession, session_id: int, user: User
) -> CreationSession:
    session = await db.get(CreationSession, session_id)
    if session is None or session.user_id != user.id:
        raise HTTPException(status_code=404, detail="Creation session not found")
    return session


# ---------- Character creation (interview) ----------
@router.post("/creator", response_model=CreatorStartResponse)
async def start_creator(
    user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)
):
    session = await character_creator.start_session(db, user)
    return CreatorStartResponse(
        session_id=session.id, message=session.messages[0]["content"]
    )


@router.post("/creator/{session_id}/messages")
async def creator_message(
    session_id: int,
    payload: CreatorMessageRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    session = await _get_session(db, session_id, user)
    if session.completed:
        raise HTTPException(status_code=400, detail="This character is already created")

    content = payload.content.strip()
    if not content:
        raise HTTPException(status_code=400, detail="Empty message")

    async def gen():
        async for event in character_creator.stream_agent_reply(db, session, content):
            yield _sse(event)

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.post("/creator/{session_id}/finalize", response_model=CreatorFinalizeResponse)
async def finalize_creator(
    session_id: int,
    background_tasks: BackgroundTasks,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    session = await _get_session(db, session_id, user)
    if session.completed and session.character_id:
        return CreatorFinalizeResponse(character_id=session.character_id)
    user_turns = [m for m in session.messages if m.get("role") == "user"]
    if not user_turns:
        raise HTTPException(
            status_code=400, detail="Tell the agent a bit about the character first"
        )
    character = await character_creator.finalize(db, session, user)
    background_tasks.add_task(avatar.generate_background, character.id)
    return CreatorFinalizeResponse(character_id=character.id)


# ---------- Characters ----------
@router.get("", response_model=list[CharacterSummary])
async def list_characters(
    user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)
):
    res = await db.execute(
        select(Character, Conversation)
        .join(Conversation, Conversation.character_id == Character.id)
        .where(Character.user_id == user.id)
        .order_by(Character.created_at.desc())
    )
    out = []
    for character, conversation in res.all():
        out.append(
            CharacterSummary(
                id=character.id,
                name=character.name,
                appearance=character.appearance,
                greeting=character.greeting,
                avatar_url=character.avatar_url or "",
                conversation_id=conversation.id,
                created_at=character.created_at,
            )
        )
    return out


@router.get("/{character_id}", response_model=CharacterDetail)
async def get_character(
    character_id: int,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    character = await db.get(Character, character_id)
    if character is None or character.user_id != user.id:
        raise HTTPException(status_code=404, detail="Character not found")
    res = await db.execute(
        select(Conversation).where(Conversation.character_id == character.id)
    )
    conversation = res.scalar_one_or_none()
    if conversation is None:
        raise HTTPException(status_code=404, detail="Conversation not found")
    return CharacterDetail(
        id=character.id,
        name=character.name,
        appearance=character.appearance,
        greeting=character.greeting,
        avatar_url=character.avatar_url or "",
        conversation_id=conversation.id,
        created_at=character.created_at,
        persona_prompt=character.persona_prompt,
    )


@router.delete("/{character_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_character(
    character_id: int,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Delete a character and all of its data (conversation, messages, memories,
    relationship state, media files)."""
    character = await db.get(Character, character_id)
    if character is None or character.user_id != user.id:
        raise HTTPException(status_code=404, detail="Character not found")
    await character_service.delete_character(db, character)


@router.post("/{character_id}/avatar", response_model=AvatarOut)
async def regenerate_avatar(
    character_id: int,
    payload: AvatarRegenerateRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Generate a fresh avatar with a new random seed (the studio's "random"
    button). An optional edited appearance is saved on the character so future
    images (chat pictures included) stay consistent with the new look."""
    character = await db.get(Character, character_id)
    if character is None or character.user_id != user.id:
        raise HTTPException(status_code=404, detail="Character not found")

    if payload.appearance is not None and payload.appearance.strip():
        character.appearance = payload.appearance.strip()
    # New seed → a genuinely different face on each regenerate.
    character.avatar_seed = random.randint(0, 2**31 - 1)
    db.add(character)
    await db.commit()

    url = await avatar.generate_and_save(db, character)
    if url is None:
        raise HTTPException(status_code=502, detail="Avatar generation failed")
    return AvatarOut(
        avatar_url=url,
        avatar_seed=character.avatar_seed,
        appearance=character.appearance,
    )
