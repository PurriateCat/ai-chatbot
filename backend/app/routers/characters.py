import json

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import StreamingResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..database import get_db
from ..deps import get_current_user
from ..models import Character, Conversation, CreationSession, User
from ..schemas import (
    CharacterDetail,
    CharacterSummary,
    CreatorFinalizeResponse,
    CreatorMessageRequest,
    CreatorStartResponse,
)
from ..services import character_creator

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
        conversation_id=conversation.id,
        created_at=character.created_at,
        persona_prompt=character.persona_prompt,
    )
