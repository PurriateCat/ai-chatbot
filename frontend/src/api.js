const API_BASE = import.meta.env.VITE_API_BASE || "http://localhost:8000";

export function getToken() {
  return localStorage.getItem("token");
}
export function setToken(token) {
  if (token) localStorage.setItem("token", token);
  else localStorage.removeItem("token");
}

async function request(path, { method = "GET", body, auth = true } = {}) {
  const headers = { "Content-Type": "application/json" };
  if (auth) {
    const token = getToken();
    if (token) headers["Authorization"] = `Bearer ${token}`;
  }
  const res = await fetch(`${API_BASE}${path}`, {
    method,
    headers,
    body: body ? JSON.stringify(body) : undefined,
  });
  if (!res.ok) {
    let detail = res.statusText;
    try {
      const data = await res.json();
      detail = data.detail || detail;
    } catch {
      /* ignore */
    }
    const err = new Error(detail);
    err.status = res.status;
    throw err;
  }
  if (res.status === 204) return null;
  return res.json();
}

/**
 * POST a request and consume the text/event-stream response.
 * Calls onEvent(parsedJson) for each `data:` line.
 */
export async function streamPost(path, body, onEvent) {
  const headers = { "Content-Type": "application/json" };
  const token = getToken();
  if (token) headers["Authorization"] = `Bearer ${token}`;

  const res = await fetch(`${API_BASE}${path}`, {
    method: "POST",
    headers,
    body: JSON.stringify(body),
  });
  if (!res.ok || !res.body) {
    throw new Error(`Request failed (${res.status})`);
  }

  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";

  while (true) {
    const { value, done } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });

    let idx;
    while ((idx = buffer.indexOf("\n\n")) !== -1) {
      const rawEvent = buffer.slice(0, idx);
      buffer = buffer.slice(idx + 2);
      for (const line of rawEvent.split("\n")) {
        const trimmed = line.trim();
        if (!trimmed.startsWith("data:")) continue;
        const data = trimmed.slice(5).trim();
        if (!data) continue;
        try {
          onEvent(JSON.parse(data));
        } catch {
          /* ignore malformed chunk */
        }
      }
    }
  }
}

export const api = {
  register: (payload) =>
    request("/auth/register", { method: "POST", body: payload, auth: false }),
  login: (payload) =>
    request("/auth/login", { method: "POST", body: payload, auth: false }),
  me: () => request("/auth/me"),

  listCharacters: () => request("/characters"),
  getCharacter: (id) => request(`/characters/${id}`),
  deleteCharacter: (id) => request(`/characters/${id}`, { method: "DELETE" }),
  startCreator: () => request("/characters/creator", { method: "POST" }),
  finalizeCreator: (sessionId) =>
    request(`/characters/creator/${sessionId}/finalize`, { method: "POST" }),

  listMessages: (conversationId, after) =>
    request(
      `/conversations/${conversationId}/messages` +
        (after ? `?after=${after}` : "")
    ),
  getTrust: (conversationId) =>
    request(`/conversations/${conversationId}/trust`),
  getMemories: (conversationId) =>
    request(`/conversations/${conversationId}/memories`),
  getWorld: (conversationId) =>
    request(`/conversations/${conversationId}/world`),
  getInterests: (conversationId) =>
    request(`/conversations/${conversationId}/interests`),
  regenerateAvatar: (characterId, body = {}) =>
    request(`/characters/${characterId}/avatar`, { method: "POST", body }),
};

export { API_BASE };
