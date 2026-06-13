# CLAUDE.md

Guidance for working in this repo. Read this before making changes.

## What this is

A Replika-style character-AI chat. The user designs a character by talking to a
designer agent, then chats with it over streaming responses. Characters have a
sense of time, persistent long-term memory, conversation compaction, a
multi-dimensional relationship model, and can message the user first when they
go quiet.

- **Backend:** Python · FastAPI · async SQLAlchemy 2.0 · PostgreSQL (`backend/`)
- **Frontend:** React + Vite, served via nginx in prod (`frontend/`)
- **LLM:** OpenRouter (OpenAI-compatible API), single configurable model

## Run / build / check

```bash
# Full stack
cp .env.example .env          # OpenRouter key prefilled; edit before sharing
docker compose up --build     # frontend :8080, backend :8000, postgres :5432

# Backend only (needs a Postgres reachable via DATABASE_URL)
cd backend && python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --reload

# Frontend only
cd frontend && npm install
VITE_API_BASE=http://localhost:8000 npm run dev   # :5173

# Cheap checks (no deps needed for the first)
python3 -m compileall -q backend/app   # syntax
docker compose config >/dev/null       # compose validity
```

There is **no test suite** yet and **no linter config**. When verifying changes,
fall back to `compileall` for the backend and `npm run build` for the frontend.

## Architecture

### Backend layering (keep this separation)
- `routers/` — thin HTTP layer (auth, validation, SSE wiring). No business logic.
- `services/` — all logic lives here.
- `models.py` — SQLAlchemy ORM. `schemas.py` — Pydantic request/response.
- `openrouter.py` — the **only** place that talks to the LLM. Three entry points:
  `stream_chat` (async generator of text deltas), `complete` (full string),
  `complete_json` (parsed dict; sets `response_format=json_object`, retries
  without it on HTTP error, then best-effort-extracts a JSON object).
- `prompts/*.j2` — **all** prompt text. Never hardcode prompt strings in `.py`;
  add/edit a Jinja2 template and render it via `services/templates.py:render()`.

### Request → response flow (chat)
`POST /conversations/{id}/messages` → `chat_service.add_user_message` (persists +
updates conversation timestamps, resets proactive streak) → `StreamingResponse`
of `chat_service.stream_reply` (builds prompt, streams deltas as SSE events
`{"type":"user"|"delta"|"done"|"error"}`, persists assistant message on `done`).
A `BackgroundTask` then runs `chat_service.run_post_turn` **in its own DB
session** (compaction + trust re-evaluation), so the response closes promptly.

### The system prompt (`prompts/system.j2`)
The generated `persona_prompt` is wrapped by a static template that enforces:
WhatsApp-style texting (short, casual, **no roleplay/asterisks**, mirror the
user's language, newline-separated bubbles), and injects: current
time/weekday/time-of-day, the trust dimensions, long-term memories, and the
rolling summary. Assembled in `services/prompt_builder.py:build_chat_messages`.

### Feature mechanics
- **Compaction** (`services/compaction.py`): when un-compacted messages reach
  `COMPACTION_EVERY_MESSAGES` (15), fold all but the last `KEEP_RECENT_MESSAGES`
  (4) into `Conversation.summary` and set `Message.compacted=True`. Context =
  summary + messages where `compacted=False`.
- **Long-term memory** (`services/memory.py`): extracted during compaction into
  the `memories` table, independent of the summary. Each memory has a `subject`:
  `user` (facts about the user) or `self` (facts the character established about
  *itself* — job, hobbies, background — for self-consistency).
  `prompt_builder` splits them; `system.j2` injects user facts under "WHAT YOU
  REMEMBER (about them)" and self facts under "ABOUT YOUR OWN LIFE". The
  Relationship panel shows them as two groups.
  **Semantic retrieval** (`get_relevant_memories` + `openrouter.embed`): instead
  of injecting everything, each memory's `content` is embedded (`EMBEDDING_MODEL`,
  stored as a JSON vector in `Memory.embedding`; cosine in Python — no pgvector)
  and only the relevant ones go in per turn. Hybrid: **all** `self` memories +
  the `MEMORY_ALWAYS_TOP_N` most-important `user` ones + the
  `MEMORY_RETRIEVAL_TOP_K` most similar to the recent transcript. Embedded on
  write in `extract_memories`; old rows lazily backfilled in `_ensure_embeddings`.
  Falls back to importance ranking if embeddings fail or
  `MEMORY_RETRIEVAL_ENABLED=false`. `prompt_builder` passes the last ~6 messages
  as the query; `get_memories` (all) still backs the panel/API. Embedding creds
  default to the OpenRouter ones (`settings.embedding_base/_key`), overridable via
  `EMBEDDING_BASE_URL`/`EMBEDDING_API_KEY`.
- **Interest graph** (`services/memory.py` + `memory_extraction.j2`): the same
  extraction pass also returns `interests` (`{topic, sentiment}`), upserted into
  the `interests` table (`_update_interests`; positive bumps score, negative
  decrements, 0-score topics hidden). Top topics inject into `system.j2` and are
  exposed via `GET /conversations/{id}/interests`.
- **Trust** (`services/trust.py`): 5 independent dimensions (`trust, affection,
  attraction, comfort, respect`), each −100…+100, re-rated after each turn.
  **No hard gates** — values are injected and interpreted by the model. Default
  set lives in `DEFAULT_DIMENSIONS`; changing it means updating
  `prompts/trust_update.j2` and the frontend `DIM_LABELS` in `pages/Chat.jsx`.
  **Pacing is deliberately slow:** the model proposes new absolute values but
  `_limit_step` caps the per-turn move — asymmetric `TRUST_MAX_RISE_PER_TURN`
  (default 3) vs. `TRUST_MAX_DROP_PER_TURN` (default 8), so closeness is earned
  gradually while hurtful behaviour can cost more. `trust_update.j2` is written
  to default to *no change* and gate progress on conversational substance (terse
  small talk moves nothing). This deterministic clamp is the real pacing control
  — loosen it via env, not by softening the prompt. Trust also **decays toward
  neutral** with a long half-life (`TRUST_DECAY_HALF_LIFE_DAYS`, default 10), so
  feelings cool when not reinforced and the relationship "breathes" instead of
  only ratcheting up — mirrors `mood.py`'s decay but far slower. Decay is computed
  on read (`_decayed_dims`/`current_trust`, not persisted on read) and locked in
  when `update_trust` next runs; `prompt_builder` and `/trust` inject the decayed
  values, so use `trust.current_trust` (not raw `state.dimensions`) for the live
  picture. Toggle `TRUST_DECAY_ENABLED`.
- **Relationship phase** (`services/trust.py:compute_phase`): a stage label
  (stranger → acquaintance → friend → close friend → intimate, or strained /
  estranged when negative) derived deterministically from the trust dimensions,
  stored on `TrustState.phase`, recomputed on each trust update. Injected into
  `system.j2` (with per-phase behavioral guidance) and returned on `/trust`.
- **Proactive messaging** (`scheduler.py` + `services/proactive.py`): an asyncio
  loop started in `main.py`'s lifespan sweeps conversations where the user is
  quiet; a separate decision call (`prompts/proactive_decision.j2`) decides
  whether to reach out, then a normal generation runs with `is_proactive=True`.
  Frontend surfaces these via polling (`GET .../messages?after=<id>`).
- **World state + delayed replies** (`services/world.py`): a per-conversation
  `WorldState` (availability/activity/mood/location/busy_until) is advanced by a
  background loop (`prompts/world_state.j2`) from the persona + clock. **It holds,
  it doesn't churn:** each generation predicts a `hold_until` clock time, parsed
  into `WorldState.valid_until` (`timeutil.parse_local_hhmm_to_utc`, clamped to
  `[WORLD_STATE_MIN_HOLD_SECONDS, WORLD_STATE_MAX_HOLD_SECONDS]`); `world_sweep`
  skips a conversation while `now < valid_until`, so the status only re-rolls once
  its predicted window elapses (a default state has no `valid_until` and generates
  immediately). For realism the prompt is fed the current time + previous
  `hold_until`, a rolling `WorldState.history` of recent states (last 4), and the
  last few chat turns (`_recent_transcript`, queried locally so `world` stays a
  leaf). On send, `compute_delay(ws)` maps availability → a reply delay (capped by
  `MAX_REPLY_DELAY_SECONDS`). If it exceeds `IMMEDIATE_REPLY_THRESHOLD_SECONDS`
  the reply is **deferred**: a `ScheduledMessage` is queued and the router
  returns an SSE `{"type":"delayed",...}` instead of streaming; the dispatch loop
  (`chat_service.dispatch_due_replies`) generates it when due (with
  `delayed=True`, which adds a "you were away N minutes" note to `system.j2`).
  World state is always injected into the chat prompt and into the proactive
  decision. `get_or_create_world_state` returns an instant default (no LLM) so
  the send path never blocks. Disable everything with `WORLD_STATE_ENABLED=false`.
  Scheduler runs **two** loops (proactive; world+dispatch) — `start()` returns a
  task list that the lifespan cancels.

- **Visit mode** (`services/world.py` + `tools.py` + `system.j2`): rides on
  `WorldState` (`user_present`, `visit_note`, `visit_started_at`). Two chat tools
  (`start_visit`/`end_visit`, schemas in `tools.py`, gated by `VISIT_MODE_ENABLED`
  **and** `WORLD_STATE_ENABLED`) let the character flip the chat from texting to
  "physically together in person" when the user comes over / they meet up. Like
  the media tools they need DB context, so they're **not** in `execute_tool` —
  `chat_service` handles them inline in the tool loop (`world.start_visit`/
  `end_visit`), feeds a framing string back so the model rewrites the same turn,
  and emits `{"type":"visit","state":"started"|"ended",...}` SSE. While
  `user_present`: the world sweep is **frozen** (no LLM day-advance) and
  `compute_delay` returns 0 (replies always immediate, never deferred);
  `system.j2` swaps the "what you're doing" block for a visit block that
  **suspends the no-roleplay rule** and tells the model to play out an embodied
  in-person scene. `world_sweep` auto-ends visits older than `VISIT_MAX_HOURS`.
  Exposed on `GET /conversations/{id}/world` (`user_present`/`visit_note`);
  frontend shows a banner + subtitle and tracks it via the `visit` SSE event and
  the world poll.

- **Agent tools** (`services/tools.py`): two OpenAI-style function tools —
  `web_search` (DuckDuckGo HTML, no key) and `web_fetch` (BeautifulSoup text,
  SSRF-guarded via `_is_safe_host`). The model talks tools through
  `openrouter.stream_turn` / `complete_turn` (which accept `tools=` and assemble
  streamed `tool_calls`). `chat_service.stream_reply`/`generate_reply` run a
  **tool loop**: stream a turn with tools; if `tool_calls` come back, append the
  assistant `tool_calls` message + a `tool` result message per call, and loop
  (≤ `TOOL_MAX_ROUNDS`; the final round drops tools to force an answer). Both
  paths fall back to a plain `stream_chat`/`complete` if the tool-enabled call
  throws (e.g. model can't do tools) and nothing was produced yet. Tool-call
  status surfaces to the client as `{"type":"tool","name",...}` SSE events.
  Toggle with `TOOLS_ENABLED`. Adding a tool = add a schema to `TOOLS` + a branch
  in `execute_tool`; everything else is generic.

- **Media tools** (`send_voice_note`, `send_image`): these need DB + conversation
  context, so their schemas live in `tools.py` (`VOICE_NOTE_TOOL`, `IMAGE_TOOL`,
  surfaced via `chat_tools()`) but they are **not** dispatched through
  `execute_tool` — `chat_service` handles them inline in the tool loop via
  `_send_voice_note` / `_send_image`, persisting an assistant `Message` with
  `audio_url` / `image_url` and emitting a `{"type":"voice"|"image",...}` SSE
  event. A media-only turn (no text produced) ends with a `done` carrying
  `media_only`. Voice → `services/voice.py` (`TTS_ENABLED`); image →
  `services/image.py` (`IMAGE_TOOL_ENABLED`), whose prompt is anchored on
  `character.appearance` and reuses `character.avatar_seed` for a consistent look.

- **User image uploads / vision** (`services/uploads.py`): media also flows the
  other way — the user can attach a picture. The frontend sends it as a base64
  data URI in the `image_data` field of the existing `POST .../messages` body (no
  separate endpoint; `streamPost` stays JSON). `uploads.store_data_uri` validates
  (MIME allowlist + `UPLOAD_MAX_BYTES`) and writes to `/media/uploads`; the user
  `Message` **reuses** `image_url` (role=`user`), `content` holds the optional
  caption. `prompt_builder.build_chat_messages` turns such a user turn into
  multimodal content (`[{type:text},{type:image_url}]`) and inlines the file as a
  base64 data URI via `uploads.to_data_uri` — OpenRouter can't fetch our local
  `/media` URLs, so the bytes must ride along (`openrouter.py` passes `messages`
  through unchanged). `OPENROUTER_MODEL` must be vision-capable; gate with
  `VISION_ENABLED`. `log_chat_prompt` flattens list-content for the dump.

- **Avatars** (`services/avatar.py`): anime-style image generated from the
  persona's appearance via `openrouter.generate_image` (`IMAGE_MODEL`, a
  chat-completions call with `modalities:["image"]`; images come back in
  `message.images[].image_url.url` as base64 data URIs). `Character.avatar_seed`
  is a fixed random seed so the look is reproducible. Finalize kicks off a
  background generation; the **avatar studio** (`pages/AvatarStudio.jsx`, route
  `/create/:id/avatar`) lets the user edit appearance + reroll the seed via
  `POST /characters/:id/avatar` (synchronous). Files are served from
  `/media/avatars` + `/media/chat`. Toggle with `AVATAR_ENABLED`.

- **Pacing** (`chat_service.stream_reply`): with `PACING_ENABLED`, the full reply
  is generated first (deltas are *not* streamed live), then split via
  `_split_bubbles` and emitted as `{"type":"typing"}` + `await asyncio.sleep(
  _typing_delay(bubble))` + `{"type":"bubble","text"}` per bubble. The persisted
  Message stores the full text; `MessageGroup` re-splits on `\n+` so live and
  reloaded views match. With pacing off, raw `{"type":"delta"}` tokens stream as
  before. Frontend has an `isTyping` dots indicator; `draft` accumulates bubbles
  (joined with `\n`) or delta tokens.
- **Mood** (`services/mood.py`): `MoodState` (3 dims, −100..100) is short-term
  and **decays toward neutral** with `MOOD_HALF_LIFE_HOURS` — decay is computed on
  read in `current_mood`/`update_mood` (not persisted on read). Re-rated each turn
  in `run_post_turn` (after trust) via `mood_update.j2`, influenced by transcript
  + world state. Injected into `system.j2` and returned on `/trust` (`mood` /
  `mood_label`) for the panel. Conceptually distinct from trust: trust = slow
  relational, mood = fast affect. Toggle `MOOD_ENABLED`.
- **Consistency guard** (`memory.py` + `memory_extraction.j2`): extraction returns
  an `updates` list for facts that change/contradict an existing memory;
  `_match_existing` finds the prior memory (exact then loose substring) and the
  correction is applied **in place** (no duplicate/conflicting row). Unmatched
  updates fall back to new memories. `system.j2` also tells the character to stay
  consistent and not invent unknown specifics.
- **Scheduled callbacks** (`services/callbacks.py`): memory extraction may set
  `Memory.due_at` (ISO time after a time-bound plan, parsed in `memory.py`). When
  due, `callbacks.run_sweep` (called from the proactive loop) generates a
  proactive follow-up via `generate_reply(is_proactive=True, callback=<memory>)`
  — `callback` threads through `build_chat_messages` into the `is_proactive`
  block of `system.j2` — then sets `followed_up`. Gated by idle time, world
  availability/night, `PROACTIVE_MAX_STREAK`, and `CALLBACK_MAX_AGE_HOURS`.

Module dependency direction (avoid cycles): `world` and `tools` are leaves
(depend only on models/openrouter/templates/timeutil/config); `mood` depends only
on `world` + those; `prompt_builder`→`world`+`mood`,
`chat_service`→`prompt_builder`+`world`+`mood`+`tools`,
`proactive`/`callbacks`→`chat_service`+`world`. The deferred-reply *dispatch*
lives in `chat_service`, not `world`, for this reason.

### Logging (`logging_config.py`)
`configure_logging()` runs at import time in `main.py` and installs a single
stdout handler on the root logger. Every line carries a `request_id` (8-char
correlation id) via a `ContextVar` + `logging.Filter`; an HTTP middleware binds
it per request (honoring an inbound `X-Request-ID`, echoing it back) and logs
`METHOD path -> status (Nms)`. Background work (scheduler, post-turn tasks) logs
with `request_id="-"`. Controlled by `LOG_LEVEL` and `LOG_JSON` env vars. Use
named loggers (`logging.getLogger("app.<area>")` or `__name__`); never call
`print()` or `basicConfig()`. httpx/uvicorn.access are pinned to WARNING to cut
noise — don't undo that without reason. `/health` is logged at DEBUG.
Setting `LOG_PROMPTS=true` makes `prompt_builder` dump the **full assembled chat
prompt** (system + persona + memory + trust + world + summary + the un-compacted
history) and the generated reply on the `app.prompt` logger — verbose, debug-only.
`build_chat_messages` calls `log_chat_prompt` itself, so every chat generation
(live/proactive/delayed/callback) is covered; `chat_service` calls `log_reply`.
The **background/auxiliary** LLM calls (world, trust, mood, memory, life events,
proactive decision, compaction, character creation) are logged at the
`openrouter` chokepoint instead: pass `tag="<area>"` to `complete`/`complete_json`
/`complete_turn`/`stream_*` and `_log_prompt`/`_log_response` dump that call's
prompt + raw response on the same `app.prompt` logger. Chat calls stay **untagged**
so they aren't double-logged (prompt_builder already covers them). Adding a new
background LLM call = pass a `tag=` to see it under `LOG_PROMPTS`.

### Frontend
- `api.js` — REST helper + `streamPost` (consumes `text/event-stream` via
  `fetch`+`ReadableStream` so the JWT header can be sent; `EventSource` can't).
- `auth.jsx` — JWT in `localStorage`, `useAuth()` context.
- Routes: `Login`, `Register`, `Characters` (list), `CreateCharacter`
  (interview), `Chat` (`/chat/:characterId` — fetches the character to get its
  `conversation_id`). Chat pauses polling while streaming and dedupes by message
  id (`mergeById`).

## Conventions
- Backend is fully async — every DB call is `await`ed; never use a sync session.
- DB schema is created with `Base.metadata.create_all` on startup, followed by
  `database._sync_missing_columns` — a poor-man's **additive** migration that
  `ADD COLUMN IF NOT EXISTS` for any new model columns (`create_all` only makes
  whole tables, so a new column on an existing table would otherwise be missing
  and crash queries). It is additive only: it never alters a column's type,
  changes nullability, or drops columns. For those, or anything non-trivial,
  reset with `docker compose down -v` or add Alembic.
- Background work must open its own `AsyncSessionLocal()`; do not reuse a
  request-scoped session past the response.
- Settings come only from env via `config.py` (`pydantic-settings`). Add new
  knobs there and document them in `.env.example` + README.
- One `Conversation` per `Character` (1:1). Messages roles are `user` /
  `assistant` only; the system prompt is assembled per request, not stored.

## Gotchas
- **Model id:** `OPENROUTER_MODEL` defaults to `x-ai/grok-4.20`, which may not be
  a real OpenRouter model — if generations fail with HTTP 400, set a valid id
  (e.g. `x-ai/grok-4`) in `.env` and restart the backend.
- LLM calls in background paths (trust/memory/compaction/proactive) are wrapped
  in try/except and log-and-continue by design — a model hiccup must not break a
  chat turn. Keep that behavior when editing services.
- `.env` is gitignored and contains a live API key — never commit it.
- CORS origins are an env-driven allowlist (`CORS_ORIGINS`); add new frontend
  origins there.
- bcrypt only hashes the first 72 bytes (handled in `security.py`).
