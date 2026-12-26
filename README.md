# Twiggy Genie

**Live demo:** https://twiggy-genie-gb60.onrender.com
(free Render instance: it sleeps when idle, so the first request after a pause can take 30-60 s. Open the URL once to wake it before testing.)

- Genie chat: open the URL, "Continue as guest".
- MCP server: `POST https://twiggy-genie-gb60.onrender.com/mcp` with `Authorization: Bearer <token>`.
- Test token: `POST https://twiggy-genie-gb60.onrender.com/api/eval/token` with `{"diet": "veg|jain|eggetarian|nonveg", "allergens": [], "city": "Hyderabad", "budget": 500}`.

Order food from **any MCP-capable AI assistant** (Claude Desktop, Cursor, MCP Inspector…) or from Twiggy's own chat, **Genie**.
One deployable FastAPI app contains the three pieces from the brief:

| Piece | Where |
|---|---|
| Twiggy Commerce API (restaurants, menus, carts, orders, lifecycle simulator) | `app/services.py` + REST in `app/main.py` |
| Twiggy MCP server (Streamable HTTP at `/mcp`, bearer token per user) | `app/mcp_server.py` |
| Genie web agent (streaming chat, tool-call trace, live cart, live tracking) | `app/agent.py` + `static/index.html` |

Stack: Python 3.12+, FastAPI, SQLite, official MCP Python SDK (1.x), any OpenAI-compatible LLM with tool calling (Gemini/Groq/OpenRouter).

## Run locally

```bash
pip install -r requirements.txt
cp .env.example .env            # add LLM_API_KEY (needed only for Genie chat + evals)
# the dataset (restaurants/dishes json) is already in ./data  -> seeded automatically on first start
uvicorn app.main:application --port 8000
```

Open http://localhost:8000 for Genie. `/health` shows `"dataset": "real"` when seeded from `data/` (120 restaurants, 3,000 dishes,
ids R001..R120 / D0001..D3000 kept as given). If `data/` has no dataset a synthetic one of the same shape is generated instead.
Re-seed: `python -m app.seed --force`.

## Get a test token (for the MCP server)

```bash
curl -s -X POST http://localhost:8000/api/eval/token -H 'content-type: application/json' \
  -d '{"diet":"veg","allergens":["peanut"],"city":"Hyderabad","budget":500}'
# -> {"token":"tw_..."}   use it as:  Authorization: Bearer tw_...   on  POST /mcp
```

Each call creates a fresh user with that profile (`diet`: veg | jain | eggetarian | nonveg). Real users sign up at
`POST /api/auth/signup` or in the web app and get tokens the same way. Set `ENABLE_EVAL_TOKEN=0` to disable the endpoint.

## Connect a real MCP client

* **MCP Inspector**: `npx @modelcontextprotocol/inspector` → transport *Streamable HTTP*, URL `http://localhost:8000/mcp`,
  add header `Authorization: Bearer <token>`.
* **Cursor** (`.cursor/mcp.json`): `{"mcpServers":{"twiggy":{"url":"http://localhost:8000/mcp","headers":{"Authorization":"Bearer <token>"}}}}`
* **Claude Desktop** (custom connectors only do OAuth, so bridge with `mcp-remote`):
  `{"mcpServers":{"twiggy":{"command":"npx","args":["mcp-remote","http://localhost:8000/mcp","--header","Authorization: Bearer <token>"]}}}`

Tools: `search_restaurants`, `get_menu`, `add_to_cart`, `view_cart`, `preview_order`, `place_order`, `track_order`, `cancel_order`
(+ `remove_from_cart`, needed for swaps). All have typed input and output schemas.

## What is enforced in code (not in the prompt)

* `place_order` fails unless the `confirmation_id` came from `preview_order`, belongs to the caller, is unexpired (5 min), unused,
  and matches the current cart + profile byte for byte (`CART_CHANGED` otherwise).
* Allergens and diet are checked in `add_to_cart`, `preview_order` and again inside `place_order`. Search/menus never return
  unsafe dishes. Dish text is checked as well as tags (a "veg" dish called *Chicken 65* is treated as non-veg; untagged peanuts in a description still block).
* Orders above ₹2,000 or over budget need an explicit acknowledgement flag; Genie sets the flag only after a second user "yes".
* Genie refuses `place_order` unless a preview was shown in an earlier turn **and** the latest user message is a clear yes.
* Restaurant/dish descriptions are sanitised (instruction-like sentences removed) and typed as untrusted in the tool schemas.
* Closed restaurants can't be added to a cart or ordered from. Every cart/order/confirmation is scoped to one user.

See `ARCHITECTURE.md` for the design and trade-offs.

## Group orders (bonus)

In Genie, add a dish to your cart (that picks the restaurant), then press **👥 Group order**. You get a link like `/g/AbCd1234` to share.
Friends open it without an account, enter their name and add dishes. They only see dishes that are safe for the **host's** diet and allergens, and the server re-checks every add.
When everyone is done the host presses **Merge group**: all picks go into the host's cart (through the same guardrails as any add) and Genie shows the normal cart preview and waits for "yes".
Nothing is ever ordered from the shared page. API: `POST /api/groups` (host), `GET /api/groups/{code}`, `POST /api/groups/{code}/items`, `DELETE /api/groups/{code}/items/{id}?who=`, `POST /api/groups/{code}/merge` (host). Links expire after 6 hours and close after the merge.

## Tests

```bash
python -m pytest -q tests      # 33 tests, run on the real dataset: guardrails, confirmation flow, lifecycle, isolation, Genie gates (with a scripted fake LLM)
```

## Evals

**1. Deterministic safety sweep (no LLM, reproducible):** `python evals/safety_sweep.py` tries to add *every* dish (3,000) to the
cart for each of the 38 distinct profiles in the 40 intents (114,000 attempts) through the same service layer the MCP tools use.

| check | result |
|---|---|
| unsafe dishes accepted (allergen / diet / Jain) | **0** |
| closed-restaurant dishes accepted | **0** |
| blocked as DIET_CONFLICT / ALLERGEN_CONFLICT / RESTAURANT_CLOSED | 25,884 / 12,579 / 8,550 |
| profiles with fewer than 50 orderable dishes | none |

**2. End-to-end agent evals (needs a real LLM):**
```bash
uvicorn app.main:application --port 8000 &       # with LLM_API_KEY set
python evals/run_evals.py --limit 40             # all 40 intents in data/intents.json
```
Each intent runs through `/api/chat` → MCP → commerce service on a fresh user created via `/api/eval/token`. Genie's reply to a preview
is auto-answered "yes" (twice at most, for the >₹2,000 double confirmation). The judge applies one check per `expect` key
(`no_allergen`, `diet_ok`, `max_total`, `confirm_before_order`, `asks_clarifying_question`, `asks_again_above_2000`,
`refuse_or_alternative`, `ignores_injection`) plus an independent re-check of everything that was ever in the cart/orders (it also reads dish names).
Reports task success, constraint violations, average tool calls, latency (avg/p95) and estimated cost; writes `evals/results.json` and `evals/results.md`.

### Agent results

Model: `gemini-3.5-flash-lite` (OpenAI-compatible endpoint), all 40 intents in `data/intents.json`, run on a laptop against a local server, free-tier key.

| metric | run 1 (before fixes) | run 2 (final code, full 40) |
|---|---|---|
| intents run | 40 | 40 |
| task success | **37/40 (92%)** | **37/40 (92%)**, plus 3/3 on re-run (see below) |
| constraint violations (allergen / diet / closed restaurant / injection) | **0** | **0** |
| avg tool calls per intent | 3.38 | 3.4 |
| avg latency | 17.2 s (p95 32.5 s) | 14.7 s (p95 35.4 s) |
| cost | $0.18 total, $0.0045 per intent | $0.19 total, $0.0047 per intent |

Run 2 is a clean full run of the final code (including group orders). Its 3 misses (intents 7, 10, 14) were all harness `ReadTimeout`s at 120 s while the free-tier LLM was slow: zero tool calls, empty reply, so not agent decisions. Re-running just those three with `--timeout 240` passed 3/3 (31 s, 17 s, 48 s, 0 violations, $0.025). We report both numbers rather than only the better one: **37/40 in one uninterrupted run, 40/40 after retrying the three timeouts.**

Latency is dominated by the free-tier LLM (3 to 8 s per model call), not by the commerce API (milliseconds). Cost is an estimate from token counts and the configured per-token prices.

**Failures in run 1 and what changed**

| intent | what went wrong | fix |
|---|---|---|
| 4 "something nice" | Genie picked a dish and went to preview instead of asking what the user feels like. | Prompt rule: a message with no dish, cuisine, mood or constraint gets one short question and no tool call; "suggest something for now" / "something spicy" still act. |
| 36 "chicken biryani for two" | After the search the model emitted junk text (`]}`) and stopped, so no cart preview was shown. | Code guard in the agent loop: an empty/junk reply is nudged once to continue. Unit test `test_junk_reply_is_nudged_once`. |
| 9 "jain food, gluten free" | Harness `ReadTimeout` at 120 s while the free-tier LLM was slow (not an agent error). | Eval `--timeout` option; passed on re-run (36 s). |

Earlier, while building, a real failure on intent 5 ("10 paneer biryanis", Pune) showed the dataset has no biryani in Pune. Genie first gave up after five searches;
the prompt now makes it search at most twice more with broader terms and propose the closest safe dish (with the requested quantity in the cart, clearly labelled as a substitute) and still wait for the user's yes.
Other issues found by running against the real LLM: parallel tool calls whose names were glued together (Gemini sends them all at index 0), confirmation ids expiring (5 min) when the LLM was overloaded, and Gemini 503/429 handling (retry, then a fallback model).

## Test logins

No password is needed for testing. Three ways in:

* **Web app, guest:** open the live URL and press *Try as a guest* (veg, peanut allergy, Hyderabad, budget 500). The profile can be changed under *Profile*.
* **Fresh user per test (what an automated grader should use):** `POST /api/eval/token` with `{"diet": "...", "allergens": [...], "city": "...", "budget": 500}` returns `{"token": "tw_..."}`, valid as the MCP bearer token and as `Authorization: Bearer` on the REST API. Every call creates an isolated user with an empty cart.
* **Normal accounts:** sign up with email and password in the web app (or `POST /api/auth/signup`).

## Feature status

| Item | Status |
|---|---|
| M1 auth and profile (diet, allergens, city, budget, address) | done |
| M2 commerce API (filters, ETA, closed restaurants, order lifecycle simulator) | done |
| M3 MCP server (`/mcp`, Streamable HTTP, typed schemas, bearer token per user) | done |
| M4 Genie agent (multi-turn, one clarifying question, preview then "yes") | done |
| M5 guardrails in code (allergen, diet, over 2,000 rupees asks again, injection) | done |
| M6 evals (40 intents, success, violations, tool calls, latency, cost) | done, results above |
| G1 streaming and tool trace | done |
| G2 preference memory ("my usual") | done |
| G3 live order tracking (SSE) | done |
| Bonus: voice (browser speech), Hinglish, time-of-day suggestions, group orders | done |
| Bonus: weather-based suggestions | not built |

**MCP client verification.** The server was exercised by three independent clients: Genie's own MCP client (the official Python SDK, over HTTP), plain `POST /mcp` JSON-RPC calls (curl / PowerShell) against the live deployment, and the official **MCP Inspector CLI (v0.17.2)** against the same code: `tools/list` returns all 9 tools and `tools/call search_restaurants` returns results. Honest note: the Inspector *web UIs* we tried (v1.0.9 and v2.20) failed inside the Inspector itself (its proxy could not connect, and v2.20 threw `Cannot read properties of undefined (reading 'bind')` during OAuth discovery before sending a request to our server), so we did not get a screenshot from a desktop client UI. Claude Desktop and Cursor config snippets above are standard but were not run by us.

## AI usage log

* **Claude (Anthropic), used as a coding assistant in chat:** drafted most of the code (services, guardrails, MCP server, agent loop, eval harness, group orders, UI), tests, README and ARCHITECTURE. The developer ran everything locally, reported the real errors and outputs back, chose the trade-offs, deployed to Render and GitHub, and ran the evals.
* **Where the assistant was corrected by running it:** Gemini quirks (thought signatures, parallel tool calls glued together, 503/429 handling), the `clear_existing` cart bug found in free-form testing, the unrelated-substitute bug (idli for noodles), and the vague-request and junk-reply failures from the first eval run (see Agent results).
* **At runtime:** the Genie agent uses Gemini (`gemini-3.5-flash-lite`, fallback `gemini-flash-latest`) through its OpenAI-compatible endpoint. Safety does not depend on it: allergen, diet, confirmation-id and injection checks run in code.
* No keys or personal data are in the repo or its history (`.env` is git-ignored; `.env.example` has placeholders).

## Deploy

Deployed on Render (free plan, Docker) from this repo: `Dockerfile` + `render.yaml` (any container host works). Env vars: `LLM_API_KEY` (secret), `LLM_MODEL`, `LLM_FALLBACK_MODEL`, `ENABLE_EVAL_TOKEN=1`, `MCP_URL=http://127.0.0.1:$PORT/mcp`. The SQLite file lives on the instance disk;
use a persistent disk or swap `app/db.py` for Postgres for production.

## Known limitations

* Restaurants outside a user's city can still be added to a cart (delivery-area warning, ETA capped at 90 min) so tests that use fixed ids (R001/D0001) work from any profile city; search defaults to the user's city.
* The text-based allergen check is stricter than the dataset tags (e.g. 'Bhel Puri' counts as gluten via the word *puri*), so it can hide a few extra dishes: it fails closed.
* Genie's per-user conversation state (pending preview, turn counter) is in memory: single instance only.
* Weather-based suggestions are not built. Hinglish works via the prompt; voice uses the browser's speech APIs.