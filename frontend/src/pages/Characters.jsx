import { useEffect, useState } from "react";
import { Link, useNavigate } from "react-router-dom";
import { api } from "../api";
import { useAuth } from "../auth.jsx";

export default function Characters() {
  const { user, logout } = useAuth();
  const navigate = useNavigate();
  const [characters, setCharacters] = useState([]);
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    api
      .listCharacters()
      .then(setCharacters)
      .finally(() => setLoading(false));
  }, []);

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
              <button
                key={c.id}
                className="char-card"
                onClick={() => navigate(`/chat/${c.id}`)}
              >
                <div className="avatar">{c.name.slice(0, 1).toUpperCase()}</div>
                <div className="char-info">
                  <div className="char-name">{c.name}</div>
                  <div className="char-sub muted">
                    {c.appearance || c.greeting}
                  </div>
                </div>
              </button>
            ))}
          </div>
        )}
      </main>
    </div>
  );
}
