"""Background simulation of the character's day (a lightweight "world state")
and the deferral of replies when the character is unavailable."""

import logging
import random
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .. import openrouter
from ..config import settings
from ..models import (
    Character,
    Conversation,
    Message,
    ScheduledMessage,
    WorldState,
    utcnow,
)
from . import timeutil
from .templates import render

logger = logging.getLogger(__name__)

VALID_AVAILABILITY = {"available", "busy", "away", "asleep"}

# Base reply delay (seconds) implied by each availability, before jitter + cap.
_DELAY_BASE = {
    "available": 0,
    "busy": 70,
    "away": 150,
    "asleep": 10_000,  # effectively "capped to max"
}


def world_dict(ws: WorldState) -> dict:
    return {
        "activity": ws.activity,
        "availability": ws.availability,
        "location": ws.location,
        "mood": ws.mood,
        "note": ws.note,
        "busy_until": ws.busy_until,
        "user_present": bool(ws.user_present),
        "visit_note": ws.visit_note or "",
    }


async def get_or_create_world_state(
    db: AsyncSession, conversation_id: int
) -> WorldState:
    res = await db.execute(
        select(WorldState).where(WorldState.conversation_id == conversation_id)
    )
    ws = res.scalar_one_or_none()
    if ws is None:
        ws = WorldState(conversation_id=conversation_id)
        db.add(ws)
        await db.commit()
        await db.refresh(ws)
    return ws


def compute_delay(ws: WorldState) -> int:
    """How long (seconds) the character would take to reply, given their state."""
    if not settings.world_state_enabled:
        return 0
    # While the user is visiting in person, the character is right there —
    # replies are always immediate, never deferred.
    if ws.user_present:
        return 0
    base = _DELAY_BASE.get(ws.availability, 0)
    if base <= 0:
        return 0
    jittered = base * random.uniform(0.7, 1.3)
    return int(min(settings.max_reply_delay_seconds, max(1, jittered)))


# ---------- visit mode ----------
async def start_visit(
    db: AsyncSession, conversation_id: int, scene: str = ""
) -> WorldState:
    """Begin an in-person visit: the user is now 'here' with the character."""
    ws = await get_or_create_world_state(db, conversation_id)
    ws.user_present = True
    ws.visit_note = (scene or "")[:255]
    ws.visit_started_at = utcnow()
    # Make the (now frozen) world coherent with being together: fully present,
    # nothing else going on, no "free again at…". The scene lives in visit_note.
    ws.availability = "available"
    ws.activity = "spending time with you in person"
    ws.busy_until = ""
    db.add(ws)
    await db.commit()
    await db.refresh(ws)
    logger.info("Visit started (conv=%s): %s", conversation_id, ws.visit_note)
    return ws


async def end_visit(db: AsyncSession, conversation_id: int) -> WorldState:
    """End an in-person visit; the character is back to texting from afar."""
    ws = await get_or_create_world_state(db, conversation_id)
    ws.user_present = False
    ws.visit_note = ""
    ws.visit_started_at = None
    db.add(ws)
    await db.commit()
    await db.refresh(ws)
    logger.info("Visit ended (conv=%s)", conversation_id)
    return ws


def _visit_is_stale(ws: WorldState) -> bool:
    """A visit left open past VISIT_MAX_HOURS is treated as over (safety net)."""
    if not ws.user_present:
        return False
    started = timeutil.as_utc(ws.visit_started_at)
    if started is None:
        return True
    age_hours = (datetime.now(timezone.utc) - started).total_seconds() / 3600
    return age_hours >= settings.visit_max_hours


# How many past states to keep for continuity context.
_HISTORY_LEN = 4


async def _recent_transcript(
    db: AsyncSession, conversation_id: int, limit: int = 8
) -> list[dict]:
    """The last few chat turns, so the simulated state can reflect what's
    actually going on (e.g. they just said they're heading to the gym)."""
    res = await db.execute(
        select(Message.role, Message.content)
        .where(Message.conversation_id == conversation_id)
        .order_by(Message.id.desc())
        .limit(limit)
    )
    rows = list(reversed(res.all()))
    return [{"role": r, "content": c} for r, c in rows if c]


def _compute_valid_until(hold_until: str) -> datetime:
    """Turn the model's predicted hold time into a UTC datetime, clamped so a
    state can neither churn too fast nor freeze forever."""
    now = datetime.now(timezone.utc)
    floor = now + timedelta(seconds=settings.world_state_min_hold_seconds)
    ceil = now + timedelta(seconds=settings.world_state_max_hold_seconds)
    parsed = timeutil.parse_local_hhmm_to_utc(hold_until)
    if parsed is None:
        parsed = floor  # no usable time → hold for the minimum
    return max(floor, min(ceil, parsed))


async def update_world_state(
    db: AsyncSession, conversation: Conversation, character: Character
) -> WorldState:
    """Advance the character's day one step via the model."""
    ws = await get_or_create_world_state(db, conversation.id)
    # Don't advance the world while the user is visiting — the character's
    # "day" is paused; they're with the user.
    if ws.user_present:
        return ws

    # Snapshot the outgoing state before we overwrite it, for the history log.
    outgoing = {
        "at": timeutil.to_local_hhmm(ws.updated_at),
        "activity": ws.activity,
        "availability": ws.availability,
        "mood": ws.mood,
    }
    transcript = await _recent_transcript(db, conversation.id)

    prompt = render(
        "world_state.j2",
        character_name=character.name,
        persona=character.persona_prompt,
        previous=world_dict(ws),
        previous_hold_until=timeutil.to_local_hhmm(ws.valid_until),
        history=list(ws.history or []),
        transcript=transcript,
        **timeutil.format_now(),
    )
    try:
        result = await openrouter.complete_json(
            [{"role": "user", "content": prompt}], temperature=0.7, tag="world"
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("world state update failed (conv=%s): %s", conversation.id, exc)
        return ws

    avail = result.get("availability")
    if avail in VALID_AVAILABILITY:
        ws.availability = avail
    if result.get("activity"):
        ws.activity = str(result["activity"])[:255]
    ws.location = str(result.get("location") or "")[:255]
    if result.get("mood"):
        ws.mood = str(result["mood"])[:120]
    ws.note = str(result.get("note") or "")
    ws.busy_until = str(result.get("busy_until") or "")[:32]
    ws.valid_until = _compute_valid_until(str(result.get("hold_until") or ""))
    history = list(ws.history or [])
    history.append(outgoing)
    ws.history = history[-_HISTORY_LEN:]
    db.add(ws)
    await db.commit()
    await db.refresh(ws)
    logger.info(
        "World state (conv=%s): %s — %s (holds until %s)",
        conversation.id,
        ws.availability,
        ws.activity,
        timeutil.to_local_hhmm(ws.valid_until),
    )
    return ws


async def world_sweep(db: AsyncSession) -> None:
    """Update world state for recently-active conversations whose state is stale."""
    if not settings.world_state_enabled:
        return
    now = datetime.now(timezone.utc)
    active_after = now - timedelta(seconds=settings.world_state_active_window_seconds)

    res = await db.execute(
        select(Conversation).where(Conversation.last_message_at >= active_after)
    )
    conversations = list(res.scalars().all())
    updated = 0
    for conversation in conversations:
        ws = await get_or_create_world_state(db, conversation.id)
        if ws.user_present:
            # World is frozen during a visit; just retire stale ones.
            if _visit_is_stale(ws):
                await end_visit(db, conversation.id)
            continue
        # The current state holds until its predicted time; leave it be until then
        # (a fresh default state has no valid_until and is generated right away).
        valid_until = timeutil.as_utc(ws.valid_until)
        if valid_until is not None and now < valid_until:
            continue
        character = await db.get(Character, conversation.character_id)
        if character is None:
            continue
        try:
            await update_world_state(db, conversation, character)
            updated += 1
        except Exception:  # noqa: BLE001
            logger.exception("world update failed (conv=%s)", conversation.id)
    if updated:
        logger.debug("World sweep updated %d conversation(s)", updated)


# ---------- deferred replies ----------
async def has_pending_reply(db: AsyncSession, conversation_id: int) -> bool:
    res = await db.execute(
        select(ScheduledMessage.id).where(
            ScheduledMessage.conversation_id == conversation_id,
            ScheduledMessage.delivered.is_(False),
        ).limit(1)
    )
    return res.scalar_one_or_none() is not None


async def schedule_reply(
    db: AsyncSession, conversation: Conversation, delay_seconds: int, reason: str = ""
) -> ScheduledMessage | None:
    """Defer the character's reply. One pending reply per conversation is enough —
    when it fires it will address every message that arrived in the meantime."""
    if await has_pending_reply(db, conversation.id):
        return None
    sm = ScheduledMessage(
        conversation_id=conversation.id,
        due_at=utcnow() + timedelta(seconds=delay_seconds),
        reason=reason[:255],
    )
    db.add(sm)
    await db.commit()
    await db.refresh(sm)
    logger.info(
        "Deferred reply (conv=%s, in ~%ss, reason=%r)",
        conversation.id,
        delay_seconds,
        reason,
    )
    return sm


async def cancel_pending_replies(db: AsyncSession, conversation_id: int) -> None:
    """Mark pending scheduled replies delivered (we're answering live instead)."""
    res = await db.execute(
        select(ScheduledMessage).where(
            ScheduledMessage.conversation_id == conversation_id,
            ScheduledMessage.delivered.is_(False),
        )
    )
    changed = False
    for sm in res.scalars().all():
        sm.delivered = True
        db.add(sm)
        changed = True
    if changed:
        await db.commit()
