import { useEffect, useRef, useState } from "react";
import { useNavigate, useParams } from "react-router-dom";
import { api, API_BASE } from "../api";

const POLL_MS = 2500;
const POLL_MAX = 16; // ~40s waiting on the initial background generation

export default function AvatarStudio() {
  const { characterId } = useParams();
  const navigate = useNavigate();
  const [character, setCharacter] = useState(null);
  const [appearance, setAppearance] = useState("");
  const [generating, setGenerating] = useState(false);
  const [error, setError] = useState("");
  const pollRef = useRef(null);
  const pollCount = useRef(0);

  function stopPolling() {
    if (pollRef.current) {
      clearInterval(pollRef.current);
      pollRef.current = null;
    }
  }

  // Initial load. If the background avatar isn't ready yet, poll for it.
  useEffect(() => {
    let cancelled = false;
    api
      .getCharacter(characterId)
      .then((c) => {
        if (cancelled) return;
        setCharacter(c);
        setAppearance(c.appearance || "");
        if (!c.avatar_url) startPolling();
      })
      .catch((e) => setError(e.message));
    return () => {
      cancelled = true;
      stopPolling();
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [characterId]);

  function startPolling() {
    stopPolling();
    pollCount.current = 0;
    pollRef.current = setInterval(async () => {
      pollCount.current += 1;
      try {
        const c = await api.getCharacter(characterId);
        if (c.avatar_url) {
          setCharacter(c);
          stopPolling();
        }
      } catch {
        /* ignore transient poll errors */
      }
      if (pollCount.current >= POLL_MAX) stopPolling();
    }, POLL_MS);
  }

  async function regenerate() {
    if (generating) return;
    stopPolling();
    setGenerating(true);
    setError("");
    try {
      const res = await api.regenerateAvatar(characterId, {
        appearance: appearance.trim() || undefined,
      });
      setCharacter((c) => ({ ...c, avatar_url: res.avatar_url }));
    } catch (e) {
      setError(e.message || "Couldn't generate an avatar — try again.");
    } finally {
      setGenerating(false);
    }
  }

  function done() {
    navigate(`/chat/${characterId}`);
  }

  if (error && !character) return <div className="center error">{error}</div>;
  if (!character) return <div className="center muted">Loading…</div>;

  const waiting = !character.avatar_url && !generating;

  return (
    <div className="page">
      <header className="topbar">
        <div className="brand">Design the look</div>
        <div className="topbar-right">
          <button className="btn" onClick={done}>
            {character.avatar_url ? "Looks good → Chat" : "Skip for now"}
          </button>
        </div>
      </header>

      <main className="content avatar-studio">
        <h1>{character.name}'s avatar</h1>
        <p className="muted">
          Tweak the description and roll the dice until it fits. The look is
          locked to your character, so chat pictures stay consistent.
        </p>

        {error && <div className="error banner">{error}</div>}

        <div className="avatar-preview">
          {generating ? (
            <div className="avatar-frame loading">
              <div className="spinner" />
              <span className="muted small">Generating…</span>
            </div>
          ) : character.avatar_url ? (
            <img
              className="avatar-frame"
              src={`${API_BASE}${character.avatar_url}`}
              alt={`${character.name} avatar`}
            />
          ) : (
            <div className="avatar-frame loading">
              <div className="spinner" />
              <span className="muted small">
                {waiting ? "Creating the first look…" : "No avatar yet"}
              </span>
            </div>
          )}
        </div>

        <label className="field-label" htmlFor="appearance">
          Appearance
        </label>
        <textarea
          id="appearance"
          className="appearance-input"
          rows={4}
          placeholder="e.g. early-20s woman, shoulder-length wavy auburn hair, green eyes, freckles, casual style"
          value={appearance}
          onChange={(e) => setAppearance(e.target.value)}
        />

        <div className="studio-actions">
          <button className="btn ghost" onClick={regenerate} disabled={generating}>
            🎲 {generating ? "Generating…" : "Regenerate"}
          </button>
          <button
            className="btn"
            onClick={done}
            disabled={generating || !character.avatar_url}
          >
            Looks good → Start chatting
          </button>
        </div>
      </main>
    </div>
  );
}
