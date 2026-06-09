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

    # World-state simulation
    world_state_enabled: bool = True
    # How often the character's "day" advances (per conversation)
    world_state_update_interval_seconds: int = 300
    # How often due (delayed) replies are dispatched
    dispatch_interval_seconds: int = 15
    # Cap on how long a reply can be delayed (keeps it demoable)
    max_reply_delay_seconds: int = 180
    # Replies due sooner than this are streamed live instead of scheduled
    immediate_reply_threshold_seconds: int = 8
    # Skip world updates for conversations idle longer than this
    world_state_active_window_seconds: int = 86400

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

    # Scheduled callbacks (character follows up on time-bound plans)
    callbacks_enabled: bool = True
    # Don't interrupt: only follow up if the chat has been idle this long
    callback_min_idle_seconds: int = 120
    # Drop follow-ups that became this stale (e.g. user was away for days)
    callback_max_age_hours: int = 72

    # CORS
    cors_origins: str = "http://localhost:5173,http://localhost:8080"

    # Logging
    log_level: str = "INFO"
    log_json: bool = False

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
