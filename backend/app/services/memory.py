import logging
import math
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .. import openrouter
from ..config import settings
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


def _norm_subject(raw) -> str:
    return "self" if str(raw or "").strip().lower() == "self" else "user"


async def get_memories(
    db: AsyncSession,
    conversation_id: int,
    limit: int = 40,
    subject: str | None = None,
) -> list[Memory]:
    q = select(Memory).where(Memory.conversation_id == conversation_id)
    if subject is not None:
        q = q.where(Memory.subject == subject)
    q = q.order_by(Memory.importance.desc(), Memory.created_at.desc()).limit(limit)
    res = await db.execute(q)
    return list(res.scalars().all())


# ---------- semantic retrieval ----------
def _cosine(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return -1.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0.0 or nb == 0.0:
        return -1.0
    return dot / (na * nb)


def _has_vec(m: Memory) -> bool:
    return isinstance(m.embedding, list) and len(m.embedding) > 0


async def _embed_query(text: str) -> list[float] | None:
    text = (text or "").strip()
    if not text:
        return None
    try:
        vecs = await openrouter.embed([text[:2000]])
    except Exception as exc:  # noqa: BLE001
        logger.warning("query embedding failed: %s", exc)
        return None
    return vecs[0] if vecs else None


async def _ensure_embeddings(
    db: AsyncSession, mems: list[Memory], cap: int = 24
) -> None:
    """Lazily backfill embeddings for memories that don't have one yet (e.g.
    rows written before retrieval was enabled). Capped per call."""
    missing = [m for m in mems if not _has_vec(m)][:cap]
    if not missing:
        return
    try:
        vecs = await openrouter.embed([m.content for m in missing])
    except Exception as exc:  # noqa: BLE001
        logger.warning("embedding backfill failed: %s", exc)
        return
    for m, v in zip(missing, vecs):
        m.embedding = v
        db.add(m)
    await db.commit()


async def get_relevant_memories(
    db: AsyncSession, conversation_id: int, query_text: str
) -> list[Memory]:
    """Memories to inject for the current context: ALL self-facts (few, needed
    for self-consistency) plus a hybrid selection of user-facts — the most
    important ones always, plus the most semantically relevant to `query_text`.

    Falls back to plain importance-ranked memories if retrieval is disabled or
    embeddings are unavailable, so a provider hiccup never breaks a chat turn."""
    all_mems = await get_memories(db, conversation_id, limit=200)
    if not settings.memory_retrieval_enabled:
        return all_mems

    self_mems = [m for m in all_mems if m.subject == "self"]
    user_mems = [m for m in all_mems if m.subject != "self"]
    top_k = settings.memory_retrieval_top_k
    always_n = settings.memory_always_top_n

    if len(user_mems) <= top_k + always_n:
        return all_mems  # everything fits; no need to rank

    by_importance = sorted(
        user_mems, key=lambda m: (m.importance, m.created_at), reverse=True
    )
    selected: dict[int, Memory] = {m.id: m for m in by_importance[:always_n]}

    qvec = await _embed_query(query_text)
    if qvec is not None:
        await _ensure_embeddings(db, user_mems)
        scored = [
            (_cosine(qvec, m.embedding), m) for m in user_mems if _has_vec(m)
        ]
        scored.sort(key=lambda t: t[0], reverse=True)
        for _, m in scored[:top_k]:
            selected[m.id] = m
    else:
        # No usable query vector — top up with importance ranking.
        for m in by_importance[: always_n + top_k]:
            selected[m.id] = m

    chosen = sorted(selected.values(), key=lambda m: m.importance, reverse=True)
    return self_mems + chosen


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
        existing=[{"content": m.content, "subject": m.subject} for m in existing],
        transcript=transcript,
        **timeutil.format_now(),
    )
    try:
        result = await openrouter.complete_json(
            [{"role": "user", "content": prompt}], temperature=0.2, tag="memory"
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("memory extraction failed: %s", exc)
        return 0

    items = list(result.get("memories") or [])
    seen = {_norm(c) for c in existing_contents}

    # Contradiction guard: apply corrections to existing memories in place
    # rather than letting a stale fact coexist with its replacement.
    updated = 0
    to_embed: list[Memory] = []  # new/changed memories needing a fresh embedding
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
        if upd.get("subject"):
            target.subject = _norm_subject(upd["subject"])
        if upd.get("category"):
            target.category = str(upd["category"])[:64]
        try:
            target.importance = max(1, min(10, int(upd.get("importance", target.importance))))
        except (TypeError, ValueError):
            pass
        db.add(target)
        to_embed.append(target)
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
        mem = Memory(
            conversation_id=conversation.id,
            content=content,
            subject=_norm_subject(item.get("subject")),
            category=str(item.get("category") or "general")[:64],
            importance=importance,
            due_at=_parse_due_at(item.get("due_at")),
        )
        db.add(mem)
        to_embed.append(mem)
        added += 1

    # Embed new/changed memories so they're retrievable by similarity. Best
    # effort — a provider hiccup must not lose the extracted facts.
    if to_embed and settings.memory_retrieval_enabled:
        try:
            vecs = await openrouter.embed([m.content for m in to_embed])
            for m, v in zip(to_embed, vecs):
                m.embedding = v
        except Exception as exc:  # noqa: BLE001
            logger.warning("memory embedding failed: %s", exc)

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
