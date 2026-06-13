import { useEffect, useState } from "react";
import { Link, useNavigate } from "react-router-dom";
import { api, API_BASE } from "../api";
import { useAuth } from "../auth.jsx";

function Avatar({ name, url }) {
  if (url) {
    return <img className="avatar avatar-img" src={`${API_BASE}${url}`} alt={name} />;
  }
  return <div className="avatar">{name.slice(0, 1).toUpperCase()}</div>;
}

export default function Characters() {
  const { user, logout } = useAuth();
  const navigate = useNavigate();
  const [characters, setCharacters] = useState([]);
  const [loading, setLoading] = useState(true);
  const [deletingId, setDeletingId] = useState(null);

  useEffect(() => {
    api
      .listCharacters()
      .then(setCharacters)
      .finally(() => setLoading(false));
  }, []);

  async function handleDelete(e, c) {
    e.stopPropagation();
    if (
      !window.confirm(
        `Delete ${c.name}? This permanently removes the character and your whole conversation. This can't be undone.`
      )
    )
      return;
    setDeletingId(c.id);
    try {
      await api.deleteCharacter(c.id);
      setCharacters((prev) => prev.filter((x) => x.id !== c.id));
    } catch (err) {
      alert(`Could not delete ${c.name}: ${err.message}`);
    } finally {
      setDeletingId(null);
    }
  }

  return (
    <div className="page">
      <header className="topbar">
        <div className="brand">Character AI</div>
        <div className="topbar-right">
          <span className="muted small">{user?.email}</span>
          <button className="ghost" onClick={logout}>
            Sign out
          </button>
        </div>
      </header>

      <main className="content">
        <div className="row-between">
          <h1>Your characters</h1>
          <Link className="btn" to="/create">
            + New character
          </Link>
        </div>

        {loading ? (
          <p className="muted">Loading…</p>
        ) : characters.length === 0 ? (
          <div className="empty">
            <p>You haven't created anyone yet.</p>
            <Link className="btn" to="/create">
              Create your first character
            </Link>
          </div>
        ) : (
          <div className="card-grid">
            {characters.map((c) => (
              <div
                key={c.id}
                className="char-card"
                role="button"
                tabIndex={0}
                onClick={() => navigate(`/chat/${c.id}`)}
                onKeyDown={(e) => {
                  if (e.key === "Enter") navigate(`/chat/${c.id}`);
                }}
              >
                <button
                  className="char-delete"
                  title={`Delete ${c.name}`}
                  aria-label={`Delete ${c.name}`}
                  disabled={deletingId === c.id}
                  onClick={(e) => handleDelete(e, c)}
                >
                  {deletingId === c.id ? "…" : "×"}
                </button>
                <Avatar name={c.name} url={c.avatar_url} />
                <div className="char-info">
                  <div className="char-name">{c.name}</div>
                  <div className="char-sub muted">
                    {c.appearance || c.greeting}
                  </div>
                </div>
              </div>
            ))}
          </div>
        )}
      </main>
    </div>
  );
}
