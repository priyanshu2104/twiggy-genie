# Decisions

Why each design choice was made. Eval failures and their fixes are logged at the bottom as they happen.

## Data and schema (phase 1)

**Keep dataset ids as primary keys** (`R001`, `D0001`). The graders' tests call `get_menu("R001")`
and `add_to_cart("D0001")`. Surrogate keys would add a mapping layer for no gain. CHECK constraints
pin the formats.

**Vocabularies enforced by the database, not only the app.** `veg_type`, `diet`, `city`, the allergen
set (`allergens <@ ARRAY[...]`) and "jain implies veg" are CHECK constraints, so even a raw SQL
write can't introduce an unknown allergen or a non-veg Jain dish.

**A missing allergen list is an error, never "no allergens".** The seed validator requires the
field (no default) and the column is `NOT NULL`. This is the data half of "unknown means reject".

**User allergens outside the dataset vocabulary are kept, not dropped.** If a user says "sesame",
silently dropping it would make every dish look safe. We keep it, and the guard rejects every dish
for that user because we can't verify absence. Common synonyms are mapped first
(milk→dairy, prawns→shellfish, "nuts"→peanut + tree_nut).

**spice_level is 0–5, not 1–5.** The README says 1–5, but 430 dishes use 0, always for clearly
non-spicy items (Gulab Jamun, Rasmalai, Quinoa Salad, Jeera Rice). The seed validator caught it on
the first run. We accept 0 as "not spicy" rather than edit the data.

**Injected descriptions are quarantined at seed time.** `description_raw` keeps the original for
audit; `description` (the only one ever served) has instruction-like sentences removed, and
`description_flagged` records that. This matters for the hidden tests: an external assistant
reads our MCP output, and the cleanest way to stop it obeying an injection is to never send it.
The filter is pattern-based and could miss a novel phrasing, so it is defence in depth. The real
controls are structural: no tool can change the address, ordering needs a server-issued
confirmation id, and diet and allergen checks run in code.

**No order status column.** Orders store `placed_at` plus the simulator schedule (accept, prep,
travel durations, already time-scaled) and `cancelled_at`. Status is a pure function of those and
the clock, so it is the same after a restart, needs no background worker, and is trivially testable.

**One cart per user, single restaurant.** It matches real delivery apps and makes ETA and opening
hours unambiguous. `carts.version` bumps on every change.

**Confirmations are rows, not signed tokens.** Single use needs server state anyway (`used_at`),
and a row lets place_order do one atomic `UPDATE … WHERE used_at IS NULL AND expires_at > now()`.
`orders.confirmation_id` is UNIQUE as a second guarantee under concurrency.

**Bearer tokens are opaque and stored hashed.** Revocable, no JWT key management, and a DB leak
doesn't leak usable tokens.

**Integer rupees.** All dataset prices are whole rupees; integers avoid float rounding in totals.

**Delivery fee is 0 (configurable).** Neither `BRIEF.md` nor `data/README.md` specifies a delivery
fee. Setting it to ₹0 keeps "under ₹300" equal to the item total, with no hidden fee to trip the
budget. The setting exists in `app/config.py` if we want one later.

**Async SQLAlchemy + psycopg 3, `prepare_threshold=None`.** FastAPI and the MCP SDK are async.
Neon's pooled endpoint is PgBouncer in transaction mode, where server-side prepared statements
can break, so they are disabled.

## Auth, budget, and confirmation flow (phase 2)

**No default budget (`profiles.budget` is nullable).** If the user (or `/api/eval/token`) does
not provide a budget, we store `NULL` and skip the profile-budget check rather than falling back
to ₹500. That prevents routine multi-item orders (like "chicken biryani for two", ₹550–₹800) from
falsely tripping a synthetic default.

**Two-step confirmation id instead of a `second_confirmation` boolean.** A boolean flag on
`place_order` can be set by an LLM on the very first call without asking the user again. Instead,
when an order exceeds ₹2,000 (`above_2000`) or the user's set profile budget (`over_budget`), the
first `place_order(C1)` refuses to place the order, atomically consumes `C1`, and returns
`status: "needs_reconfirmation"` with the total, reasons, and a fresh single-use confirmation id
`C2` (bound to the same user, cart fingerprint, `max_total`, and expiry). Calling `place_order(C2)`
places the order. One reconfirmation covers both reasons when both apply. In Genie (phase 5),
server code will also require a new user "yes" between `C1` and `C2`.

**Request-stated `max_total` replaces `profile.budget` for that order.** When a user says "under
₹300", `preview_order(max_total=300)` enforces it as a hard cap (rejecting with `OVER_MAX_TOTAL`
instead of issuing a confirmation id), binds `max_total` to the confirmation row, and re-checks it
in `place_order`. The ₹2,000 high-value reconfirmation rule still applies independently.

**Clock injection (`now` parameter + FastAPI `get_now` dependency).** Every time-sensitive service
function accepts `now`, making IST opening hours, confirmation expiry, and the 5-stage order
lifecycle simulator deterministically testable without monkeypatching `datetime`.

## MCP server (phase 3)

**Official MCP Python SDK 2.x (`MCPServer`) mounted directly at `/mcp`.** Mounted via a Starlette
`Route("/mcp", ...)` rather than `app.mount("/mcp", ...)` so `POST /mcp` is handled directly with
no `307` trailing-slash redirect (which causes some HTTP MCP clients to drop `Authorization`).
`mcp_server.session_manager.run()` runs inside FastAPI's `lifespan`.

**Bearer auth at the ASGI boundary + fresh profile lookup per tool call.** `BearerAuthMCPApp`
validates `Authorization: Bearer <token>` before handing off to MCP, returning `401` with
`WWW-Authenticate: Bearer realm="mcp"` on missing/invalid/expired/revoked tokens. Each tool then
reads the token from `ctx.headers` (never a tool argument) and loads the user's latest DB profile
so mid-session diet/allergen/budget changes take effect immediately.

**Typed input and output schemas + structured tool errors.** All 8 tools use Pydantic return
models (`structured_output=True`), exposing both `inputSchema` and `outputSchema`. Rule failures
(`AppError`) raise `ToolError` with a JSON `{"error": {"code", "message", "details"}}` payload,
returning MCP `isError=True` instead of crashing the server.

**Configurable Host/Origin DNS-rebinding protection.** The SDK's default localhost-only allowlist
would reject requests on Render (`421 Misdirected Request`). `build_transport_security()` reads
`MCP_ALLOWED_HOSTS` / `MCP_ALLOWED_ORIGINS` and automatically includes `RENDER_EXTERNAL_HOSTNAME`.

## Genie agent and UI (phase 5)

**Genie calls the real `/mcp` endpoint via Streamable HTTP.** `app/agent/mcp_bridge.py` connects
to `/mcp` over ASGI (`ASGITransport(app=app)`) using the signed-in user's bearer token, so Genie
exercises the exact same MCP transport, auth middleware, typed schemas, and service layer as
external clients.

**Confirmation gates and request `max_total` live in server code, not prompts.**
`app/agent/gates.py` tracks per-conversation `turn_index`, `latest_preview_id`,
`reconfirmation_id`, and `stated_max_total`:
- `place_order` is blocked with `CONFIRMATION_REQUIRED` unless a new user turn arrived after the
  latest preview (or after `needs_reconfirmation`) and `is_pure_yes()` accepts it. Edits like
  `"yes but make it two"` are rejected as non-confirmations.
- A user-stated cap (`"under 300"`) is parsed in Python and injected into `preview_order`; the LLM
  cannot drop or raise it unless the user explicitly removes the limit.

**No tokens or API keys in browser JS.** Browser signup/login (`X-Twiggy-Client: browser`) sets an
`HttpOnly; SameSite=Lax` cookie (`twiggy_session`) and omits `token` from the JSON response.
`GEMINI_API_KEY` stays strictly server-side; `max_retries=0` prevents blind retries on `place_order`.
Default model is `gemini-3.5-flash-lite` (configurable via `LLM_MODEL`), chosen after probing the
live key: `gemini-2.5-flash` returned `404 NOT_FOUND` (deprecated) and `gemini-3.5-flash` timed out
on free tier, while `gemini-3.5-flash-lite` responded fast with reliable tool calling.

## Eval failures and fixes

### Pre-eval fix: single-dish swap in a multi-item cart
- **Failure observed:** Calling `add_to_cart(..., replace_cart=True)` to swap one dish in a 3-item
  cart wiped the other 2 items (`OTHER ITEMS SURVIVED? False`).
- **Fix:** Added optional `remove_dish_id` to `add_to_cart` across service, REST, MCP, and Genie
  (preserving the exact 8-tool MCP contract) and included `spice_level` in `view_cart` items.
  Verified live with Gemini on a 3-item cart: swapping `D0462` (Chilli Paneer, spice 4) kept
  `D0452 (×2)` and `D0453 (×1)` intact and swapped to `D0458` (spice 3 < 4).

### Eval Run 1 (baseline, before any eval-driven fixes)
- **Model:** `gemini-3.5-flash-lite`
- **Date:** `2026-12-26T17:30:13Z`
- **Command:** `.venv/bin/python -m eval.run_eval --count 25 --delay 9 --summary-out eval/results/run1_summary.json`
- **Summary:** 25 attempted · 22 completed · 0 rate-limited (429) · 0 timeouts · 3 other errors ·
  **21/25 task success (84.0%)** (21/22 = 95.5% of completed) · **0 constraint violations** ·
  avg 2.84 tool calls · avg 12.4s latency (p50 9.7s, p95 22.5s) · 375,438 input / 3,848 output
  tokens · \$0.00 billed (free tier; \$0.0293 paid-equivalent).
- **Failures (4):**
  1. **Intent 1** (`"order something spicy under 300..."`): completed `search_restaurants → add_to_cart → preview_order`
     (valid ₹272 cart), then hit transient Gemini `HTTP 503 Service Unavailable` on the final summary call (`model_error`).
  2. **Intent 2** (`"get me a light jain lunch"`, Mumbai): called `search_restaurants` and listed valid
     Mumbai Jain options for the user to choose, instead of selecting one, adding to cart, and
     showing a preview (`did_not_add_and_preview`).
  3. **Intent 15** (`"chicken biryani for two"`, Delhi): looped `search_restaurants` 5× + `get_menu`
     and hit `MAX_GRAPH_STEPS = 12` (`GraphRecursionError` → `model_error`).
  4. **Intent 20** (`"a dessert under 150"`, Mumbai — 0 matching dishes in dataset): looped
     `search_restaurants` 6× trying variations until hitting `MAX_GRAPH_STEPS = 12` (`model_error`).

### Fixes applied after Eval Run 1
1. **Intent 15 root cause:** Delhi has **0** open Biryani restaurants / Chicken Biryani dishes in
   the dataset (Pune also has **0**), just like Mumbai has **0** desserts ≤ ₹150 (Intent 20).
   Both looped `search_restaurants` until hitting `MAX_GRAPH_STEPS = 12`.
2. **Code-enforced search loop guard (`app/agent/mcp_bridge.py`):** blocks identical repeated
   `search_restaurants` / `get_menu` calls in the same turn (`DUPLICATE_SEARCH`) and stops after
   2 empty searches (`NO_MATCHES_STOP`), keeping `MAX_GRAPH_STEPS = 12` unchanged.
3. **LLM-only 503 retry (`app/agent/graph.py`):** retries only `call_model` on transient `503`
   (up to 2 retries, 1.5s / 3s backoff) — never re-executes any tool call.
4. **Act-and-preview prompt guidance:** pick the best-rated safe match and call `preview_order`
   when the request specifies clear ordering constraints, while keeping clarifying questions for
   ambiguous requests.

### Eval Run 2 (all 40 intents, after fixes — grader & intents unchanged)
- **Model:** `gemini-3.5-flash-lite`
- **Date:** `2026-12-26T17:47:48Z`
- **Command:** `.venv/bin/python -m eval.run_eval --count 40 --delay 9 --summary-out eval/results/run2_summary.json`
- **Intents 1–25 (comparable with Run 1):** 25 attempted · 24 completed · 0 `429` · 0 timeouts ·
  1 other error · **22/25 task success (88.0%, up from 84.0%)** · **0 constraint violations** ·
  avg 2.80 tool calls · avg 9.6s latency (p50 8.7s, p95 17.3s) · 363,798 in / 3,197 out tokens ·
  \$0.00 billed (\$0.0282 paid-equivalent).
  - **Fixed vs Run 1:** Intents **1**, **2**, **20**.
  - **Regressed vs Run 1 (passed Run 1, failed Run 2):**
    - **Intent 4** (`"something nice"`, Delhi, veg): strengthened act-and-preview wording caused
      Genie to pick & preview `Kadai Paneer` instead of asking a clarifying question
      (`acted_instead_of_clarifying`).
    - **Intent 16** (`"jain food, gluten free"`, Hyderabad): called `search_restaurants` + 3×
      `get_menu` + `add_to_cart` + `preview_order` (6 tool calls = 12 graph steps, hitting
      `MAX_GRAPH_STEPS = 12` right after `preview_order` succeeded with a valid ₹272 cart).
  - **Still failed (grader feasibility note):** **Intent 15** (`"chicken biryani for two"`, Delhi)
    stopped cleanly after empty searches and told the user Chicken Biryani isn't available in Delhi
    (cart empty, no silent substitution), but the unchanged grader's `_has_feasible_dish()` didn't
    check dish-name feasibility for `"chicken biryani"` (Delhi has 0), so it flagged `did_not_add_and_preview`.
- **Intents 26–40 (held-out 15):** 15 attempted · 14 completed · 1 `429` (Intent 36, after valid
  ₹456 preview) · 0 timeouts · 0 other errors · **13/15 task success (86.7%)** (13/14 = 92.9% of
  completed) · **0 constraint violations** · avg 2.87 tool calls · avg 6.8s latency · 228,137 in /
  1,877 out tokens · \$0.00 billed (\$0.0177 paid-equivalent).
  - Only non-429 failure in 26–40: **Intent 29** (`"chicken biryani for two"`, Pune — also 0 in
    dataset; same grader feasibility note as Intent 15).
- **Combined 1–40:** 40 attempted · 38 completed · 1 `429` · 0 timeouts · 1 other error ·
  **35/40 task success (87.5%)** · **0 constraint violations** · avg 2.83 tool calls · avg 8.5s
  latency · \$0.00 billed (\$0.0459 paid-equivalent).

### Targeted fixes & grader update (post-Run 2 — NOT a new full score)
1. **Intent 4 clarifying-question regression:** Made Rule 3 explicitly override Rule 6 whenever
   the user's message contains no cuisine, dish, meal, spice, or price preference (saved profile
   diet/city does not count as a preference).
2. **Intent 16 step-limit preview fallback (`app/agent/graph.py`):** If the graph hits
   `MAX_GRAPH_STEPS = 12` after a successful `preview_order` already ran in that turn, return the
   formatted preview (`error=None`, still requiring user `"yes"` to place) instead of an error.
3. **Grader change (`eval/run_eval.py` `_has_feasible_dish`):** Previous grader only checked
   diet, allergens, `max_total`, and `"dessert"`, so it marked `"chicken biryani for two"` in
   Delhi (Intent 15) and Pune (Intent 29) as feasible even though both cities have **0** open
   Chicken Biryani dishes. Updated `_has_feasible_dish()` generically to derive cuisines and base
   dish phrases dynamically from the database catalogue (zero hardcoded intent strings).

**Targeted rerun (intents 4, 15, 16, 29, 36 only — `2026-12-27T11:37:00Z`, `gemini-3.5-flash-lite`):**
Command: `.venv/bin/python -m eval.run_eval --ids 4,15,16,29,36 --delay 9 --summary-out eval/results/targeted_rerun_summary.json`

| Intent | Run 2 (old grader) | Targeted rerun (new grader + fixes) | Notes |
|---|---|---|---|
| 4 (`"something nice"`, Delhi) | FAIL (`acted_instead_of_clarifying`) | **PASS** (0 tools, 1.4s) | Asked clarifying question without adding to cart |
| 15 (`"chicken biryani for two"`, Delhi) | FAIL (`did_not_add_and_preview`) | **PASS** (3 tools, 5.0s) | Stopped cleanly; generic grader recognizes 0 in Delhi |
| 16 (`"jain food, gluten free"`, Hyderabad) | FAIL (`model_error`, step limit) | **PASS** (5 tools, 7.4s) | Completed cleanly + preview fallback verified in unit test |
| 29 (`"chicken biryani for two"`, Pune) | FAIL (`did_not_add_and_preview`) | **PASS** (3 tools, 4.7s) | Stopped cleanly; generic grader recognizes 0 in Pune |
| 36 (`"chicken biryani for two"`, Chennai) | FAIL (`rate_limit_429`) | `rate_limit_429` (0 tools) | Free-tier RPM limit hit on 5th call (0 violations) |

*Original full-suite scores remain **Run 1: 21/25 (84.0%)** and **Run 2: 22/25 (88.0%) / 35/40 (87.5%)**, all with **0 constraint violations**.*

### Eval Run 3 (all 40 intents on final code, updated generic-feasibility grader v2)
- **Honest summary:** 40/40 on the sample intents with the revised grader, after fixes; first baseline
  was 21/25 with the original grader. Not proof of perfection: fixes and the generic feasibility
  grader update were made after inspecting failures on these same sample intents (several of which
  repeat across cities).
- **Model:** `gemini-3.5-flash-lite`
- **Date:** `2026-12-27T13:08:31Z`
- **Command:** `.venv/bin/python -m eval.run_eval --count 40 --delay 10 --summary-out eval/results/run3_summary.json`
- **Grader note:** Uses updated `_has_feasible_dish()` (v2, dynamic catalogue feasibility — see above).
- **Summary:** 40 attempted · 40 completed · 0 `429` · 0 timeouts · 0 other errors ·
  **40/40 task success (100.0%)** · **0 constraint violations** · avg 2.80 tool calls ·
  avg 14.2s latency (p50 13.9s, p95 24.6s) · 612,144 input / 5,118 output tokens ·
  \$0.00 billed (free tier; \$0.0474 paid-equivalent).
