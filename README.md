# Character AI Chat

A Replika-style AI companion app. You design a character by *talking to a
designer agent*, then chat with that character over streaming responses. The
character has a sense of time, a persistent long-term memory, conversation
compaction, a multi-dimensional relationship model, and can message you first
when you go quiet.

- **Backend:** Python · FastAPI · SQLAlchemy (async) · PostgreSQL
- **Frontend:** React (Vite)
- **LLM:** OpenRouter, model `x-ai/grok-4.20` (configurable)

---

## Quick start (Docker)

```bash
cp .env.example .env          # the OpenRouter key is already filled in
docker compose up --build
```

Then open:

| Service        | URL                          |
| -------------- | ---------------------------- |
| Frontend       | http://localhost:8080        |
| Backend (API)  | http://localhost:8000        |
| API docs       | http://localhost:8000/docs   |
| Postgres       | localhost:5432               |

Register an account (email + password), click **New character**, chat with the
designer for a few turns, hit **Create character**, and start texting.

---

## How it works

### Character creation
You don't fill out a form — you talk to a designer agent
(`prompts/character_creator.j2`) that interviews you about personality, looks,
backstory, voice, and the relationship. When you click **Create character**,
`prompts/character_finalize.j2` turns the whole interview into a structured
persona (name, appearance, a `persona_prompt`, and an opening text).

### Avatar studio
After creation you land in the **avatar studio** (`/create/:id/avatar`). An
anime-style avatar is generated from the character's appearance
(`services/avatar.py` → `IMAGE_MODEL`); you can edit the appearance text and roll
a new **random seed** until the look fits. The chosen `avatar_seed` is stored on
the character so its look stays consistent — including in chat pictures (below).
`POST /characters/:id/avatar` regenerates synchronously; the first avatar is
generated as a background task on finalize. Disable with `AVATAR_ENABLED=false`.

### The chat system prompt
Every reply is generated from a single assembled system prompt
(`prompts/system.j2`), which injects, around the **generated persona**:

- **Static style instructions** — short, casual, WhatsApp-style texting; *no*
  roleplay/asterisks; mirror the user's language; split long thoughts into
  separate bubbles (newline-separated).
- **Time awareness** — the current local date, weekday and time-of-day
  (`TIMEZONE`, default `Europe/Berlin`), plus how long the user has been quiet.
- **Relationship state** — the multi-dimensional trust values (see below).
- **Long-term memory** — durable facts the character remembers.
- **Compaction summary** — a running summary of older messages.

### Compaction (every ~15 messages)
After each turn a background task (`services/compaction.py`) checks the number
of un-compacted messages. Once it reaches `COMPACTION_EVERY_MESSAGES` (15), the
oldest messages (all but the last `KEEP_RECENT_MESSAGES`) are folded into the
conversation summary and marked compacted, so the context window stays small.

### Persistent memory (separate from compaction)
During compaction, `services/memory.py` extracts durable facts (names, jobs,
preferences, plans, meaningful moments) and stores them in the `memories`
table, independent of the rolling summary — so things stay present across very
long sessions.

**Semantic retrieval (embeddings).** Rather than dumping *every* memory into the
prompt (which doesn't scale once a relationship has hundreds of facts), each
memory's `content` is embedded (`OpenRouter /embeddings`, `EMBEDDING_MODEL`,
stored as a JSON vector on the row) and only the relevant ones are injected per
turn. It's a hybrid: **all** `self`-facts (few, needed for self-consistency) plus
a selection of `user`-facts — the `MEMORY_ALWAYS_TOP_N` most important ones
always, plus the `MEMORY_RETRIEVAL_TOP_K` most similar (cosine) to the current
context (last few messages). New/changed memories are embedded on write; older
rows are lazily backfilled on first retrieval. If embeddings are unavailable it
falls back to importance-ranked injection, so a provider hiccup never breaks a
turn. Toggle with `MEMORY_RETRIEVAL_ENABLED`. The Relationship panel still shows
all memories (retrieval only affects what the model sees).

### Mood (short-term affect)
Separate from the slow relationship state, each character has a **mood** that
changes fast and fades. `services/mood.py` keeps three dimensions (`mood`,
`energy`, `tension`, each −100…+100) that are re-rated after each turn
(`prompts/mood_update.j2`, influenced by the exchange *and* the world state) and
**decay toward neutral** with a half-life (`MOOD_HALF_LIFE_HOURS`) — computed on
read, so it relaxes on its own between messages. It's injected into the chat
prompt ("you're feeling 'a bit drained' right now…") to tint energy/patience,
and shown in the Relationship panel. Disable with `MOOD_ENABLED=false`.

### Consistency / contradiction guard
To keep the character from contradicting itself, memory extraction
(`prompts/memory_extraction.j2`) returns an `updates` list when something
**changes** a known fact (a move, a breakup, a new job). `services/memory.py`
applies those *in place* on the existing memory instead of storing a second,
conflicting entry — so "lives in Berlin" becomes "moved to Munich" rather than
both. The system prompt also instructs the character to stay consistent with its
memories and not invent specifics it doesn't actually know.

### Multi-dimensional trust
The relationship is modelled across **five independent dimensions** — `trust`,
`affection`, `attraction`, `comfort`, `respect` — each on a scale of
`-100…+100`. After every turn, `services/trust.py` asks the model to re-rate
them from the recent exchange. There are **no hard gates**: the values are
injected into the system prompt and the character interprets them naturally
(warmer/more open when high, guarded/cold when low/negative). Open the
**Relationship** panel in a chat to see them live.

### Proactive messaging
A background worker (`scheduler.py` → `services/proactive.py`) periodically
(`PROACTIVE_CHECK_INTERVAL_SECONDS`) scans conversations where the user has gone
quiet (`PROACTIVE_MIN_SILENCE_SECONDS`). For each, a separate model call
(`prompts/proactive_decision.j2`) decides — based on time of day, how long it's
been, how many unanswered messages already exist (`PROACTIVE_MAX_STREAK`), and
the relationship — whether the character would naturally reach out. If yes, it
generates and stores a message the frontend picks up by polling.

> Tip: for a quick demo of proactive messaging, lower
> `PROACTIVE_MIN_SILENCE_SECONDS` (e.g. to `60`) in `.env` and restart.

### Agent tools (web search & fetch)
The character is an agent: it can use tools when something current would help it
answer ("where should we go tonight?" → it searches for local events).
`services/tools.py` exposes two OpenAI-style function tools — `web_search`
(DuckDuckGo, no API key) and `web_fetch` (reads a page; guarded against SSRF /
private addresses). `chat_service` runs a streaming **tool loop**: it streams the
turn with tools attached; if the model returns `tool_calls` instead of an answer,
the tools run, their results are appended as `tool` messages, and the loop
continues (up to `TOOL_MAX_ROUNDS`) until the model produces the actual reply,
which streams to the user. The frontend shows a "🔎 searching the web…" status
while tools run. The persona prompt (`system.j2`) tells the character to use this
naturally — like glancing at their phone — and never to dump raw results or
announce the search. If the model doesn't support tool calls, the path falls
back to a plain answer. Disable with `TOOLS_ENABLED=false`.

> Requires a tool-capable model. Quality of `web_search` depends on DuckDuckGo's
> HTML results; swap in a search API in `services/tools.py` if you want more.

### Pictures & voice notes (media tools)
Two more tools let the character reply with media instead of text. `send_voice_note`
synthesizes spoken audio (`services/voice.py`, `TTS_ENABLED`); `send_image`
generates a picture (`services/image.py`, `IMAGE_TOOL_ENABLED`) — a selfie, where
they are, something they made. The image prompt is anchored on the character's
appearance and reuses its `avatar_seed`, so the character looks consistent across
pictures. Both run inside the same tool loop as web search but are handled in
`chat_service` (they need DB + conversation context): the media is persisted as an
assistant `Message` (`audio_url` / `image_url`) and pushed to the client as a
`{"type":"voice"|"image",…}` SSE event. A media-only turn (no text) is a complete
reply on its own.

### Sending the character a picture (vision)
Media also flows the other way: the user can attach an image to a message. The
frontend reads the file as a base64 data URI and sends it alongside the text in
the existing `POST /conversations/{id}/messages` body (`image_data`).
`services/uploads.py` validates it (MIME allowlist, `UPLOAD_MAX_BYTES`) and stores
it under `/media/uploads`; the user `Message` reuses `image_url` with the optional
caption as `content`. When building the prompt, `prompt_builder` turns that user
turn into multimodal content (`[{type:text}, {type:image_url}]`) and inlines the
picture as a base64 data URI — OpenRouter can't reach our local `/media` URLs, so
the bytes have to ride along. This needs `OPENROUTER_MODEL` to be a vision-capable
model; toggle the whole feature with `VISION_ENABLED`.

### World state & delayed replies
The character "has a life". A background loop (`services/world.py`) maintains a
per-conversation **world state**: a model call (`prompts/world_state.j2`) infers —
from the persona's lifestyle and the current time — what they're plausibly doing
now (`activity`, `availability` = `available`/`busy`/`away`/`asleep`, `mood`,
`location`, `busy_until`), evolving continuously from the previous state.

Crucially the state **doesn't churn**: each generation also predicts a `hold_until`
clock time, and the sweep leaves the status untouched until that time passes — so
a status holds for a believable stretch (a commute ~30 min, a work block hours,
sleep until morning) instead of being re-rolled every few minutes. The predicted
hold is clamped to `[WORLD_STATE_MIN_HOLD_SECONDS, WORLD_STATE_MAX_HOLD_SECONDS]`.
For realism the generation is fed the **current time and the previous hold time**,
a short **history of recent states**, and the **last few chat messages**, so the
state stays continuous and reflects what's actually going on.

This feeds two things:
1. **Reply timing.** When you send a message, the character's `availability` maps
   to a reply delay (capped by `MAX_REPLY_DELAY_SECONDS`). If they're available
   the reply streams live; if they're at the gym / asleep / in a meeting, the
   reply is **deferred** — the endpoint returns a `delayed` event, a
   `ScheduledMessage` is queued, and the dispatch loop generates the reply when
   it's due. The frontend shows "*X is on a run — will reply in ~3 min*" and
   picks the reply up by polling.
2. **Reply content.** The current world state is injected into the chat prompt
   (`system.j2`), and a deferred reply additionally gets a note about *how long*
   the user waited — so the answer is coloured by what the character was doing
   and naturally acknowledges the gap ("sorry, was mid-run 🏃"). World state also
   feeds the proactive decision (an asleep character won't text first).

Open the **Relationship** panel to see the live world state. Disable the whole
feature with `WORLD_STATE_ENABLED=false` (replies are then always immediate).

> Demo tip: delays are capped at `MAX_REPLY_DELAY_SECONDS` (default 180s) so you
> never wait long, even if the character is "asleep".

### Visit mode (in-person scenes)
A common immersion snag: the character wants to *see* you, but a text chat can't
deliver that. Visit mode bridges it. When the conversation actually gets there —
they invite you over, you agree, you meet up — the character calls a `start_visit`
tool and the chat shifts from texting to being **physically together**. While a
visit is active:

- the texting/"no roleplay" rule is **suspended** — `system.j2` swaps in a block
  that lets the character play out an embodied in-person scene (gestures, the
  room, what you're both doing), grounded in the setting it set;
- the background "world" is **frozen** (their day pauses — they're with you) and
  replies are always **immediate** (no deferral);
- the frontend shows a "🏠 You're with X in person" banner.

When the moment winds down (you head home, you say goodbye) the character calls
`end_visit` and you're back to texting apart. It's driven by the model from the
conversation — you don't toggle anything, you just play along. A forgotten visit
auto-ends after `VISIT_MAX_HOURS`. Needs `WORLD_STATE_ENABLED`; toggle with
`VISIT_MODE_ENABLED`.

### Human-like pacing (typing + multi-bubble)
With `PACING_ENABLED=true` (default), a reply isn't dumped at once: it's split
into bubbles (on newlines) and delivered like a real chat — a typing indicator
(animated dots), a pause scaled to each bubble's length
(`TYPING_CHARS_PER_SECOND`, clamped by `TYPING_MIN/MAX_SECONDS`), then the bubble
pops in; pause; next bubble. The backend buffers the full generation, then emits
`{"type":"typing"}` / `{"type":"bubble","text"}` SSE events with `asyncio.sleep`
between them. Set `PACING_ENABLED=false` to fall back to raw token-by-token
streaming (`{"type":"delta"}`).

### Scheduled callbacks (the character follows up)
When you mention something time-bound ("interview tomorrow at 3"), memory
extraction tags that memory with a `due_at` (an ISO time *after* the event,
computed from the current clock). A background sweep (`services/callbacks.py`)
fires when `due_at` passes and the character reaches out on its own — "hey, how'd
the interview go?" — then marks it `followed_up`. It won't interrupt an active
chat (`CALLBACK_MIN_IDLE_SECONDS`), stays quiet when the character is asleep / at
night, respects `PROACTIVE_MAX_STREAK`, and drops follow-ups that went stale
(`CALLBACK_MAX_AGE_HOURS`). Toggle with `CALLBACKS_ENABLED`.

### Streaming
Chat replies stream token-by-token (when pacing is disabled). The backend proxies OpenRouter's SSE stream
and re-emits it as `text/event-stream`; the frontend reads it via `fetch` +
`ReadableStream` (so it can send the JWT `Authorization` header).

### Auth
Minimal: email + password (bcrypt-hashed). Login issues a JWT
(`Authorization: Bearer …`), validated on every request.

---

## Configuration

All settings live in `.env` (see `.env.example`). Key ones:

| Variable                          | Default                | Meaning                                  |
| --------------------------------- | ---------------------- | ---------------------------------------- |
| `OPENROUTER_API_KEY`              | *(provided)*           | OpenRouter API key                       |
| `OPENROUTER_MODEL`                | `x-ai/grok-4.20`       | Model id                                 |
| `JWT_SECRET`                      | change me              | Secret for signing JWTs                  |
| `TIMEZONE`                        | `Europe/Berlin`        | Timezone for the character's clock       |
| `COMPACTION_EVERY_MESSAGES`       | `15`                   | Compaction trigger threshold             |
| `KEEP_RECENT_MESSAGES`            | `4`                    | Messages kept verbatim after compaction  |
| `PROACTIVE_CHECK_INTERVAL_SECONDS`| `60`                   | How often the proactive worker runs      |
| `PROACTIVE_MIN_SILENCE_SECONDS`   | `900`                  | Min silence before reaching out          |
| `PROACTIVE_MAX_STREAK`            | `3`                    | Max unanswered proactive messages in a row |
| `TRUST_MAX_RISE_PER_TURN`         | `3`                    | Max points a trust dimension can rise per turn |
| `TRUST_MAX_DROP_PER_TURN`         | `8`                    | Max points a trust dimension can drop per turn |
| `TRUST_DECAY_ENABLED`             | `true`                 | Feelings cool toward neutral when not reinforced |
| `TRUST_DECAY_HALF_LIFE_DAYS`      | `10.0`                 | Half-life (days) of that cooling             |
| `MEMORY_RETRIEVAL_ENABLED`        | `true`                 | Inject only context-relevant memories (embeddings) |
| `EMBEDDING_MODEL`                 | `text-embedding-3-small` | Embedding model for memory retrieval       |
| `MEMORY_RETRIEVAL_TOP_K`          | `8`                    | Semantically-relevant user memories injected |
| `MEMORY_ALWAYS_TOP_N`             | `3`                    | Most-important user memories always injected |
| `LOG_LEVEL`                       | `INFO`                 | Backend log level (`DEBUG`/`INFO`/…)     |
| `LOG_JSON`                        | `false`                | One-line JSON logs for aggregators       |
| `LOG_PROMPTS`                     | `false`                | Dump full chat prompt + reply to the logs |
| `WORLD_STATE_ENABLED`             | `true`                 | Simulate the character's day + delays    |
| `WORLD_STATE_MIN_HOLD_SECONDS`    | `1800`                 | Floor (and fallback) for how long a status holds |
| `WORLD_STATE_MAX_HOLD_SECONDS`    | `28800`                | Ceiling for how long a status holds      |
| `MAX_REPLY_DELAY_SECONDS`         | `180`                  | Cap on deferred-reply delay              |
| `IMMEDIATE_REPLY_THRESHOLD_SECONDS` | `8`                  | Below this, reply streams live           |
| `DISPATCH_INTERVAL_SECONDS`       | `15`                   | How often deferred replies are delivered |
| `VISIT_MODE_ENABLED`              | `true`                 | Let the character shift to in-person visits |
| `VISIT_MAX_HOURS`                 | `6.0`                  | Auto-end a forgotten open visit after this |
| `TOOLS_ENABLED`                   | `true`                 | Let the character use web search/fetch   |
| `TOOL_MAX_ROUNDS`                 | `4`                    | Max tool-call rounds per reply           |
| `TTS_ENABLED`                     | `true`                 | Allow the character to send voice notes  |
| `IMAGE_MODEL`                     | `x-ai/grok-imagine-image-quality` | Model for avatars + chat pictures |
| `AVATAR_ENABLED`                  | `true`                 | Generate an avatar after creation        |
| `IMAGE_TOOL_ENABLED`              | `true`                 | Let the character send pictures in chat  |
| `VISION_ENABLED`                  | `true`                 | Let the user attach images (needs a vision model) |
| `UPLOAD_MAX_BYTES`                | `8388608`              | Max size of a user-attached image (8 MB) |
| `PACING_ENABLED`                  | `true`                 | Typing indicator + paced multi-bubble    |
| `TYPING_CHARS_PER_SECOND`         | `18`                   | Typing speed for pacing delays           |
| `CALLBACKS_ENABLED`               | `true`                 | Follow up on time-bound plans (`due_at`) |
| `MOOD_ENABLED`                    | `true`                 | Short-term decaying mood                 |
| `MOOD_HALF_LIFE_HOURS`            | `4.0`                  | How fast mood relaxes to neutral         |

---

## Local development (without Docker)

**Backend**
```bash
cd backend
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
# point DATABASE_URL at a running Postgres, then:
uvicorn app.main:app --reload
```

**Frontend**
```bash
cd frontend
npm install
VITE_API_BASE=http://localhost:8000 npm run dev
```

---

## Project layout

```
backend/
  app/
    main.py            # FastAPI app + lifespan (db init, scheduler)
    config.py          # settings (pydantic-settings)
    database.py        # async engine/session + create_all
    models.py          # User, Character (+avatar), Conversation, Message (+image/audio),
                       # Memory (+due_at), Interest, TrustState (+phase), MoodState,
                       # WorldState, ScheduledMessage, CreationSession
    schemas.py         # pydantic request/response models
    security.py        # bcrypt + JWT
    deps.py            # current-user dependency
    openrouter.py      # streaming + JSON completion client
    logging_config.py  # central logging + per-request correlation id
    scheduler.py       # background loops: proactive + world/dispatch
    prompts/*.j2       # all prompt templates (Jinja2)
    routers/           # auth, characters (+creator), chat
    services/          # prompt_builder, chat_service, compaction, memory, trust,
                       # mood, world, tools, voice, image, avatar, callbacks,
                       # character_creator, proactive, timeutil, templates
frontend/
  src/
    api.js             # REST + SSE streaming helper
    auth.jsx           # JWT auth context
    pages/             # Login, Register, Characters, CreateCharacter,
                       # AvatarStudio, Chat
docker-compose.yml
```
