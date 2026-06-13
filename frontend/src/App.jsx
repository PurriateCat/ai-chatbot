import { Navigate, Route, Routes } from "react-router-dom";
import { useAuth } from "./auth.jsx";
import Login from "./pages/Login.jsx";
import Register from "./pages/Register.jsx";
import Characters from "./pages/Characters.jsx";
import CreateCharacter from "./pages/CreateCharacter.jsx";
import AvatarStudio from "./pages/AvatarStudio.jsx";
import Chat from "./pages/Chat.jsx";

function Protected({ children }) {
  const { user, loading } = useAuth();
  if (loading) return <div className="center muted">Loading…</div>;
  if (!user) return <Navigate to="/login" replace />;
  return children;
}

export default function App() {
  const { user, loading } = useAuth();
  return (
    <Routes>
      <Route
        path="/login"
        element={loading ? null : user ? <Navigate to="/" replace /> : <Login />}
      />
      <Route
        path="/register"
        element={loading ? null : user ? <Navigate to="/" replace /> : <Register />}
      />
      <Route
        path="/"
        element={
          <Protected>
            <Characters />
          </Protected>
        }
      />
      <Route
        path="/create"
        element={
          <Protected>
            <CreateCharacter />
          </Protected>
        }
      />
      <Route
        path="/create/:characterId/avatar"
        element={
          <Protected>
            <AvatarStudio />
          </Protected>
        }
      />
      <Route
        path="/chat/:characterId"
        element={
          <Protected>
            <Chat />
          </Protected>
        }
      />
      <Route path="*" element={<Navigate to="/" replace />} />
    </Routes>
  );
}
