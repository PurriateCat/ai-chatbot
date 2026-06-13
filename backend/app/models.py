from datetime import datetime, timezone

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .database import Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String(320), unique=True, index=True)
    hashed_password: Mapped[str] = mapped_column(String(255))
    display_name: Mapped[str] = mapped_column(String(120), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    characters: Mapped[list["Character"]] = relationship(back_populates="user")


class Character(Base):
    __tablename__ = "characters"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    name: Mapped[str] = mapped_column(String(120))
    appearance: Mapped[str] = mapped_column(Text, default="")
    persona_prompt: Mapped[str] = mapped_column(Text, default="")
    greeting: Mapped[str] = mapped_column(Text, default="")
    # Generated anime-style avatar. Empty until background generation completes.
    avatar_url: Mapped[str] = mapped_column(String(512), default="")
    # Fixed random seed so re-generation always produces the same look.
    avatar_seed: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    user: Mapped["User"] = relationship(back_populates="characters")
    conversation: Mapped["Conversation"] = relationship(
        back_populates="character", uselist=False
    )


class Conversation(Base):
    __tablename__ = "conversations"

    id: Mapped[int] = mapped_column(primary_key=True)
    character_id: Mapped[int] = mapped_column(
        ForeignKey("characters.id"), unique=True, index=True
    )
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)

    summary: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    last_message_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow
    )
    last_message_role: Mapped[str] = mapped_column(String(16), default="")
    last_user_message_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # Consecutive assistant/proactive messages without a user reply.
    proactive_streak: Mapped[int] = mapped_column(Integer, default=0)
    last_proactive_check_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    character: Mapped["Character"] = relationship(back_populates="conversation")
    messages: Mapped[list["Message"]] = relationship(
        back_populates="conversation", order_by="Message.id"
    )


class Message(Base):
    __tablename__ = "messages"

    id: Mapped[int] = mapped_column(primary_key=True)
    conversation_id: Mapped[int] = mapped_column(
        ForeignKey("conversations.id"), index=True
    )
    role: Mapped[str] = mapped_column(String(16))  # user | assistant
    content: Mapped[str] = mapped_column(Text)
    # Set for voice notes: relative URL of the synthesized audio. content holds
    # the spoken transcript.
    audio_url: Mapped[str] = mapped_column(String(512), default="")
    # Set for picture messages: relative URL of the generated image. content
    # holds the optional caption.
    image_url: Mapped[str] = mapped_column(String(512), default="")
    is_proactive: Mapped[bool] = mapped_column(Boolean, default=False)
    # True once this message has been folded into the conversation summary.
    compacted: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    conversation: Mapped["Conversation"] = relationship(back_populates="messages")


class Memory(Base):
    """Durable, persona-relevant facts that survive compaction."""

    __tablename__ = "memories"

    id: Mapped[int] = mapped_column(primary_key=True)
    conversation_id: Mapped[int] = mapped_column(
        ForeignKey("conversations.id"), index=True
    )
    content: Mapped[str] = mapped_column(Text)
    # Who the fact is about: "user" (things the character knows about them) or
    # "self" (things the character has established about itself — its job,
    # hobbies, background — kept for consistency).
    subject: Mapped[str] = mapped_column(String(16), default="user", index=True)
    category: Mapped[str] = mapped_column(String(64), default="general")
    importance: Mapped[int] = mapped_column(Integer, default=5)  # 1..10
    # For time-bound plans worth checking in on (interview, date, trip…):
    # when a follow-up would feel natural, and whether it already happened.
    due_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, index=True
    )
    followed_up: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    # Embedding of `content` for semantic retrieval (stored as a JSON float
    # array; cosine similarity is computed in Python). Nullable: old rows and
    # rows written while embeddings are disabled simply have none.
    embedding: Mapped[list | None] = mapped_column(JSON, nullable=True)


class TrustState(Base):
    """Multi-dimensional relationship state, freely interpreted by the model."""

    __tablename__ = "trust_states"

    id: Mapped[int] = mapped_column(primary_key=True)
    conversation_id: Mapped[int] = mapped_column(
        ForeignKey("conversations.id"), unique=True, index=True
    )
    # { "trust": float, "affection": float, ... } each in [-100, 100]
    dimensions: Mapped[dict] = mapped_column(JSON, default=dict)
    rationale: Mapped[str] = mapped_column(Text, default="")
    # Computed stage label derived from dimensions: stranger → acquaintance →
    # friend → close friend → intimate, or strained / estranged when negative.
    phase: Mapped[str] = mapped_column(String(32), default="stranger")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class WorldState(Base):
    """A lightweight simulation of what the character is doing right now."""

    __tablename__ = "world_states"

    id: Mapped[int] = mapped_column(primary_key=True)
    conversation_id: Mapped[int] = mapped_column(
        ForeignKey("conversations.id"), unique=True, index=True
    )
    # available | busy | away | asleep
    availability: Mapped[str] = mapped_column(String(16), default="available")
    activity: Mapped[str] = mapped_column(String(255), default="just hanging out")
    location: Mapped[str] = mapped_column(String(255), default="")
    mood: Mapped[str] = mapped_column(String(120), default="neutral")
    note: Mapped[str] = mapped_column(Text, default="")
    busy_until: Mapped[str] = mapped_column(String(32), default="")
    # When the current state is expected to naturally change. The world sweep
    # leaves the state untouched until this passes, so the character's status
    # holds for a believable stretch instead of churning every few minutes.
    valid_until: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # A short rolling log of recent past states (most recent last), fed back into
    # the next generation for continuity. List of
    # {"at": "HH:MM", "activity", "availability", "mood"}.
    history: Mapped[list] = mapped_column(JSON, default=list)
    # Visit mode: the character has invited the user over and they're now
    # "together in person". Freezes the background world and flips the chat
    # framing from texting to an in-person scene until the visit ends.
    user_present: Mapped[bool] = mapped_column(Boolean, default=False)
    visit_note: Mapped[str] = mapped_column(String(255), default="")
    visit_started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class ScheduledMessage(Base):
    """A character reply that was deferred because they were unavailable."""

    __tablename__ = "scheduled_messages"

    id: Mapped[int] = mapped_column(primary_key=True)
    conversation_id: Mapped[int] = mapped_column(
        ForeignKey("conversations.id"), index=True
    )
    due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    delivered: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    reason: Mapped[str] = mapped_column(String(255), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class MoodState(Base):
    """Short-term affect that decays toward neutral — distinct from TrustState."""

    __tablename__ = "mood_states"

    id: Mapped[int] = mapped_column(primary_key=True)
    conversation_id: Mapped[int] = mapped_column(
        ForeignKey("conversations.id"), unique=True, index=True
    )
    # { "mood": float, "energy": float, "tension": float } each in [-100, 100]
    dimensions: Mapped[dict] = mapped_column(JSON, default=dict)
    label: Mapped[str] = mapped_column(String(64), default="neutral")
    rationale: Mapped[str] = mapped_column(Text, default="")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class Interest(Base):
    """Topics the user engages with, extracted during compaction."""

    __tablename__ = "interests"

    id: Mapped[int] = mapped_column(primary_key=True)
    conversation_id: Mapped[int] = mapped_column(
        ForeignKey("conversations.id"), index=True
    )
    topic: Mapped[str] = mapped_column(String(120))
    # Cumulative engagement score; incremented each time the topic recurs.
    score: Mapped[int] = mapped_column(Integer, default=1)
    last_seen: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class LifeEvent(Base):
    """A notable thing that 'happened' in the character's life between chats.

    The character has an inner life that continues when the user is away
    (`services/events.py` generates these from the persona + world history,
    primed with what it knows about the user). Two payoffs: (1) when asked about
    their day the character draws on real, consistent events instead of
    confabulating; (2) an emotionally notable event connected to the user can
    motivate a proactive reach-out ("had a track at the studio that reminded me
    of our battle…"). Events age out — they're episodic, unlike the durable
    `self` rows in `Memory`.
    """

    __tablename__ = "life_events"

    id: Mapped[int] = mapped_column(primary_key=True)
    conversation_id: Mapped[int] = mapped_column(
        ForeignKey("conversations.id"), index=True
    )
    # First-person recollection, e.g. "Had a rough session at the studio today".
    summary: Mapped[str] = mapped_column(Text)
    # Emotional weight, -100 (rough) .. +100 (great), 0 neutral.
    valence: Mapped[int] = mapped_column(Integer, default=0)
    # What about the user this connects to, if anything (free text; drives the
    # "thought of you" reach-out). Empty when it's just colour for their day.
    relates_to: Mapped[str] = mapped_column(String(255), default="")
    # The model's judgement that this is worth bringing up to the user unprompted.
    worth_sharing: Mapped[bool] = mapped_column(Boolean, default=False)
    # True once the character has proactively told the user about it.
    shared: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    happened_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, index=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class CreationSession(Base):
    """The interview conversation with the character-creator agent."""

    __tablename__ = "creation_sessions"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    # list of {"role": "user"|"assistant", "content": str}
    messages: Mapped[list] = mapped_column(JSON, default=list)
    completed: Mapped[bool] = mapped_column(Boolean, default=False)
    character_id: Mapped[int | None] = mapped_column(
        ForeignKey("characters.id"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
