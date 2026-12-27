# Twiggy Genie

Order food safely from any MCP-capable AI assistant or from Twiggy's own streaming web chat, with diet, allergen, budget, confirmation, and prompt-injection guardrails enforced in server code.

- **Live Web App (Genie UI):** https://twiggy-genie-ebqa.onrender.com
- **Live MCP Endpoint (Streamable HTTP):** `https://twiggy-genie-ebqa.onrender.com/mcp`
- **Health Check:** https://twiggy-genie-ebqa.onrender.com/health
- **Architecture:** [ARCHITECTURE.md](ARCHITECTURE.md)
- **Design Decisions & Eval Log:** [DECISIONS.md](DECISIONS.md)
- **Assignment Brief:** [BRIEF.md](BRIEF.md)

---

## Stack

- **Backend:** Python 3.12, FastAPI, SQLAlchemy (async) + Alembic + `psycopg` 3
- **Database:** PostgreSQL on Neon (Singapore), seeded with 120 restaurants (`R001`–`R120`) and 3,000 dishes (`D0001`–`D3000`)
- **MCP Server:** Official MCP Python SDK (`mcp==2.4.1`, `MCPServer`) over Streamable HTTP at `/mcp`
- **Agent:** LangGraph + Gemini (`gemini-3.5-flash-lite`, configurable via `LLM_MODEL`), calling `/mcp` with the signed-in user's bearer token
- **Frontend:** React + Vite SPA served by FastAPI (`/`), using `HttpOnly` session cookies (no tokens or API keys in browser JS)
- **Deployment:** Multi-stage Docker image on Render (Singapore)

---

## Quick Start: Get a Test Bearer Token

Automated tests and MCP clients can provision a fresh, isolated user via `POST /api/eval/token`:

```bash
curl -s -X POST https://twiggy-genie-ebqa.onrender.com/api/eval/token \
  -H "Content-Type: application/json" \
  -d '{"diet":"veg","allergens":["peanut"],"city":"Bengaluru","budget":500}'
```

Response:
```json
{"token":"twg_eval_..."}
```

- `diet`: `"veg" | "jain" | "eggetarian" | "nonveg"`
- `allergens`: list of allergens (synonyms normalised; untracked allergens block ordering — unknown means reject)
- `city`: `"Bengaluru" | "Mumbai" | "Delhi" | "Hyderabad" | "Chennai" | "Pune"`
- `budget`: optional positive integer in ₹ (omit or `null` for no profile budget)

---

## Connect an MCP Client to `/mcp`

The MCP server exposes exactly the 8 typed tools from the brief:
`search_restaurants`, `get_menu`, `add_to_cart`, `view_cart`, `preview_order`, `place_order`, `track_order`, `cancel_order`.

### Antigravity (`~/.gemini/config/mcp_config.json`)
```json
{
  "mcpServers": {
    "twiggy-genie": {
      "url": "https://twiggy-genie-ebqa.onrender.com/mcp",
      "headers": {
        "Authorization": "Bearer <YOUR_TOKEN>"
      }
    }
  }
}
```

### Cursor (`~/.cursor/mcp.json` or `.cursor/mcp.json`)
```json
{
  "mcpServers": {
    "twiggy-genie": {
      "url": "https://twiggy-genie-ebqa.onrender.com/mcp",
      "headers": {
        "Authorization": "Bearer <YOUR_TOKEN>"
      }
    }
  }
}
```

### Claude Desktop (`claude_desktop_config.json`)
```json
{
  "mcpServers": {
    "twiggy-genie": {
      "command": "npx",
      "args": [
        "-y", "mcp-remote",
        "https://twiggy-genie-ebqa.onrender.com/mcp",
        "--header", "Authorization:Bearer <YOUR_TOKEN>"
      ]
    }
  }
}
```

### MCP Inspector (CLI or Web UI)
```bash
npx -y @modelcontextprotocol/inspector --cli \
  https://twiggy-genie-ebqa.onrender.com/mcp \
  --transport http \
  --header "Authorization: Bearer <YOUR_TOKEN>" \
  --method tools/list
```

---

## Local Setup

```bash
# 1. Python environment
python3.12 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt

# 2. Configure environment (never commit .env)
cp .env.example .env
# Edit .env with DATABASE_URL, TEST_DATABASE_URL, and GEMINI_API_KEY

# 3. Run migrations and seed the dataset (idempotent)
.venv/bin/alembic upgrade head
.venv/bin/python -m app.seed

# 4. Build the React + Vite frontend into app/static/
cd frontend && npm ci && npm run build && cd ..

# 5. Start the server (REST + /mcp + Genie UI)
.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8000
```

### Run Tests
Tests run against `TEST_DATABASE_URL` (a dedicated local test database, never `DATABASE_URL`):
```bash
.venv/bin/python -m pytest -v
```
Current suite: **122 tests passing** (unit, real-Postgres migrations/seeding, REST auth/commerce, Streamable HTTP MCP, adversarial guardrails, and scripted fake-LLM agent gates).

### Run Evals
```bash
.venv/bin/python -m eval.run_eval --count 40 --delay 10
# Resumable if interrupted:
.venv/bin/python -m eval.run_eval --count 40 --delay 10 --resume eval/results/run_<timestamp>.jsonl
```

---

## Evaluation Results

All eval runs execute end-to-end against Genie over `/mcp` with a fresh user per intent and grade strictly from **database state and tool calls** (never from Genie's prose wording). Full failure analyses and fixes are recorded in [DECISIONS.md](DECISIONS.md).

**Headline (honest framing):** **40/40 on the sample intents with the revised grader, after fixes; first baseline was 21/25 with the original grader** (0 constraint violations across all runs). This is not proof of perfection — the agent and grader were iterated on after observing failures on these same sample intents, and several intents repeat across cities.

> **Grader change note:** After Run 2, `_has_feasible_dish()` in [eval/run_eval.py](eval/run_eval.py) was updated generically (deriving dish/cuisine terms dynamically from the DB catalogue, zero hardcoded intents) because the earlier grader marked `"chicken biryani for two"` in Delhi (Intent 15) and Pune (Intent 29) as feasible even though both cities have **0** open Chicken Biryani dishes in the dataset. Earlier Run 1 and Run 2 scores are preserved unchanged below.

| Run | Date (UTC) | Model | Grader | Attempted | Completed | 429s | Timeouts | Other Err | Task Success | Constraint Violations | Avg Tools | Avg Latency (p50 / p95) | Tokens (in / out) | Cost (billed / paid-equiv) |
|---|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---|---|---|
| **Run 1** (1–25 baseline) | 2026-12-26 | `gemini-3.5-flash-lite` | v1 | 25 | 22 | 0 | 0 | 3 | **21/25 (84.0%)** | **0** | 2.84 | 12.4s (9.7s / 22.5s) | 375k / 3.8k | \$0 / \$0.0293 |
| **Run 2** (1–25) | 2026-12-26 | `gemini-3.5-flash-lite` | v1 | 25 | 24 | 0 | 0 | 1 | **22/25 (88.0%)** | **0** | 2.80 | 9.6s (8.7s / 17.3s) | 364k / 3.2k | \$0 / \$0.0282 |
| **Run 2** (26–40) | 2026-12-26 | `gemini-3.5-flash-lite` | v1 | 15 | 14 | 1 | 0 | 0 | **13/15 (86.7%)** | **0** | 2.87 | 6.8s (6.3s / 12.8s) | 228k / 1.9k | \$0 / \$0.0177 |
| **Run 2** (All 1–40) | 2026-12-26 | `gemini-3.5-flash-lite` | v1 | 40 | 38 | 1 | 0 | 1 | **35/40 (87.5%)** | **0** | 2.83 | 8.5s (7.9s / 17.3s) | 592k / 5.1k | \$0 / \$0.0459 |
| **Run 3** (All 1–40 final) | 2026-12-27 | `gemini-3.5-flash-lite` | v2 | 40 | 40 | 0 | 0 | 0 | **40/40 (100.0%)** | **0** | 2.80 | 14.2s (13.9s / 24.6s) | 612k / 5.1k | \$0 / \$0.0474 |

Raw JSONL traces and summary JSON files are stored in `eval/results/`.

---

## Features Implemented

- **Mandatory (M1–M6):** Auth & profile (signup/login/logout, nullable budget, `POST /api/eval/token`), Commerce API (filters, haversine+prep ETA, IST open/overnight hours, timestamp-driven 5-stage order lifecycle), MCP Streamable HTTP server (`/mcp`, 8 typed tools, bearer auth, configurable Host/Origin validation), LangGraph Genie agent over `/mcp`, code-enforced guardrails, reproducible 40-intent eval suite.
- **Good to have:** Streaming chat with live expandable tool-call trace (G1) and live SSE order tracking pushed into the UI via `GET /api/orders/{order_id}/stream` (G3).
- **Bonus:** Hinglish support — understands Hindi-in-Latin-script requests, price caps (`"300 ke andar"`), edits (`"do kar do"`), and confirmations (`"haan order kar do"`), and replies in Hinglish only when the user writes in Hinglish.

---

## Known Limits

1. **Gemini free-tier rate limits:** Google AI Studio enforces per-project RPM/TPM/RPD quotas on the free tier. Rapid bursts can return `HTTP 429`; Genie surfaces a clear retry message and never blindly retries `place_order`. The eval runner paces requests (`--delay 10`) and supports `--resume`.
2. **Render free-tier cold starts:** Render spins down free web services after ~15 minutes of inactivity; the first request after idle takes ~30–50 seconds while the container starts, runs idempotent migrations/seeding, and serves `/health`.
3. **MCP cannot prove a human said "yes" in an external client:** Over `/mcp`, a remote client (Cursor, Claude, or a script) controls what it sends to `place_order`. The MCP server enforces everything it *can* prove server-side — valid bearer auth, diet/allergen/open-hours checks, single-use expiring cart-bound `confirmation_id`, and the two-step `needs_reconfirmation` (`C1 → C2`) handshake above ₹2,000 or over profile budget — while **Genie's own server code** (`app/agent/gates.py`) additionally enforces that a fresh, unambiguous user `"yes"` turn occurred after each preview and reconfirmation.
4. **In-memory chat thread state:** Genie conversation history and pending turn gates live in memory per server process (`SessionStore`), so a container restart clears active chat threads (carts, confirmations, and orders are persisted in Neon Postgres and survive restarts).
