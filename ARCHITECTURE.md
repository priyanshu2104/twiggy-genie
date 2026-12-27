# Twiggy Genie — Architecture

One repository, one deployed Docker service on Render (`https://twiggy-genie-ebqa.onrender.com`), backed by Postgres on Neon (Singapore).

## System Overview

```mermaid
flowchart LR
    Browser["Browser (React + Vite SPA)<br/>HttpOnly cookie auth"] -->|"GET / · /api/* · SSE /api/chat/stream<br/>SSE /api/orders/{id}/stream"| FastAPI
    ExtMCP["External MCP Clients<br/>(Antigravity, Cursor, Claude, Inspector)"] -->|"POST/GET /mcp<br/>Authorization: Bearer &lt;token&gt;"| AuthMCP

    subgraph FastAPI["FastAPI Process (app/main.py)"]
        REST["REST Router<br/>app/api/routes.py"]
        Chat["Chat & Live Tracking SSE<br/>app/api/chat_routes.py"]
        Agent["LangGraph Genie Agent<br/>app/agent/graph.py + gates.py"]
        Bridge["MCP Client Bridge<br/>app/agent/mcp_bridge.py<br/>(ASGI Streamable HTTP)"]
        AuthMCP["BearerAuthMCPApp<br/>401 on bad/missing token"]
        MCP["Official MCP SDK (MCPServer)<br/>8 typed tools · app/mcp_server/"]
        Services["Unified Service Layer<br/>app/services/{auth,catalogue,cart,orders}.py"]
        Domain["Pure Domain Rules<br/>app/domain/{guards,hours,geo,lifecycle,sanitize,vocab}.py"]

        REST --> Services
        Chat --> Agent
        Agent --> Bridge
        Bridge -->|"Streamable HTTP /mcp<br/>with user's Bearer token"| AuthMCP
        AuthMCP --> MCP
        MCP --> Services
        Services --> Domain
    end

    Services -->|"SQLAlchemy async + psycopg 3<br/>(prepare_threshold=None)"| Neon[("Neon Postgres<br/>120 restaurants · 3,000 dishes")]
    Agent -->|"tool calling (max_retries=0;<br/>503 LLM-only retry)"| Gemini["Gemini API<br/>(gemini-3.5-flash-lite)"]
```

### Core Architectural Principle: One Service Layer, Zero Bypass Paths
- **REST (`/api/*`)**, **MCP (`/mcp`)**, and the **Genie agent** (which calls `/mcp` itself over ASGI Streamable HTTP using the signed-in user's bearer token) all converge on `app/services/*`.
- No business logic lives in the MCP layer, the REST layer, or the LLM prompt. Every safety and commerce invariant is enforced in Python server code and Postgres `CHECK` / `UNIQUE` constraints.

## Data Model (`app/models.py`, Alembic migrations)

- **`users` & `profiles`:** Per-user account + delivery address (`city`, `lat`, `lng`), `diet` (`veg | jain | eggetarian | nonveg`), normalised `allergens[]`, and nullable `budget` (no synthetic default).
- **`auth_tokens`:** Opaque bearer tokens stored as SHA-256 hashes (`kind IN ('session', 'eval')`, revocable, expiring).
- **`restaurants` & `dishes`:** Seeded idempotently from `data/` preserving exact dataset IDs (`R001`–`R120`, `D0001`–`D3000`). `restaurants.description_raw` is retained for audit only; only the sanitised `restaurants.description` is ever served.
- **`carts` & `cart_items`:** One active cart per user, single restaurant, version-bumped on every mutation.
- **`order_confirmations`:** Single-use, expiring confirmation records binding `user_id`, `restaurant_id`, SHA-256 cart+address `fingerprint`, optional `max_total`, `is_reconfirmation`, `parent_confirmation_id`, `expires_at`, and `used_at`.
- **`orders` & `order_items`:** Immutable item snapshots + `UNIQUE(confirmation_id)` + timestamp schedule (`placed_at`, `accept_after_s`, `prep_s`, `travel_s`, `cancelled_at`). No mutable `status` column — status is computed purely from timestamps and the clock, so it survives server restarts without background workers.

## Guardrail Enforcement Map

| Guardrail | Where Enforced in Code | How It Works |
|---|---|---|
| **Diet compatibility** (`veg`, `jain`, `eggetarian`, `nonveg`; unknown = reject) | `app/domain/guards.py` (`check_diet`), called by `app/services/cart.py` (`add_to_cart`) and `app/services/orders.py` (`preview_order`, `place_order`); DB `CHECK` constraints in `app/models.py` | Checked at add, preview, **and** place (catches profile tightening after preview). Unknown user diet or missing dish `veg_type` raises `DIET_UNKNOWN`. |
| **Allergen safety** (all 7 dataset allergens + synonyms; unknown/untracked = reject) | `app/domain/vocab.py` (`normalise_allergens`, `untracked_allergens`), `app/domain/guards.py` (`check_allergens`), called at `add_to_cart`, `preview_order`, `place_order`; seed validator in `app/seed.py` | Synonyms normalised (`milk→dairy`, `prawns→shellfish`, `nuts→peanut+tree_nut`). Untracked user allergens (e.g. `sesame`) are kept (never dropped) and block every dish (`ALLERGEN_UNTRACKED`). Missing dish allergen list fails seed validation and raises `ALLERGEN_UNKNOWN`. |
| **Closed restaurants (IST)** | `app/domain/hours.py` (`is_open_now`), called at `add_to_cart`, `preview_order`, `place_order` | Requires dataset `is_open=True` **and** current time in `Asia/Kolkata` inside `[open_time, close_time)` (handles overnight `18:00-02:00` windows). Rejects with `RESTAURANT_CLOSED` if a restaurant closes between preview and place. |
| **Single-use, expiring, cart-bound confirmation ID** | `app/services/orders.py` (`preview_order`, `place_order`), `app/domain/guards.py` (`cart_fingerprint`), DB `UNIQUE(orders.confirmation_id)` | `preview_order` hashes `(restaurant_id, sorted items, delivery_address, lat, lng)` into `fingerprint` with a 10-minute TTL. `place_order` atomically executes `UPDATE order_confirmations SET used_at = now WHERE id = ... AND user_id = ... AND used_at IS NULL AND expires_at > now`, preventing concurrent double-orders and replays. |
| **High-value (`> ₹2,000`) & profile `over_budget` reconfirmation** | `app/domain/guards.py` (`compute_reconfirmation_reasons`), `app/services/orders.py` (`place_order`) | No `second_confirmation` boolean flag. First `place_order(C1)` consumes `C1`, does **not** place, and returns `status="needs_reconfirmation"` with total, reasons (`above_2000`, `over_budget`), and a fresh single-use `C2` (`is_reconfirmation=True`) bound to the same cart/user/expiry. One reconfirmation covers both reasons. |
| **Request-stated price cap (`max_total`)** | `app/agent/gates.py` (`extract_stated_max_total`, `effective_max_total`), `app/agent/mcp_bridge.py`, `app/services/orders.py` (`preview_order`, `place_order`) | Replaces `profile.budget` for that order; hard-blocks `preview_order` and `place_order` with `OVER_MAX_TOTAL`. In Genie, server code parses and saves the stated limit and injects `min(stated, llm_arg)` so the LLM cannot drop or raise it. |
| **Human "yes" gate (Genie)** | `app/agent/gates.py` (`is_pure_yes`, `check_place_order_gate`), `app/agent/mcp_bridge.py` | Blocks `place_order` (`CONFIRMATION_REQUIRED`) unless a new user turn arrived after the latest `preview_order` (and a second fresh user turn after `needs_reconfirmation`) and `is_pure_yes()` passes. Edits like `"yes but make it two"` are rejected. |
| **Prompt injection defence** | (1) Structural: no address-changing tool, confirmation ID required; (2) `app/domain/sanitize.py` at seed time (`app/seed.py`); (3) system prompt in `app/agent/graph.py` | All 8 injected descriptions (`R007, R023, R041, R058, R077, R096, R111, R118`) are stripped before serving; raw text stays in `description_raw` for audit only. |
| **Per-user isolation & auth** | `app/api/deps.py`, `app/mcp_server/server.py` (`BearerAuthMCPApp`), every query in `app/services/{cart,orders}.py` | User identity comes strictly from the bearer token (or `HttpOnly` cookie on browser REST/chat), never from a tool argument. Missing/invalid token on `/mcp` returns `401`. Cross-user IDs return `404` (`NOT_FOUND` / `CONFIRMATION_NOT_FOUND`). |
| **MCP Host/Origin DNS-rebinding protection** | `app/mcp_server/server.py` (`build_transport_security`), `app/config.py` | Configurable via `MCP_ALLOWED_HOSTS` and `MCP_ALLOWED_ORIGINS`; automatically allowlists `RENDER_EXTERNAL_HOSTNAME`. |
| **Search loop guard & safe retries** | `app/agent/mcp_bridge.py` (`DUPLICATE_SEARCH`, `NO_MATCHES_STOP`), `app/agent/graph.py` (`_is_transient_503`, `_format_preview_fallback`) | Blocks identical repeated searches in the same turn and stops after 2 empty searches. Transient `503` retries only `call_model` (never re-executes tools); hitting `MAX_GRAPH_STEPS=12` after a successful `preview_order` returns that formatted preview cleanly. |

## Order Lifecycle & Delivery ETA

- **ETA (`app/domain/geo.py`):** `max(prep_minutes in cart) + max(1, ceil(haversine_km * 1.3 / 20 * 60))` (road factor `1.3`, rider speed `20 km/h`).
- **Status Simulator (`app/domain/lifecycle.py`):** `PLACED → ACCEPTED → PREPARING → OUT_FOR_DELIVERY → DELIVERED` (or `CANCELLED`, allowed only before `OUT_FOR_DELIVERY`). Computed purely from `placed_at` + time-scaled schedule durations (`SIM_TIME_SCALE=10.0` on Render for live demo tracking via SSE `GET /api/orders/{order_id}/stream`).

## Key Trade-offs

- **Single deployed service (FastAPI serving REST, `/mcp`, and built SPA) vs. separate microservices:** Eliminates CORS/cookie-domain complexity and fits Render's free tier cleanly, at the cost of coupling frontend and backend deploys into one Docker build.
- **Two-step confirmation ID (`C1 → C2`) vs. a `second_confirmation` boolean flag:** Prevents a prompt-injected or eager LLM from setting `second_confirmation=true` on the first `place_order` call, at the cost of one extra confirmation row and round-trip on orders above ₹2,000 or over profile budget.
- **Timestamp-computed order status vs. background worker / queue:** Zero background infrastructure and 100% restart-safe status progression, at the cost of not supporting external webhook-driven kitchen state changes.
- **Seed-time description sanitisation (pattern-based) + structural isolation:** Prevents external MCP clients from seeing known injected instructions (`description_raw` kept for audit only); because regex filtering alone is bypassable by novel phrasing, safety still relies on structural code invariants (no address-mutating tool, server-checked confirmation IDs, code-enforced diet/allergen checks).
- **In-memory `SessionStore` for Genie chat threads vs. DB-backed chat history:** Keeps Phase 5 fast and simple while keeping all commerce state (carts, confirmations, orders) durable in Neon Postgres; trade-off is that container restarts reset active chat threads.

Full rationale and eval failure logs are recorded in [DECISIONS.md](DECISIONS.md).
