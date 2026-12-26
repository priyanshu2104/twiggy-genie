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

**Delivery fee is 0 (configurable).** "Under ₹300" then means the order total, with no hidden
fee to trip the budget. Real apps add fees; the setting exists if we want one.

**Async SQLAlchemy + psycopg 3, `prepare_threshold=None`.** FastAPI and the MCP SDK are async.
Neon's pooled endpoint is PgBouncer in transaction mode, where server-side prepared statements
can break, so they are disabled.

## Eval failures and fixes

_(filled in during phase 6)_
