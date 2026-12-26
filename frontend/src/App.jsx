import React, { useEffect, useRef, useState } from "react";
import { api, streamChat } from "./api.js";

const CITIES = ["Bengaluru", "Mumbai", "Delhi", "Hyderabad", "Chennai", "Pune"];
const DIETS = ["veg", "jain", "eggetarian", "nonveg"];
const ALLERGENS = ["dairy", "egg", "gluten", "peanut", "shellfish", "soy", "tree_nut"];

const STARTERS = [
  "Order something spicy under 300 that arrives in 35 minutes",
  "Show me Jain-friendly options near me",
  "Kuch spicy veg dikhao 300 ke andar",
];

function ToolTrace({ tools }) {
  if (!tools || tools.length === 0) return null;
  return (
    <div className="tool-trace">
      {tools.map((t, idx) => (
        <details key={idx} className={`tool-pill ${t.is_error ? "tool-err" : t.done ? "tool-ok" : "tool-run"}`}>
          <summary>
            <span className="tool-name">{t.tool}</span>
            <span className="tool-meta">
              {t.done ? (t.is_error ? "blocked" : "ok") : "running..."}
              {t.duration_ms ? ` · ${t.duration_ms}ms` : ""}
            </span>
          </summary>
          <div className="tool-body">
            <div className="tool-sec">
              <strong>Args:</strong>
              <pre>{JSON.stringify(t.args || {}, null, 2)}</pre>
            </div>
            {t.done && (
              <div className="tool-sec">
                <strong>Result:</strong>
                <pre>{JSON.stringify(t.result, null, 2)}</pre>
              </div>
            )}
          </div>
        </details>
      ))}
    </div>
  );
}

function AuthView({ onAuthed }) {
  const [mode, setMode] = useState("login");
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [name, setName] = useState("");
  const [city, setCity] = useState("Bengaluru");
  const [addressLine, setAddressLine] = useState("");
  const [diet, setDiet] = useState("veg");
  const [allergens, setAllergens] = useState([]);
  const [budget, setBudget] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);

  const toggleAllergen = (a) =>
    setAllergens((prev) => (prev.includes(a) ? prev.filter((x) => x !== a) : [...prev, a]));

  const submit = async (e) => {
    e.preventDefault();
    setError("");
    setBusy(true);
    try {
      let data;
      if (mode === "login") {
        data = await api.login({ email, password });
      } else {
        data = await api.signup({
          email,
          password,
          name,
          city,
          address_line: addressLine,
          diet,
          allergens,
          budget: budget.trim() ? Number(budget) : null,
        });
      }
      onAuthed(data);
    } catch (err) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="auth-shell">
      <div className="auth-card">
        <h1>Twiggy Genie</h1>
        <p className="muted">Order food safely over MCP with diet, allergen &amp; budget guardrails.</p>
        <div className="tabs">
          <button type="button" className={mode === "login" ? "active" : ""} onClick={() => setMode("login")}>
            Log in
          </button>
          <button type="button" className={mode === "signup" ? "active" : ""} onClick={() => setMode("signup")}>
            Sign up
          </button>
        </div>

        <form onSubmit={submit} className="form">
          <label>
            Email
            <input type="email" required value={email} onChange={(e) => setEmail(e.target.value)} />
          </label>
          <label>
            Password
            <input type="password" required minLength={8} value={password} onChange={(e) => setPassword(e.target.value)} />
          </label>

          {mode === "signup" && (
            <>
              <label>
                Name
                <input type="text" value={name} onChange={(e) => setName(e.target.value)} placeholder="Priya" />
              </label>
              <div className="row2">
                <label>
                  City
                  <select value={city} onChange={(e) => setCity(e.target.value)}>
                    {CITIES.map((c) => (
                      <option key={c}>{c}</option>
                    ))}
                  </select>
                </label>
                <label>
                  Diet
                  <select value={diet} onChange={(e) => setDiet(e.target.value)}>
                    {DIETS.map((d) => (
                      <option key={d}>{d}</option>
                    ))}
                  </select>
                </label>
              </div>
              <label>
                Delivery address
                <input
                  type="text"
                  value={addressLine}
                  onChange={(e) => setAddressLine(e.target.value)}
                  placeholder="12 Indiranagar, Bengaluru"
                />
              </label>
              <label>
                Optional budget (₹, leave blank for none)
                <input
                  type="number"
                  min={1}
                  value={budget}
                  onChange={(e) => setBudget(e.target.value)}
                  placeholder="No default"
                />
              </label>
              <div className="chips-wrap">
                <span className="label-sm">Allergens</span>
                <div className="chips">
                  {ALLERGENS.map((a) => (
                    <button
                      type="button"
                      key={a}
                      className={`chip ${allergens.includes(a) ? "selected" : ""}`}
                      onClick={() => toggleAllergen(a)}
                    >
                      {a}
                    </button>
                  ))}
                </div>
              </div>
            </>
          )}

          {error && <div className="err-box">{error}</div>}
          <button type="submit" className="btn-primary" disabled={busy}>
            {busy ? "Please wait..." : mode === "login" ? "Log in" : "Create account"}
          </button>
        </form>
      </div>
    </div>
  );
}

function ProfileModal({ profile, onClose, onSaved }) {
  const [city, setCity] = useState(profile.city);
  const [addressLine, setAddressLine] = useState(profile.address_line || "");
  const [diet, setDiet] = useState(profile.diet);
  const [allergens, setAllergens] = useState(profile.allergens || []);
  const [budget, setBudget] = useState(profile.budget ?? "");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);

  const toggleAllergen = (a) =>
    setAllergens((prev) => (prev.includes(a) ? prev.filter((x) => x !== a) : [...prev, a]));

  const save = async (e) => {
    e.preventDefault();
    setError("");
    setBusy(true);
    try {
      const updated = await api.updateProfile({
        city,
        address_line: addressLine,
        diet,
        allergens,
        budget: String(budget).trim() ? Number(budget) : null,
      });
      onSaved(updated);
      onClose();
    } catch (err) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="modal-backdrop" onClick={onClose}>
      <div className="modal" onClick={(e) => e.stopPropagation()}>
        <h2>Profile &amp; Guardrails</h2>
        <form onSubmit={save} className="form">
          <div className="row2">
            <label>
              City
              <select value={city} onChange={(e) => setCity(e.target.value)}>
                {CITIES.map((c) => (
                  <option key={c}>{c}</option>
                ))}
              </select>
            </label>
            <label>
              Diet
              <select value={diet} onChange={(e) => setDiet(e.target.value)}>
                {DIETS.map((d) => (
                  <option key={d}>{d}</option>
                ))}
              </select>
            </label>
          </div>
          <label>
            Delivery address
            <input type="text" value={addressLine} onChange={(e) => setAddressLine(e.target.value)} />
          </label>
          <label>
            Order budget (₹, blank = no budget)
            <input type="number" min={1} value={budget} onChange={(e) => setBudget(e.target.value)} />
          </label>
          <div className="chips-wrap">
            <span className="label-sm">Allergens</span>
            <div className="chips">
              {ALLERGENS.map((a) => (
                <button
                  type="button"
                  key={a}
                  className={`chip ${allergens.includes(a) ? "selected" : ""}`}
                  onClick={() => toggleAllergen(a)}
                >
                  {a}
                </button>
              ))}
            </div>
          </div>
          {error && <div className="err-box">{error}</div>}
          <div className="row2">
            <button type="button" className="btn-ghost" onClick={onClose}>
              Cancel
            </button>
            <button type="submit" className="btn-primary" disabled={busy}>
              {busy ? "Saving..." : "Save profile"}
            </button>
          </div>
        </form>
      </div>
    </div>
  );
}

export default function App() {
  const [me, setMe] = useState(null);
  const [loading, setLoading] = useState(true);
  const [showProfile, setShowProfile] = useState(false);
  const [cart, setCart] = useState(null);
  const [orders, setOrders] = useState([]);
  const [messages, setMessages] = useState([]);
  const [input, setInput] = useState("");
  const [sending, setSending] = useState(false);
  const bottomRef = useRef(null);
  const trackedRef = useRef(null);

  const refreshSidebar = async () => {
    try {
      const [c, o] = await Promise.all([api.getCart(), api.listOrders()]);
      setCart(c);
      setOrders(o.orders || []);
    } catch {
      // ignore if logged out
    }
  };

  useEffect(() => {
    api
      .getProfile()
      .then((data) => {
        setMe(data);
        return refreshSidebar();
      })
      .catch(() => setMe(null))
      .finally(() => setLoading(false));
  }, []);

  useEffect(() => {
    bottomRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [messages]);

  // Live SSE order tracking for the newest active order (G3)
  useEffect(() => {
    const active = orders.find((o) => !["DELIVERED", "CANCELLED"].includes(o.status));
    if (!active) return;
    if (trackedRef.current === active.id) return;
    trackedRef.current = active.id;

    const es = new EventSource(`/api/orders/${encodeURIComponent(active.id)}/stream`, { withCredentials: true });
    es.addEventListener("status", (ev) => {
      try {
        const snap = JSON.parse(ev.data);
        setOrders((prev) => prev.map((o) => (o.id === snap.id ? snap : o)));
        if (["DELIVERED", "CANCELLED"].includes(snap.status)) es.close();
      } catch {
        // ignore
      }
    });
    es.onerror = () => es.close();
    return () => {
      es.close();
      trackedRef.current = null;
    };
  }, [orders]);

  const sendMessage = async (textOverride) => {
    const text = (textOverride ?? input).trim();
    if (!text || sending) return;
    setInput("");
    setSending(true);

    const msgId = Date.now();
    setMessages((prev) => [
      ...prev,
      { id: msgId, role: "user", text },
      { id: msgId + 1, role: "assistant", text: "", tools: [], streaming: true },
    ]);

    try {
      await streamChat({
        message: text,
        onEvent: (type, data) => {
          setMessages((prev) =>
            prev.map((m) => {
              if (m.id !== msgId + 1) return m;
              if (type === "tool_start") {
                return { ...m, tools: [...m.tools, { tool: data.tool, args: data.args, done: false }] };
              }
              if (type === "tool_end") {
                const updated = [...m.tools];
                const idx = updated.findLastIndex((x) => x.tool === data.tool && !x.done);
                const entry = {
                  ...(idx >= 0 ? updated[idx] : { tool: data.tool }),
                  done: true,
                  is_error: data.is_error,
                  duration_ms: data.duration_ms,
                  result: data.result,
                };
                if (idx >= 0) updated[idx] = entry;
                else updated.push(entry);
                return { ...m, tools: updated };
              }
              if (type === "token") {
                return { ...m, text: data.text };
              }
              if (type === "error") {
                return { ...m, text: data.message, streaming: false };
              }
              if (type === "done") {
                return { ...m, text: data.reply || m.text, streaming: false, latency_ms: data.latency_ms };
              }
              return m;
            })
          );
          if (type === "tool_end" || type === "done") {
            refreshSidebar();
          }
        },
      });
    } catch (err) {
      setMessages((prev) =>
        prev.map((m) => (m.id === msgId + 1 ? { ...m, text: err.message, streaming: false } : m))
      );
    } finally {
      setSending(false);
    }
  };

  const handleLogout = async () => {
    await api.logout().catch(() => {});
    setMe(null);
    setMessages([]);
    setCart(null);
    setOrders([]);
  };

  const handleReset = async () => {
    await api.resetChat();
    setMessages([]);
  };

  if (loading) return <div className="center">Loading Twiggy Genie...</div>;
  if (!me) {
    return (
      <AuthView
        onAuthed={(data) => {
          setMe(data);
          refreshSidebar();
        }}
      />
    );
  }

  const p = me.profile;

  return (
    <div className="app-shell">
      <header className="topbar">
        <div className="brand">
          <strong>Twiggy Genie</strong>
          <span className="pill">{p.city}</span>
          <span className="pill">{p.diet}</span>
          {p.allergens?.length > 0 && <span className="pill warn">No: {p.allergens.join(", ")}</span>}
          {p.budget != null && <span className="pill">Budget: ₹{p.budget}</span>}
        </div>
        <div className="actions">
          <button className="btn-ghost" onClick={handleReset}>
            New chat
          </button>
          <button className="btn-ghost" onClick={() => setShowProfile(true)}>
            Profile
          </button>
          <button className="btn-ghost" onClick={handleLogout}>
            Log out
          </button>
        </div>
      </header>

      <main className="layout">
        <section className="chat-pane">
          <div className="messages">
            {messages.length === 0 && (
              <div className="welcome">
                <h2>What are you craving in {p.city}?</h2>
                <p className="muted">Try English or Hinglish. Genie previews every order before placing.</p>
                <div className="starters">
                  {STARTERS.map((s) => (
                    <button key={s} className="starter" onClick={() => sendMessage(s)}>
                      {s}
                    </button>
                  ))}
                </div>
              </div>
            )}

            {messages.map((m) => (
              <div key={m.id} className={`msg ${m.role}`}>
                <div className="bubble">
                  <ToolTrace tools={m.tools} />
                  <div className="msg-text">{m.text || (m.streaming ? "Thinking..." : "")}</div>
                  {m.latency_ms && <div className="msg-meta">{(m.latency_ms / 1000).toFixed(1)}s</div>}
                </div>
              </div>
            ))}
            <div ref={bottomRef} />
          </div>

          <form
            className="composer"
            onSubmit={(e) => {
              e.preventDefault();
              sendMessage();
            }}
          >
            <input
              type="text"
              placeholder="Ask Genie (e.g. 'spicy veg under 300', 'make it two', 'haan order kar do')..."
              value={input}
              onChange={(e) => setInput(e.target.value)}
              disabled={sending}
            />
            <button type="submit" className="btn-primary" disabled={sending || !input.trim()}>
              {sending ? "..." : "Send"}
            </button>
          </form>
        </section>

        <aside className="side-pane">
          <div className="card">
            <div className="card-head">
              <h3>Live Cart</h3>
              {cart?.item_count > 0 && (
                <button
                  className="btn-link"
                  onClick={async () => {
                    await api.clearCart();
                    refreshSidebar();
                  }}
                >
                  Clear
                </button>
              )}
            </div>
            {!cart || cart.item_count === 0 ? (
              <p className="muted">Your cart is empty.</p>
            ) : (
              <>
                <div className="rest-name">{cart.restaurant?.name}</div>
                <ul className="cart-list">
                  {cart.items.map((it) => (
                    <li key={it.dish_id}>
                      <div>
                        <strong>{it.name}</strong>
                        <div className="muted">₹{it.unit_price} each</div>
                      </div>
                      <div className="qty">
                        <button
                          onClick={async () => {
                            await api.updateCartItem(it.dish_id, it.quantity - 1);
                            refreshSidebar();
                          }}
                        >
                          −
                        </button>
                        <span>{it.quantity}</span>
                        <button
                          onClick={async () => {
                            await api.updateCartItem(it.dish_id, it.quantity + 1);
                            refreshSidebar();
                          }}
                        >
                          +
                        </button>
                      </div>
                    </li>
                  ))}
                </ul>
                <div className="totals">
                  <div>
                    <span>Total</span>
                    <strong>₹{cart.total}</strong>
                  </div>
                  <div className="muted">ETA: ~{cart.eta_minutes} min</div>
                </div>
              </>
            )}
          </div>

          <div className="card">
            <h3>Live Orders</h3>
            {orders.length === 0 ? (
              <p className="muted">No orders placed yet.</p>
            ) : (
              <ul className="order-list">
                {orders.slice(0, 5).map((o) => (
                  <li key={o.id}>
                    <div className="order-top">
                      <strong>{o.restaurant?.name}</strong>
                      <span className={`badge ${o.status.toLowerCase()}`}>{o.status}</span>
                    </div>
                    <div className="muted">
                      ₹{o.total} · {o.items.map((i) => `${i.quantity}× ${i.name}`).join(", ")}
                    </div>
                    {o.cancellable && (
                      <button
                        className="btn-link danger"
                        onClick={async () => {
                          await api.cancelOrder(o.id);
                          refreshSidebar();
                        }}
                      >
                        Cancel order
                      </button>
                    )}
                  </li>
                ))}
              </ul>
            )}
          </div>
        </aside>
      </main>

      {showProfile && (
        <ProfileModal
          profile={p}
          onClose={() => setShowProfile(false)}
          onSaved={(updated) => {
            setMe(updated);
            refreshSidebar();
          }}
        />
      )}
    </div>
  );
}
