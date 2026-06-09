import { useEffect, useRef, useState } from "react";
import { Link, useParams } from "react-router-dom";
import { api, streamPost, API_BASE } from "../api";

const POLL_MS = 6000;

export default function Chat() {
  const { characterId } = useParams();
  const [character, setCharacter] = useState(null);
  const [conversationId, setConversationId] = useState(null);
  const [messages, setMessages] = useState([]);
  const [input, setInput] = useState("");
  const [streaming, setStreaming] = useState(false);
  const [trust, setTrust] = useState(null);
  const [world, setWorld] = useState(null);
  const [pendingDelay, setPendingDelay] = useState(null);
  const [toolStatus, setToolStatus] = useState(null);
  const [isTyping, setIsTyping] = useState(false);
  const [memories, setMemories] = useState([]);
  const [interests, setInterests] = useState([]);
  const [showPanel, setShowPanel] = useState(false);
  const [error, setError] = useState("");

  const scrollRef = useRef(null);
  const messagesRef = useRef([]);
  const streamingRef = useRef(false);
  const convRef = useRef(null);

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
      if (streamingRef.current) return;
      try {
        const after = maxId(messagesRef.current);
        const fresh = await api.listMessages(conversationId, after || undefined);
        if (fresh.length) {
          setMessages((prev) => mergeById(prev, fresh));
          if (fresh.some((m) => m.role === "assistant")) setPendingDelay(null);
        }
        const [t, w] = await Promise.all([
          api.getTrust(conversationId),
          api.getWorld(conversationId).catch(() => null),
        ]);
        setTrust(t);
        if (w) setWorld(w);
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

  async function send() {
    const content = input.trim();
    if (!content || streaming || !conversationId) return;
    setInput("");
    setPendingDelay(null);
    setToolStatus(null);
    setMessages((m) => [...m, { id: null, role: "user", content, _tmp: "user" }]);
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
        { content },
        (ev) => {
          if (ev.type === "user") {
            setMessages((m) => patchTmp(m, "user", { id: ev.message_id, _tmp: null }));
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
          api.getWorld(convRef.current).then((w) => w && setWorld(w)).catch(() => {});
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
        <div className="avatar small">
          {character.name.slice(0, 1).toUpperCase()}
        </div>
        <div className="chat-title">
          <div className="char-name">{character.name}</div>
          <div className="char-sub muted">
            {subtitle(streaming, toolStatus, pendingDelay, world)}
          </div>
        </div>
        <button className="ghost" onClick={openPanel}>
          Relationship
        </button>
      </header>

      <div className="messages" ref={scrollRef}>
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

      <div className="composer">
        <textarea
          rows={1}
          placeholder={`Message ${character.name}…`}
          value={input}
          onChange={(e) => setInput(e.target.value)}
          onKeyDown={onKeyDown}
        />
        <button className="send" onClick={send} disabled={streaming || !input.trim()}>
          Send
        </button>
      </div>

      {showPanel && (
        <RelationshipPanel
          trust={trust}
          world={world}
          memories={memories}
          interests={interests}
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
  return "⚙️ looking something up…";
}

function subtitle(streaming, toolStatus, pendingDelay, world) {
  if (toolStatus) return toolStatus;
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

function MessageGroup({ message }) {
  const { role, content, pending, is_proactive, audio_url } = message;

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

  const parts =
    role === "assistant"
      ? content.split(/\n+/).map((p) => p.trim()).filter(Boolean)
      : [content];
  const display = parts.length ? parts : [""];

  return (
    <div className={`bubble-row ${role}`}>
      <div className="bubble-stack">
        {display.map((part, i) => (
          <div key={i} className={`bubble ${role}`}>
            {i === 0 && is_proactive && <span className="badge">reached out</span>}
            {part}
            {pending && i === display.length - 1 && (
              <span className="cursor">▍</span>
            )}
          </div>
        ))}
      </div>
    </div>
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

function RelationshipPanel({ trust, world, memories, interests, onClose }) {
  const dims = trust?.dimensions || {};
  const entries = Object.entries(dims);
  const phase = trust?.relationship_phase || "stranger";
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
            <p className="world-line">
              {AVAIL_ICON[world.availability] || ""} {world.activity}
              {world.busy_until ? ` (free ~${world.busy_until})` : ""}
            </p>
            {world.note && <p className="muted small note">{world.note}</p>}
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
        {memories.length === 0 ? (
          <p className="muted">No long-term memories yet.</p>
        ) : (
          <ul className="memory-list">
            {memories.map((m) => (
              <li key={m.id}>{m.content}</li>
            ))}
          </ul>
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
