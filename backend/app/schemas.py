from datetime import datetime

from pydantic import BaseModel, EmailStr, Field


# ---- Auth ----
class RegisterRequest(BaseModel):
    email: EmailStr
    password: str = Field(min_length=6, max_length=128)
    display_name: str = Field(default="", max_length=120)


class LoginRequest(BaseModel):
    email: EmailStr
    password: str


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"


class UserOut(BaseModel):
    id: int
    email: EmailStr
    display_name: str

    class Config:
        from_attributes = True


# ---- Character creation ----
class CreatorStartResponse(BaseModel):
    session_id: int
    message: str


class CreatorMessageRequest(BaseModel):
    content: str


class CreatorMessageOut(BaseModel):
    role: str
    content: str


class CreatorFinalizeResponse(BaseModel):
    character_id: int


# ---- Characters ----
class CharacterSummary(BaseModel):
    id: int
    name: str
    appearance: str
    greeting: str
    conversation_id: int
    created_at: datetime


class CharacterDetail(CharacterSummary):
    persona_prompt: str


# ---- Chat ----
class MessageOut(BaseModel):
    id: int
    role: str
    content: str
    audio_url: str = ""
    is_proactive: bool
    created_at: datetime

    class Config:
        from_attributes = True


class SendMessageRequest(BaseModel):
    content: str


class TrustOut(BaseModel):
    dimensions: dict
    rationale: str
    relationship_phase: str = "stranger"
    updated_at: datetime | None = None
    mood: dict = {}
    mood_label: str = ""


class MemoryOut(BaseModel):
    id: int
    content: str
    category: str
    importance: int

    class Config:
        from_attributes = True


class InterestOut(BaseModel):
    id: int
    topic: str
    score: int

    class Config:
        from_attributes = True


class WorldOut(BaseModel):
    enabled: bool
    availability: str
    activity: str
    location: str
    mood: str
    busy_until: str
    note: str
