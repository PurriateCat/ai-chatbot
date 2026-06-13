from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # OpenRouter
    openrouter_api_key: str = ""
    openrouter_model: str = "x-ai/grok-4.20"
    openrouter_base_url: str = "https://openrouter.ai/api/v1"
    openrouter_app_url: str = "http://localhost:5173"
    openrouter_app_title: str = "Character AI Chat"

    # Database
    database_url: str = "postgresql+asyncpg://charai:charai@db:5432/charai"

    # Auth
    jwt_secret: str = "change-me-to-a-long-random-string"
    jwt_algorithm: str = "HS256"
    access_token_expire_minutes: int = 60 * 24 * 7

    # Behaviour
    timezone: str = "Europe/Berlin"
    compaction_every_messages: int = 15
    keep_recent_messages: int = 4
    proactive_check_interval_seconds: int = 60
    proactive_min_silence_seconds: int = 900
    proactive_max_streak: int = 3

    # Relationship (trust) pacing: hard caps on how far any dimension can move in
    # a single turn, so closeness builds slowly and steadily. Asymmetric on
    # purpose — trust/affection are slow to earn but can drop faster when the
    # user is hurtful (like real relationships).
    trust_max_rise_per_turn: int = 3
    trust_max_drop_per_turn: int = 8
    # Long-term feelings cool toward neutral when not reinforced, so the
    # relationship "breathes" instead of only ratcheting up. Half-life in DAYS:
    # long, so active daily chats barely decay but absence gradually cools things.
    trust_decay_enabled: bool = True
    trust_decay_half_life_days: float = 10.0

    # World-state simulation
    world_state_enabled: bool = True
    # The character's status holds until a model-predicted clock time, then a new
    # state is generated. These clamp that predicted hold so a state never churns
    # too fast nor freezes forever. The min also doubles as the fallback hold when
    # the model gives no usable time.
    world_state_min_hold_seconds: int = 1800  # 30 min — floor + fallback
    world_state_max_hold_seconds: int = 28800  # 8 h — ceiling (covers sleep)
    # How often due (delayed) replies are dispatched
    dispatch_interval_seconds: int = 15
    # Cap on how long a reply can be delayed (keeps it demoable)
    max_reply_delay_seconds: int = 180
    # Replies due sooner than this are streamed live instead of scheduled
    immediate_reply_threshold_seconds: int = 8
    # Skip world updates for conversations idle longer than this
    world_state_active_window_seconds: int = 86400

    # Visit mode (character invites the user over; chat shifts to in-person).
    # Lives on the world state, so it needs WORLD_STATE_ENABLED too.
    visit_mode_enabled: bool = True
    # Auto-end a visit left open this long (safety net if end_visit is missed)
    visit_max_hours: float = 6.0

    # Tool / agent abilities (web search & fetch)
    tools_enabled: bool = True
    tool_max_rounds: int = 4
    web_search_max_results: int = 5
    web_fetch_max_chars: int = 4000
    tool_http_timeout: int = 20

    # Text-to-speech (character voice notes)
    tts_enabled: bool = True
    openrouter_tts_model: str = "x-ai/grok-voice-tts-1.0"
    tts_voice: str = "default"
    tts_format: str = "mp3"
    media_dir: str = "/app/media"

    # Human-like message pacing (typing indicator + multi-bubble delays)
    pacing_enabled: bool = True
    typing_chars_per_second: float = 18.0
    typing_min_seconds: float = 0.8
    typing_max_seconds: float = 5.0

    # Short-term mood (separate from long-term trust; decays toward neutral)
    mood_enabled: bool = True
    mood_half_life_hours: float = 4.0

    # The character's own life: between chats it "experiences" notable events
    # (a studio session, a rough day, something that reminds it of the user),
    # so it answers consistently about its day and can reach out about something
    # genuinely on its mind. See services/events.py.
    life_events_enabled: bool = True
    # Min gap between generated events per conversation (so it isn't a firehose).
    life_event_min_interval_seconds: int = 10800  # 3 h
    # Chance an eligible sweep tick actually rolls an event — keeps it organic,
    # not clockwork. Most ticks produce nothing.
    life_event_generation_chance: float = 0.4
    # How many recent events to inject into the chat prompt (for consistency).
    life_event_recent_count: int = 4
    # Events older than this aren't injected or proactively shared (stale life).
    life_event_max_age_hours: int = 72
    # Only events at least this emotionally notable get proactively shared.
    life_event_min_valence_to_share: int = 40

    # Scheduled callbacks (character follows up on time-bound plans)
    callbacks_enabled: bool = True
    # Don't interrupt: only follow up if the chat has been idle this long
    callback_min_idle_seconds: int = 120
    # Drop follow-ups that became this stale (e.g. user was away for days)
    callback_max_age_hours: int = 72

    # Avatar / image generation
    image_model: str = "x-ai/grok-imagine-image-quality"
    avatar_size: str = "1024x1024"
    avatar_enabled: bool = True
    # Let the character send generated pictures in chat (send_image tool)
    image_tool_enabled: bool = True

    # User image uploads (vision). The user can attach a picture to a message; it
    # is inlined into the chat prompt as a base64 data-URI so the model can see
    # it. Requires OPENROUTER_MODEL to be a vision-capable model.
    vision_enabled: bool = True
    upload_max_bytes: int = 8 * 1024 * 1024  # 8 MB

    # Semantic memory retrieval (embeddings). Instead of injecting every memory,
    # inject the most relevant ones for the current context. Defaults reuse the
    # OpenRouter creds; if that provider doesn't serve /embeddings, point
    # EMBEDDING_BASE_URL/EMBEDDING_API_KEY at an OpenAI-compatible embeddings API.
    memory_retrieval_enabled: bool = True
    embedding_model: str = "text-embedding-3-small"
    embedding_base_url: str = ""  # falls back to openrouter_base_url
    embedding_api_key: str = ""  # falls back to openrouter_api_key
    # How many semantically-relevant user memories to inject, plus how many of
    # the most important ones to always include regardless of the topic.
    memory_retrieval_top_k: int = 8
    memory_always_top_n: int = 3

    # CORS
    cors_origins: str = "http://localhost:5173,http://localhost:8080"

    # Logging
    log_level: str = "INFO"
    log_json: bool = False
    # Dump the full assembled chat prompt (system + persona + memory + history)
    # and the generated reply to the logs (logger "app.prompt"). Verbose; for
    # debugging what the model actually sees. Off by default.
    log_prompts: bool = False

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]

    @property
    def embedding_base(self) -> str:
        return self.embedding_base_url or self.openrouter_base_url

    @property
    def embedding_key(self) -> str:
        return self.embedding_api_key or self.openrouter_api_key


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
