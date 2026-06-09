import logging
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .. import openrouter
from ..models import Character, Conversation, Interest, Memory
from . import timeutil
from .templates import render

logger = logging.getLogger(__name__)


def _norm(s: str | None) -> str:
    return (s or "").strip().lower()


def _match_existing(existing: list[Memory], old: str) -> Memory | None:
    """Find the existing memory a correction refers to (exact, then loose)."""
    target = _norm(old)
    if not target:
        return None
    for m in existing:
        if _norm(m.content) == target:
            return m
    for m in existing:
        nm = _norm(m.content)
        if nm and (target in nm or nm in target):
            return m
    return None


def _parse_due_at(raw) -> datetime | None:
    if not raw or not isinstance(raw, str):
        return None
    try:
        dt = datetime.fromisoformat(raw.strip())
    except ValueError:
        return None
    # Treat naive timestamps as the character's local timezone, store as UTC.
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timeutil.get_tz())
    return timeutil.as_utc(dt)


async def get_memories(
    db: AsyncSession, conversation_id: int, limit: int = 40
) -> list[Memory]:
    res = await db.execute(
        select(Memory)
        .where(Memory.conversation_id == conversation_id)
        .order_by(Memory.importance.desc(), Memory.created_at.desc())
        .limit(limit)
    )
    return list(res.scalars().all())


async def get_interests(
    db: AsyncSession, conversation_id: int, limit: int = 8
) -> list[Interest]:
    res = await db.execute(
        select(Interest)
        .where(Interest.conversation_id == conversation_id, Interest.score > 0)
        .order_by(Interest.score.desc(), Interest.last_seen.desc())
        .limit(limit)
    )
    return list(res.scalars().all())


async def _update_interests(
    db: AsyncSession, conversation_id: int, raw: list[dict]
) -> None:
    """Upsert interest scores from a list of {topic, sentiment} dicts."""
    now = datetime.now(timezone.utc)
    for item in raw:
        topic = (item.get("topic") or "").strip().lower()[:120]
        if not topic:
            continue
        sentiment = (item.get("sentiment") or "positive").strip().lower()
        delta = -1 if sentiment == "negative" else 1

        res = await db.execute(
            select(Interest).where(
                Interest.conversation_id == conversation_id,
                Interest.topic == topic,
            )
        )
        existing = res.scalar_one_or_none()
        if existing:
            existing.score = max(0, existing.score + delta)
            existing.last_seen = now
            db.add(existing)
        elif delta > 0:
            db.add(Interest(conversation_id=conversation_id, topic=topic, score=1))


async def extract_memories(
    db: AsyncSession,
    conversation: Conversation,
    character: Character,
    transcript: list[dict],
) -> int:
    """Pull durable facts out of a transcript chunk and persist new ones."""
    existing = await get_memories(db, conversation.id, limit=100)
    existing_contents = [m.content for m in existing]

    prompt = render(
        "memory_extraction.j2",
        character_name=character.name,
        existing=existing_contents,
        transcript=transcript,
        **timeutil.format_now(),
    )
    try:
        result = await openrouter.complete_json(
            [{"role": "user", "content": prompt}], temperature=0.2
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("memory extraction failed: %s", exc)
        return 0

    items = list(result.get("memories") or [])
    seen = {_norm(c) for c in existing_contents}

    # Contradiction guard: apply corrections to existing memories in place
    # rather than letting a stale fact coexist with its replacement.
    updated = 0
    for upd in result.get("updates") or []:
        new = (upd.get("content") or "").strip()
        if not new:
            continue
        target = _match_existing(existing, upd.get("old") or "")
        if target is None:
            # Nothing to replace — fold it in as a normal new memory.
            items.append(upd)
            continue
        seen.discard(_norm(target.content))
        target.content = new
        if upd.get("category"):
            target.category = str(upd["category"])[:64]
        try:
            target.importance = max(1, min(10, int(upd.get("importance", target.importance))))
        except (TypeError, ValueError):
            pass
        db.add(target)
        seen.add(_norm(new))
        updated += 1

    added = 0
    for item in items:
        content = (item.get("content") or "").strip()
        if not content or _norm(content) in seen:
            continue
        seen.add(_norm(content))
        importance = item.get("importance", 5)
        try:
            importance = max(1, min(10, int(importance)))
        except (TypeError, ValueError):
            importance = 5
        db.add(
            Memory(
                conversation_id=conversation.id,
                content=content,
                category=str(item.get("category") or "general")[:64],
                importance=importance,
                due_at=_parse_due_at(item.get("due_at")),
            )
        )
        added += 1

    raw_interests = list(result.get("interests") or [])
    if raw_interests:
        await _update_interests(db, conversation.id, raw_interests)

    if added or updated or raw_interests:
        await db.commit()
        logger.info(
            "Memory update (conv=%s): +%d new, %d corrected, %d interest(s)",
            conversation.id,
            added,
            updated,
            len(raw_interests),
        )
    return added
