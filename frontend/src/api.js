/**
 * Thin API client using HttpOnly session cookies (credentials: "include").
 * Never stores bearer tokens or API keys in JS or localStorage.
 */

const JSON_HEADERS = {
  "Content-Type": "application/json",
  "X-Twiggy-Client": "browser",
};

async function req(url, options = {}) {
  const res = await fetch(url, {
    credentials: "include",
    ...options,
    headers: { ...JSON_HEADERS, ...(options.headers || {}) },
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    const msg = data?.error?.message || data?.detail || `Request failed (${res.status})`;
    const err = new Error(msg);
    err.status = res.status;
    err.code = data?.error?.code;
    throw err;
  }
  return data;
}

export const api = {
  signup: (body) => req("/api/auth/signup", { method: "POST", body: JSON.stringify(body) }),
  login: (body) => req("/api/auth/login", { method: "POST", body: JSON.stringify(body) }),
  logout: () => req("/api/auth/logout", { method: "POST" }),
  getProfile: () => req("/api/profile"),
  updateProfile: (body) => req("/api/profile", { method: "PATCH", body: JSON.stringify(body) }),
  getCart: () => req("/api/cart"),
  updateCartItem: (dishId, quantity) =>
    req(`/api/cart/items/${encodeURIComponent(dishId)}`, {
      method: "PATCH",
      body: JSON.stringify({ quantity }),
    }),
  clearCart: () => req("/api/cart", { method: "DELETE" }),
  listOrders: () => req("/api/orders"),
  cancelOrder: (orderId) => req(`/api/orders/${encodeURIComponent(orderId)}/cancel`, { method: "POST", body: "{}" }),
  resetChat: (threadId = "default") =>
    req("/api/chat/reset", { method: "POST", body: JSON.stringify({ thread_id: threadId }) }),
};

/**
 * Stream a Genie chat turn via SSE (POST /api/chat/stream).
 */
export async function streamChat({ message, threadId = "default", onEvent }) {
  const res = await fetch("/api/chat/stream", {
    method: "POST",
    credentials: "include",
    headers: JSON_HEADERS,
    body: JSON.stringify({ message, thread_id: threadId }),
  });
  if (!res.ok || !res.body) {
    const data = await res.json().catch(() => ({}));
    throw new Error(data?.error?.message || `Chat failed (${res.status})`);
  }

  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  let buf = "";

  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    buf += decoder.decode(value, { stream: true });

    let sep;
    while ((sep = buf.indexOf("\n\n")) !== -1) {
      const block = buf.slice(0, sep);
      buf = buf.slice(sep + 2);
      let eventType = "message";
      let dataStr = "";
      for (const line of block.split("\n")) {
        if (line.startsWith("event:")) eventType = line.slice(6).trim();
        else if (line.startsWith("data:")) dataStr += line.slice(5).trim();
      }
      if (dataStr) {
        try {
          onEvent(eventType, JSON.parse(dataStr));
        } catch {
          // ignore malformed keepalive
        }
      }
    }
  }
}
