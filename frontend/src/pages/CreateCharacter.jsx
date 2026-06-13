import { useEffect, useRef, useState } from "react";
import { useNavigate, Link } from "react-router-dom";
import { api, streamPost } from "../api";

export default function CreateCharacter() {
  const navigate = useNavigate();
  const [sessionId, setSessionId] = useState(null);
  const [messages, setMessages] = useState([]);
  const [input, setInput] = useState("");
  const [streaming, setStreaming] = useState(false);
  const [finalizing, setFinalizing] = useState(false);
  const [error, setError] = useState("");
  const scrollRef = useRef(null);

  useEffect(() => {
    api
      .startCreator()
      .then((res) => {
        setSessionId(res.session_id);
        setMessages([{ role: "assistant", content: res.message }]);
      })
      .catch((e) => setError(e.message));
  }, []);

  useEffect(() => {
    scrollRef.current?.scrollTo(0, scrollRef.current.scrollHeight);
  }, [messages]);

  function patchLastAssistant(content, pending) {
    setMessages((prev) => {
      const copy = [...prev];
      for (let i = copy.length - 1; i >= 0; i--) {
        if (copy[i].role === "assistant") {
          copy[i] = { ...copy[i], content, pending };
          break;
        }
      }
      return copy;
    });
  }

  async function send() {
    const content = input.trim();
    if (!content || streaming || !sessionId) return;
    setInput("");
    setMessages((m) => [
      ...m,
      { role: "user", content },
      { role: "assistant", content: "", pending: true },
    ]);
    setStreaming(true);
    let draft = "";
    try {
      await streamPost(
        `/characters/creator/${sessionId}/messages`,
        { content },
        (ev) => {
          if (ev.type === "delta") {
            draft += ev.text;
            patchLastAssistant(draft, true);
          } else if (ev.type === "done") {
            patchLastAssistant(ev.content, false);
          } else if (ev.type === "error") {
            patchLastAssistant("(Something went wrong — try again.)", false);
          }
        }
      );
    } catch (e) {
      patchLastAssistant("(Connection error — try again.)", false);
    } finally {
      setStreaming(false);
    }
  }

  async function finalize() {
    if (!sessionId) return;
    setFinalizing(true);
    setError("");
    try {
      const { character_id } = await api.finalizeCreator(sessionId);
      navigate(`/create/${character_id}/avatar`);
    } catch (e) {
      setError(e.message || "Couldn't create the character yet.");
      setFinalizing(false);
    }
  }

  function onKeyDown(e) {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      send();
    }
  }

  const hasUserTurn = messages.some((m) => m.role === "user");

  return (
    <div className="chat-page">
      <header className="chat-header">
        <Link to="/" className="back">
          ←
        </Link>
        <div className="chat-title">
          <div className="char-name">Design your character</div>
          <div className="char-sub muted">
            Chat with the designer, then create
          </div>
        </div>
        <button
          className="btn"
          onClick={finalize}
          disabled={!hasUserTurn || finalizing}
        >
          {finalizing ? "Creating…" : "Create character"}
        </button>
      </header>

      {error && <div className="error banner">{error}</div>}

      <div className="messages" ref={scrollRef}>
        {messages.map((m, i) => (
          <Bubble key={i} role={m.role} content={m.content} pending={m.pending} />
        ))}
      </div>

      <div className="composer">
        <textarea
          rows={1}
          placeholder="Describe your character…"
          value={input}
          onChange={(e) => setInput(e.target.value)}
          onKeyDown={onKeyDown}
          disabled={streaming}
        />
        <button className="send" onClick={send} disabled={streaming || !input.trim()}>
          Send
        </button>
      </div>
    </div>
  );
}

function Bubble({ role, content, pending }) {
  const cls = role === "user" ? "bubble user" : "bubble assistant";
  return (
    <div className={`bubble-row ${role}`}>
      <div className={cls}>
        {content}
        {pending && <span className="cursor">▍</span>}
      </div>
    </div>
  );
}
