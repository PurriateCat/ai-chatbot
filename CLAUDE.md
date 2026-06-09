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
  the `memories` table; always injected, independent of the summary.
- **Trust** (`services/trust.py`): 5 independent dimensions (`trust, affection,
  attraction, comfort, respect`), each −100…+100, re-rated after each turn.
  **No hard gates** — values are injected and interpreted by the model. Default
  set lives in `DEFAULT_DIMENSIONS`; changing it means updating
  `prompts/trust_update.j2` and the frontend `DIM_LABELS` in `pages/Chat.jsx`.
- **Proactive messaging** (`scheduler.py` + `services/proactive.py`): an asyncio
  loop started in `main.py`'s lifespan sweeps conversations where the user is
  quiet; a separate decision call (`prompts/proactive_decision.j2`) decides
  whether to reach out, then a normal generation runs with `is_proactive=True`.
  Frontend surfaces these via polling (`GET .../messages?after=<id>`).
- **World state + delayed replies** (`services/world.py`): a per-conversation
  `WorldState` (availability/activity/mood/location/busy_until) is advanced by a
  background loop (`prompts/world_state.j2`) from the persona + clock. On send,
  `compute_delay(ws)` maps availability → a reply delay (capped by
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
