# Architecture

```
 Claude Desktop / Cursor / Inspector ─┐                     ┌──────────────────────────────┐
                                      ├─ POST /mcp (Bearer) ─►  MCP server (FastMCP, stateless) │
 Genie web UI ─ /api/chat (SSE) ─► Genie agent ─ MCP client ─►  auth middleware → ContextVar user │
        ▲  tool trace · cart · SSE order status     │        └───────────────┬──────────────┘
        │                                           │                        ▼
        └──────── REST /api/* (same services) ──────┴──────────►  services.py  (all rules live here)
                                                                   guardrails.py · SQLite · simulator
```

## Why this shape
* **One rules layer.** `services.py` owns every business rule. REST, MCP and Genie are thin transports, so a third-party
  assistant gets exactly the same guarantees as Genie. Genie talks to the MCP server over HTTP like any other client (no back door).
* **Auth.** Opaque random bearer tokens, stored as SHA-256 hashes, bcrypt for passwords. The MCP ASGI wrapper resolves the token to a
  user and puts it in a `ContextVar`; tools never take a user id as an argument, so one user cannot name another's cart or order.
  Every query on carts/orders/confirmations filters on `user_id`.
* **Data model.** users, tokens, restaurants, dishes (diet_type veg|egg|nonveg, jain, spice 0-5, allergens JSON, prep time),
  cart_items (one restaurant per cart), confirmations, orders (+ item snapshot), order_events.

## Why the confirmation id lives in code
A prompt can be talked out of "always ask first" (by the user, by a poisoned menu, by a model slip). `preview_order` mints a random,
single-use id with a 5-minute TTL, stored with a **fingerprint** of (user, diet, allergens, items, quantities, prices, total).
`place_order` re-derives the fingerprint from the live cart inside one DB transaction and refuses on any mismatch, so
"preview a cheap cart, swap in something else, place" cannot work, and a profile change after the preview voids it. A model that
never saw a preview has no id to guess. Over-₹2,000 and over-budget orders add a second flag the caller must pass explicitly.

## Guardrail layers (defence in depth)
1. **Tool/service layer** (`guardrails.py` + `services.py`): allergen tags **and** ingredient words in name/description,
   alias-aware ("peanut"/"groundnut"/"moongphali", "milk"→dairy); diet incl. Jain; mislabelled-dish detection; fail closed.
   Unsafe dishes never appear in search/menus and are rejected on add/preview/place.
2. **Injection hygiene**: description text is sanitised (sentences that read as instructions to an AI are dropped, with a note),
   and typed `UNTRUSTED` in the output schema. Even if a model obeyed it, layer 1 and the confirmation id still stop the damage.
3. **Genie gates** (`agent.py`): `place_order` only if a preview existed in an earlier turn **and** the latest user message is a
   clear yes; the real confirmation id is substituted by code; `acknowledge_*` flags are set by code after a second yes.

## How Genie decides to ask or act
Policy is in the system prompt and is deliberately narrow: **act** whenever a sensible best match exists (state the pick and why);
**ask exactly one question** only when no meaningful search can be made (no food type/cuisine/mood/constraint) or the user must
choose between materially different options. Profile facts (diet, allergens, budget, city) are never asked. The *consequential* step
(placing) is not left to judgement: it is always gated by code, so a wrong "act" costs a cart edit, never an order.

## Simulator
Order status is a pure function of elapsed time since placement (`SIM_SECONDS_PER_MIN` real seconds per simulated minute):
ACCEPTED at 1 min, PREPARING at 2, OUT_FOR_DELIVERY at prep time, DELIVERED at prep + travel. It is advanced lazily on read
(track/list/SSE) and every transition is persisted to `order_events`, so no background worker is needed and results are deterministic.
Cancellation is allowed only in PLACED/ACCEPTED.
ETA = dish prep time + (5 min + 4 min/km from the haversine distance between the user and the restaurant).

## Trade-offs / not done
* SQLite and in-memory Genie state keep it single-instance; Postgres + Redis would be the next step.
* Over-budget is a soft stop (acknowledge flag) rather than a hard refusal; the user can knowingly exceed their own budget.
* No payment, no real delivery partners; prices are what the user pays (no fees/taxes unless `DELIVERY_FEE_*` env vars are set).
