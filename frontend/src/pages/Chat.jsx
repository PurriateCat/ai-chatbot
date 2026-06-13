import { useEffect, useRef, useState } from "react";
import { Link, useParams } from "react-router-dom";
import { api, streamPost, API_BASE } from "../api";

function Avatar({ name, url, size }) {
  const cls = size === "small" ? "avatar small" : "avatar";
  if (url) {
    return <img className={cls + " avatar-img"} src={API_BASE + url} alt={name} />;
  }
  return <div className={cls}>{name.slice(0, 1).toUpperCase()}</div>;
}

const POLL_MS = 6000;

export default function Chat() {
  const { characterId } = useParams();
  const [character, setCharacter] = useState(null);
  const [conversationId, setConversationId] = useState(null);
  const [messages, setMessages] = useState([]);
  const [input, setInput] = useState("");
  const [attachment, setAttachment] = useState(null); // { dataUrl } | null
  const [streaming, setStreaming] = useState(false);
  const [trust, setTrust] = useState(null);
  const [world, setWorld] = useState(null);
  const [pendingDelay, setPendingDelay] = useState(null);
  const [toolStatus, setToolStatus] = useState(null);
  const [visiting, setVisiting] = useState(null);
  const [isTyping, setIsTyping] = useState(false);
  const [memories, setMemories] = useState([]);
  const [interests, setInterests] = useState([]);
  const [showPanel, setShowPanel] = useState(false);
  const [error, setError] = useState("");

  const scrollRef = useRef(null);
  const messagesRef = useRef([]);
  const streamingRef = useRef(false);
  const convRef = useRef(null);
  const fileInputRef = useRef(null);
  // Client-side pacing for polled (proactive / delayed) assistant messages:
  // they arrive complete, so we reveal them bubble-by-bubble here.
  const revealingRef = useRef(false);
  const pacingQueueRef = useRef([]);

  const MAX_UPLOAD_BYTES = 8 * 1024 * 1024; // keep in sync with backend

  messagesRef.current = messages;
  streamingRef.current = streaming;

  // Initial load
  useEffect(() => {
    let cancelled = false;
    api
      .getCharacter(characterId)
      .then(async (c) => {
        if (cancelled) return;
        setCharacter(c);
        setConversationId(c.conversation_id);
        convRef.current = c.conversation_id;
        const [msgs, t, w] = await Promise.all([
          api.listMessages(c.conversation_id),
          api.getTrust(c.conversation_id),
          api.getWorld(c.conversation_id).catch(() => null),
        ]);
        if (cancelled) return;
        setMessages(msgs);
        setTrust(t);
        setWorld(w);
        setVisiting(w?.user_present ? { active: true, scene: w.visit_note } : null);
      })
      .catch((e) => setError(e.message));
    return () => {
      cancelled = true;
    };
  }, [characterId]);

  // Poll for proactive / delayed messages, trust and world updates
  useEffect(() => {
    if (!conversationId) return;
    const id = setInterval(async () => {
      if (streamingRef.current || revealingRef.current) return;
      try {
        const after = maxId(messagesRef.current);
        const fresh = await api.listMessages(conversationId, after || undefined);
        if (fresh.length) {
          // Text replies that came in via polling get revealed with pacing;
          // user echoes and media (voice/picture) appear immediately.
          const paceable = fresh.filter(isPaceable);
          const immediate = fresh.filter((m) => !isPaceable(m));
          if (immediate.length) setMessages((prev) => mergeById(prev, immediate));
          if (fresh.some((m) => m.role === "assistant")) setPendingDelay(null);
          if (paceable.length) enqueuePaced(paceable);
        }
        const [t, w] = await Promise.all([
          api.getTrust(conversationId),
          api.getWorld(conversationId).catch(() => null),
        ]);
        setTrust(t);
        if (w) {
          setWorld(w);
          setVisiting(w.user_present ? { active: true, scene: w.visit_note } : null);
        }
      } catch {
        /* ignore transient poll errors */
      }
    }, POLL_MS);
    return () => clearInterval(id);
  }, [conversationId]);

  useEffect(() => {
    scrollRef.current?.scrollTo(0, scrollRef.current.scrollHeight);
  }, [messages, pendingDelay, isTyping]);

  function patchTmp(list, tag, fields) {
    const copy = [...list];
    for (let i = copy.length - 1; i >= 0; i--) {
      if (copy[i]._tmp === tag) {
        copy[i] = { ...copy[i], ...fields };
        break;
      }
    }
    return copy;
  }

  // A polled assistant message we want to reveal with typing pacing (plain text,
  // not a voice note / picture, which show instantly).
  function isPaceable(m) {
    return (
      m.role === "assistant" &&
      !m.audio_url &&
      !m.image_url &&
      !!(m.content && m.content.trim())
    );
  }

  function enqueuePaced(msgs) {
    pacingQueueRef.current.push(...msgs);
    drainPacing();
  }

  async function drainPacing() {
    if (revealingRef.current) return; // a reveal is already running
    revealingRef.current = true;
    try {
      while (pacingQueueRef.current.length) {
        const msg = pacingQueueRef.current.shift();
        if (messagesRef.current.some((m) => m.id === msg.id)) continue;
        await revealPaced(msg);
      }
    } finally {
      setIsTyping(false);
      revealingRef.current = false;
    }
  }

  // Reveal a complete message one bubble at a time, with a typing pause before
  // each — mirrors the server-side pacing of the live stream.
  async function revealPaced(msg) {
    const bubbles = splitBubbles(msg.content || "");
    if (!bubbles.length) {
      setMessages((m) => [...m, { ...msg }]);
      return;
    }
    let draft = "";
    let added = false;
    for (let i = 0; i < bubbles.length; i++) {
      setIsTyping(true);
      await sleep(typingDelayMs(bubbles[i]));
      setIsTyping(false);
      draft += (draft ? "\n" : "") + bubbles[i];
      if (!added) {
        added = true;
        setMessages((m) => [...m, { ...msg, content: draft }]);
      } else {
        setMessages((m) =>
          m.map((x) => (x.id === msg.id ? { ...x, content: draft } : x))
        );
      }
    }
  }

  async function send() {
    const content = input.trim();
    const image = attachment?.dataUrl || null;
    if ((!content && !image) || streaming || !conversationId) return;
    setInput("");
    setAttachment(null);
    setPendingDelay(null);
    setToolStatus(null);
    setMessages((m) => [
      ...m,
      { id: null, role: "user", content, image_url: image || undefined, _tmp: "user" },
    ]);
    setStreaming(true);
    setIsTyping(true);

    let draft = "";
    let assistantAdded = false;
    const ensureAssistant = () => {
      if (assistantAdded) return;
      assistantAdded = true;
      setMessages((m) => [
        ...m,
        { id: null, role: "assistant", content: "", pending: true, _tmp: "assistant" },
      ]);
    };

    try {
      await streamPost(
        `/conversations/${conversationId}/messages`,
        { content, image_data: image || undefined },
        (ev) => {
          if (ev.type === "user") {
            setMessages((m) =>
              patchTmp(m, "user", {
                id: ev.message_id,
                image_url: ev.image_url || undefined,
                _tmp: null,
              })
            );
          } else if (ev.type === "delayed") {
            setIsTyping(false);
            setPendingDelay({
              eta: ev.eta_seconds,
              activity: ev.activity,
              availability: ev.availability,
              busy_until: ev.busy_until,
            });
          } else if (ev.type === "tool") {
            setToolStatus(toolLabel(ev.name));
          } else if (ev.type === "visit") {
            setToolStatus(null);
            setVisiting(
              ev.state === "started" ? { active: true, scene: ev.scene } : null
            );
          } else if (ev.type === "voice") {
            setToolStatus(null);
            setIsTyping(false);
            setMessages((m) => [
              ...m,
              {
                id: ev.message_id,
                role: "assistant",
                content: ev.content,
                audio_url: ev.audio_url,
                is_proactive: ev.is_proactive,
              },
            ]);
          } else if (ev.type === "image") {
            setToolStatus(null);
            setIsTyping(false);
            setMessages((m) => [
              ...m,
              {
                id: ev.message_id,
                role: "assistant",
                content: ev.content,
                image_url: ev.image_url,
                is_proactive: ev.is_proactive,
              },
            ]);
          } else if (ev.type === "typing") {
            setToolStatus(null);
            setIsTyping(true);
          } else if (ev.type === "bubble") {
            // Paced delivery: append a whole bubble after its typing pause.
            setToolStatus(null);
            setIsTyping(false);
            ensureAssistant();
            draft += (draft ? "\n" : "") + ev.text;
            setMessages((m) => patchTmp(m, "assistant", { content: draft, pending: false }));
          } else if (ev.type === "delta") {
            // Live token streaming (pacing disabled).
            setToolStatus(null);
            setIsTyping(false);
            ensureAssistant();
            draft += ev.text;
            setMessages((m) => patchTmp(m, "assistant", { content: draft }));
          } else if (ev.type === "done") {
            setIsTyping(false);
            // A voice-only turn has no text bubble to finalize.
            if (ev.content || assistantAdded) {
              ensureAssistant();
              setMessages((m) =>
                patchTmp(m, "assistant", {
                  id: ev.message_id,
                  content: ev.content,
                  is_proactive: ev.is_proactive,
                  pending: false,
                  _tmp: null,
                })
              );
            }
          } else if (ev.type === "error") {
            setIsTyping(false);
            ensureAssistant();
            setMessages((m) =>
              patchTmp(m, "assistant", {
                content: "(Something went wrong — try again.)",
                pending: false,
                _tmp: null,
              })
            );
          }
        }
      );
    } catch {
      ensureAssistant();
      setMessages((m) =>
        patchTmp(m, "assistant", {
          content: "(Connection error — try again.)",
          pending: false,
          _tmp: null,
        })
      );
    } finally {
      setStreaming(false);
      setToolStatus(null);
      setIsTyping(false);
      setTimeout(() => {
        if (convRef.current) {
          api.getTrust(convRef.current).then(setTrust).catch(() => {});
          api
            .getWorld(convRef.current)
            .then((w) => {
              if (!w) return;
              setWorld(w);
              setVisiting(w.user_present ? { active: true, scene: w.visit_note } : null);
            })
            .catch(() => {});
        }
      }, 3000);
    }
  }

  function onKeyDown(e) {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      send();
    }
  }

  function onPickFile(e) {
    const file = e.target.files?.[0];
    e.target.value = ""; // allow re-picking the same file
    if (!file) return;
    if (!file.type.startsWith("image/")) {
      setError("Only image files can be attached.");
      return;
    }
    if (file.size > MAX_UPLOAD_BYTES) {
      setError("Image is too large (max 8 MB).");
      return;
    }
    const reader = new FileReader();
    reader.onload = () => {
      setError("");
      setAttachment({ dataUrl: reader.result });
    };
    reader.onerror = () => setError("Could not read that image.");
    reader.readAsDataURL(file);
  }

  async function openPanel() {
    setShowPanel(true);
    if (conversationId) {
      try {
        const [mems, ints] = await Promise.all([
          api.getMemories(conversationId),
          api.getInterests(conversationId),
        ]);
        setMemories(mems);
        setInterests(ints);
      } catch {
        /* ignore */
      }
    }
  }

  if (error) return <div className="center error">{error}</div>;
  if (!character) return <div className="center muted">Loading…</div>;

  return (
    <div className="chat-page">
      <header className="chat-header">
        <Link to="/" className="back">
          ←
        </Link>
        <Avatar name={character.name} url={character.avatar_url} size="small" />
        <div className="chat-title">
          <div className="char-name">{character.name}</div>
          <div className="char-sub muted">
            {subtitle(streaming, toolStatus, pendingDelay, world, visiting)}
          </div>
        </div>
        <button className="ghost" onClick={openPanel}>
          Relationship
        </button>
      </header>

      <div className="messages" ref={scrollRef}>
        {visiting?.active && (
          <div className="visit-banner">
            🏠 You're with {character.name} in person
            {visiting.scene ? ` · ${visiting.scene}` : ""}
          </div>
        )}
        {messages.map((m, i) => (
          <MessageGroup key={m.id ?? `tmp-${i}`} message={m} />
        ))}
        {isTyping && (
          <div className="bubble-row assistant">
            <div className="bubble assistant typing-dots">
              <span></span>
              <span></span>
              <span></span>
            </div>
          </div>
        )}
        {toolStatus && <div className="status-note">{toolStatus}</div>}
        {pendingDelay && (
          <div className="status-note">
            {character.name} is {pendingDelay.activity || "busy"} — will reply in
            ~{fmtEta(pendingDelay.eta)}
          </div>
        )}
      </div>

      <div className="composer-wrap">
        {attachment && (
          <div className="attach-preview">
            <img src={attachment.dataUrl} alt="attachment" />
            <button
              className="attach-remove"
              onClick={() => setAttachment(null)}
              aria-label="Remove attachment"
            >
              ✕
            </button>
          </div>
        )}
        <div className="composer">
          <input
            ref={fileInputRef}
            type="file"
            accept="image/*"
            hidden
            onChange={onPickFile}
          />
          <button
            className="attach"
            onClick={() => fileInputRef.current?.click()}
            disabled={streaming}
            aria-label="Attach image"
            title="Attach image"
          >
            📎
          </button>
          <textarea
            rows={1}
            placeholder={`Message ${character.name}…`}
            value={input}
            onChange={(e) => setInput(e.target.value)}
            onKeyDown={onKeyDown}
          />
          <button
            className="send"
            onClick={send}
            disabled={streaming || (!input.trim() && !attachment)}
          >
            Send
          </button>
        </div>
      </div>

      {showPanel && (
        <RelationshipPanel
          trust={trust}
          world={world}
          memories={memories}
          interests={interests}
          characterName={character.name}
          onClose={() => setShowPanel(false)}
        />
      )}
    </div>
  );
}

function toolLabel(name) {
  if (name === "web_search") return "🔎 searching the web…";
  if (name === "web_fetch") return "🌐 reading a page…";
  if (name === "send_voice_note") return "🎤 recording a voice note…";
  if (name === "send_image") return "📷 taking a picture…";
  if (name === "start_visit") return "🏠 opening the door…";
  if (name === "end_visit") return "👋 wrapping up…";
  return "⚙️ looking something up…";
}

function subtitle(streaming, toolStatus, pendingDelay, world, visiting) {
  if (toolStatus) return toolStatus;
  if (visiting?.active) return "🏠 here with you";
  if (streaming) return "typing…";
  if (pendingDelay) {
    const what = pendingDelay.activity ? `${pendingDelay.activity} · ` : "";
    return `${what}replies in ~${fmtEta(pendingDelay.eta)}`;
  }
  if (world && world.enabled) {
    const icon = AVAIL_ICON[world.availability] || "";
    if (world.availability === "available") return `${icon} ${world.activity}`.trim();
    return `${icon} ${world.availability} · ${world.activity}`.trim();
  }
  return "online";
}

const AVAIL_ICON = {
  available: "🟢",
  busy: "🟠",
  away: "🚶",
  asleep: "💤",
};

function fmtEta(seconds) {
  const s = Number(seconds) || 0;
  if (s < 60) return `${Math.max(1, Math.round(s))}s`;
  return `${Math.round(s / 60)} min`;
}

// Local previews are base64 data URIs (use as-is); served media is a relative
// /media/... path that needs the API base prepended.
function mediaSrc(url) {
  return url && url.startsWith("data:") ? url : `${API_BASE}${url}`;
}

function MessageGroup({ message }) {
  const { role, content, pending, is_proactive, audio_url, image_url } = message;

  if (audio_url) {
    return (
      <div className={`bubble-row ${role}`}>
        <div className="bubble-stack">
          <div className={`bubble ${role} voice`}>
            {is_proactive && <span className="badge">reached out</span>}
            <div className="voice-head">🎤 Voice note</div>
            <audio controls preload="none" src={`${API_BASE}${audio_url}`} />
            {content && <div className="voice-transcript muted">{content}</div>}
          </div>
        </div>
      </div>
    );
  }

  if (image_url) {
    const src = mediaSrc(image_url);
    return (
      <div className={`bubble-row ${role}`}>
        <div className="bubble-stack">
          <div className={`bubble ${role} picture`}>
            {is_proactive && <span className="badge">reached out</span>}
            <a href={src} target="_blank" rel="noreferrer">
              <img className="chat-image" src={src} alt={content || "picture"} />
            </a>
            {content && <div className="image-caption">{content}</div>}
          </div>
        </div>
      </div>
    );
  }

  const parts =
    role === "assistant"
      ? content.split(/\n+/).map((p) => p.trim()).filter(Boolean)
      : [content];
  const display = parts.length ? parts : [""];

  return (
    <div className={`bubble-row ${role}`}>
      <div className="bubble-stack">
        {display.map((part, i) => {
          const narrationOnly = role === "assistant" && isPureNarration(part);
          return (
            <div
              key={i}
              className={`bubble ${role}${narrationOnly ? " narration-bubble" : ""}`}
            >
              {i === 0 && is_proactive && <span className="badge">reached out</span>}
              {role === "assistant" ? renderNarration(part) : part}
              {pending && i === display.length - 1 && (
                <span className="cursor">▍</span>
              )}
            </div>
          );
        })}
      </div>
    </div>
  );
}

// Render *…* segments as styled narration (action/stage direction) so they read
// as distinct from spoken text — used when the character narrates (visit mode).
function renderNarration(text) {
  if (!text.includes("*")) return text;
  return text.split(/(\*[^*]+\*)/g).map((seg, i) =>
    seg.length > 2 && seg.startsWith("*") && seg.endsWith("*") ? (
      <em key={i} className="narration">
        {seg.slice(1, -1)}
      </em>
    ) : (
      seg
    )
  );
}

// True when the whole bubble is a single *…* narration (no spoken text around it).
function isPureNarration(text) {
  const t = text.trim();
  return (
    t.length > 2 &&
    t.startsWith("*") &&
    t.endsWith("*") &&
    t.indexOf("*", 1) === t.length - 1
  );
}

const DIM_LABELS = {
  trust: "Trust",
  affection: "Affection",
  attraction: "Attraction",
  comfort: "Comfort",
  respect: "Respect",
};

const PHASE_LABELS = {
  stranger: "Strangers",
  acquaintance: "Acquaintances",
  friend: "Friends",
  "close friend": "Close friends",
  intimate: "Intimate",
  strained: "Strained",
  estranged: "Estranged",
};

function RelationshipPanel({ trust, world, memories, interests, characterName, onClose }) {
  const dims = trust?.dimensions || {};
  const entries = Object.entries(dims);
  const phase = trust?.relationship_phase || "stranger";
  const userMemories = memories.filter((m) => m.subject !== "self");
  const selfMemories = memories.filter((m) => m.subject === "self");
  return (
    <div className="panel-overlay" onClick={onClose}>
      <aside className="panel" onClick={(e) => e.stopPropagation()}>
        <div className="row-between">
          <h2>Relationship</h2>
          <button className="ghost" onClick={onClose}>
            ✕
          </button>
        </div>

        <div className="phase-badge">
          {PHASE_LABELS[phase] || phase}
        </div>

        {world && world.enabled && (
          <>
            <h3 className="muted small">Right now</h3>
            {world.user_present ? (
              <>
                <p className="world-line">🏠 Together with you</p>
                {world.visit_note && (
                  <p className="muted small note">{world.visit_note}</p>
                )}
              </>
            ) : (
              <>
                <p className="world-line">
                  {AVAIL_ICON[world.availability] || ""} {world.activity}
                  {world.busy_until ? ` (free ~${world.busy_until})` : ""}
                </p>
                {world.note && <p className="muted small note">{world.note}</p>}
              </>
            )}
          </>
        )}

        {trust?.mood_label && (
          <>
            <h3 className="muted small">Mood right now</h3>
            <p className="world-line">{trust.mood_label}</p>
          </>
        )}

        <h3 className="muted small">How they feel about you</h3>
        {entries.length === 0 && <p className="muted">Just getting to know you.</p>}
        {entries.map(([key, value]) => (
          <Dimension key={key} label={DIM_LABELS[key] || key} value={value} />
        ))}
        {trust?.rationale && <p className="muted small note">"{trust.rationale}"</p>}

        {interests.length > 0 && (
          <>
            <h3 className="muted small">What they're into</h3>
            <ul className="interest-list">
              {interests.map((i) => (
                <li key={i.id}>
                  {i.topic}
                  {i.score >= 4 && <span className="interest-freq"> ·· comes up a lot</span>}
                </li>
              ))}
            </ul>
          </>
        )}

        <h3 className="muted small">What they remember</h3>
        {userMemories.length === 0 ? (
          <p className="muted">No long-term memories yet.</p>
        ) : (
          <ul className="memory-list">
            {userMemories.map((m) => (
              <li key={m.id}>{m.content}</li>
            ))}
          </ul>
        )}

        {selfMemories.length > 0 && (
          <>
            <h3 className="muted small">About {characterName || "them"}</h3>
            <ul className="memory-list">
              {selfMemories.map((m) => (
                <li key={m.id}>{m.content}</li>
              ))}
            </ul>
          </>
        )}
      </aside>
    </div>
  );
}

function Dimension({ label, value }) {
  const v = Math.max(-100, Math.min(100, Number(value) || 0));
  const pct = (Math.abs(v) / 100) * 50; // half-width max
  const positive = v >= 0;
  return (
    <div className="dim">
      <div className="dim-head">
        <span>{label}</span>
        <span className={positive ? "pos" : "neg"}>{v > 0 ? `+${v}` : v}</span>
      </div>
      <div className="dim-track">
        <div className="dim-center" />
        <div
          className={`dim-fill ${positive ? "pos" : "neg"}`}
          style={{
            left: positive ? "50%" : `${50 - pct}%`,
            width: `${pct}%`,
          }}
        />
      </div>
    </div>
  );
}

function maxId(list) {
  let max = 0;
  for (const m of list) if (typeof m.id === "number" && m.id > max) max = m.id;
  return max;
}

function mergeById(prev, fresh) {
  const known = new Set(prev.filter((m) => typeof m.id === "number").map((m) => m.id));
  const additions = fresh.filter((m) => !known.has(m.id));
  return additions.length ? [...prev, ...additions] : prev;
}

// Client-side pacing for polled messages — mirrors the backend defaults
// (TYPING_CHARS_PER_SECOND / TYPING_MIN_SECONDS / TYPING_MAX_SECONDS).
const PACING = { cps: 18, min: 0.8, max: 4.0 };
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

function splitBubbles(text) {
  return text.split(/\n+/).map((p) => p.trim()).filter(Boolean);
}

function typingDelayMs(text) {
  const s = Math.max(PACING.min, Math.min(PACING.max, text.length / PACING.cps));
  return s * (0.8 + Math.random() * 0.4) * 1000;
}
